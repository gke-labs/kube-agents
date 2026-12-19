#!/usr/bin/env python3
"""fleet_stockout.py — Procedural collector for the Fleet Stockout
Prevention & Capacity Audit (`stockout-prevention`).

Its manifest is the contract in docs/designs/fleet-audit-collector-manifest.md,
which `audit_report.py finish --manifest-file` cross-checks the published
document against; the checks it runs are defined in
governance/stockout_prevention_sop.md.

**All seventeen checks are converted.** Fifteen read structures this repository's
other collectors already read with confidence — a `ComputeClass`/`Deployment`/
`StatefulSet`/`StorageClass`/`Node` dump, a separate chunked `CapacityBuffer`
read (`capacitybuffers.autoscaling.x-k8s.io`), the cluster listing's
`autoscaling.resourceLimits`, the node pools (the discovery `clusters list`
item's `nodePools`, else `gcloud container node-pools list`), `gcloud compute
reservations list`, `gcloud compute regions describe --format=json(quotas)`:
`ccc-missing-fallbacks`, `ccc-no-ondemand-floor`, `ccc-large-vm-scarcity`,
`ccc-priority-starvation`, `ccc-mixed-disk-generations`,
`ccc-hyperdisk-incompatible`, `ccc-unbacked-manual-fallback`,
`capacity-buffer-not-ready`, `quota-exhaustion-risk`, `single-zone-nodepool`,
`reservation-mismatch-risk`, `dangling-compute-class`, `gpu-pool-missing-taint`,
`nap-multifamily-node-affinity`, `tpu-nap-limit-unset`.

The other two — `spot-scarcity-risk`, off the beta Spot capacity-advice API
(`gcloud beta compute advice capacity-history`), and
`autoscaler-out-of-resources`, off a Cloud Logging query against the
`cluster-autoscaler-visibility` schema — were prose-only for one reason: this
repository had not exercised either response shape anywhere else, and encoding
an unverified schema as tested code makes a wrong guess look like a fact. Both
shapes were read live against `adamparco-kage` on 2026-08-29 and are now
pinned by `test_fleet_stockout.py` against captured responses:

- `capacity-history` returns `{location, machineType, preemptionHistory:
  [{interval: {startTime, endTime}, preemptionRate: <float>}], priceHistory:
  [{interval, listPrice: {currencyCode, nanos, units?}}]}`. `preemptionRate`
  is a fraction, one entry per daily interval, 28 of them on a 30-day window.
  `listPrice.units` is absent below one currency unit, which is why
  `spot_list_price` reads both halves rather than `units` alone.
- `cluster-autoscaler-visibility` writes a stockout under *two* schemas, and a
  filter reading one silently passes a cluster failing under the other.
  `jsonPayload.resultInfo.results[].errorMsg.{messageId, parameters[]}` is a
  scale-up that was attempted and failed — the live sample carried
  `scale.up.error.out.of.resources` with the affected instance group in
  `parameters[0]`, and an entry that a throwaway cluster (GKE 1.35.8) logged
  on 2026-11-18 carries `scale.up.error.reservation.not.found` in the same
  shape. `jsonPayload.noDecisionStatus.noScaleUp
  .unhandledPodGroups[].napFailureReasons[].messageId` is the
  node-auto-provisioning side, which never gets as far as an attempt. Healthy
  ticks carry neither and write `jsonPayload.status` instead.

§3.10 has four arms. `check_reservation_affinity` covers 3.10(a) and
`check_reservation` covers 3.10(c). 3.10(b), a `ComputeClass` targeting a
reservation that does not exist or sits in an unreachable zone, has two
parts: `check_class_reservation_status` covers what GKE reports in the
class's own status (`ReservationNotFound`, read from a class with node pool
auto-creation on), and `file_reserved_classes` compares the rules of a class
whose status does not name the reservation with the reservations of their
owner projects. The node pool form is 3.10(d), `file_reserved_pools`. The
pool, class and reservation shapes are pinned by `test_fleet_stockout.py`
against responses read from throwaway clusters (GKE 1.35.8) on 2026-11-18
and 2026-11-24.

Some sub-conditions are still uncovered, and governance/stockout_prevention_sop.md
§3 lists every one for the model to check by hand. They need a read this
collector does not make: namespaces for 3.12(a)'s
namespace default, `advice capacity` for 3.8's obtainability arm, node pool
and workload shapes for 3.3, PersistentVolumeClaims for 3.6's Deployment
form, the region's unreserved production workloads for 3.10(c)'s qualifier,
and the cluster's default-class setting for 3.13's `default` class.

The ComputeClass field names and family-generation lists below (Gen 2 vs
Gen 4/Hyperdisk-compatible in `ccc-mixed-disk-generations`, the
Hyperdisk-incompatible families in `ccc-hyperdisk-incompatible`) are exactly
what `governance/stockout_prevention_sop.md` §3 already specifies — this
collector implements that contract rather than re-deriving one, the same
choice every other converted stream makes when a field's real-world shape
is not independently verifiable from this repository alone.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import math
import os
import random
import re
import shlex
import subprocess  # noqa: F401 -- the tests patch subprocess.run through this module's name
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, NamedTuple, Sequence

MANIFEST_VERSION = 1
# The stream this collector serves, as `audit_report.py finish --audit` names it.
AUDIT_ID = "stockout-prevention"
# `started_at` and `finished_at`: UTC, to the second, as the manifest contract spells them.
MANIFEST_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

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

# The rc a refused kubeconfig directory stands for in the credentials
# result: gcloud was not run through it, and the note is the error.
KUBECONFIG_REFUSED_RC = 1
DEFAULT_TIMEOUT_S = 60
# How many clusters a sweep reads at once is broker_admission.sweep_width(),
# resolved in collect_fleet: what the credential broker admits, less headroom
# for chat (collect.py's comment above its own collect_fleet has the reasoning).

GEN2_FAMILIES = {"n2", "n2d", "c2"}
GEN4_HYPERDISK_FAMILIES = {"c4", "n4", "c3"}  # §3.5's list, exactly -- §3.6 lists a different, wider set for its own check
HYPERDISK_INCOMPATIBLE_FAMILIES = {"c2", "n2", "e2"}
HYPERDISK_TYPES = {"hyperdisk-balanced", "hyperdisk-throughput", "hyperdisk-extreme"}
DEFAULT_STORAGE_CLASS_ANNOTATION = "storageclass.kubernetes.io/is-default-class"
# §3.5's exclusion: from this control-plane version the `dynamic-rwo` class
# makes the autoscaler disk-topology aware, so mixed generations stop
# deadlocking a claim that uses it.
DYNAMIC_RWO_CLASS = "dynamic-rwo"
DYNAMIC_RWO_MIN_VERSION = (1, 35, 3)
DYNAMIC_RWO_MIN_LABEL = ".".join(str(n) for n in DYNAMIC_RWO_MIN_VERSION)
GKE_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")

# §3.11. The three message ids that mean a scale-up failed for want of
# capacity, quota or pod IPs, and the one for a node pool whose named
# reservation was not found: that pool consumes nothing else, so each of its
# scale-ups fails until the reservation exists. Every other id the autoscaler
# emits is a scheduling decision rather than a stockout -- `scale.up.error
# .waiting.for.instances.timeout` and the `no.scale.up.in.backoff` family are
# the common ones -- and matching them would turn an ordinary busy cluster
# critical.
AUTOSCALER_LOG_ID = "container.googleapis.com/cluster-autoscaler-visibility"
AUTOSCALER_FRESHNESS_HOURS = 24
AUTOSCALER_FRESHNESS = f"{AUTOSCALER_FRESHNESS_HOURS}h"
AUTOSCALER_LOG_LIMIT = 1000
# `gcloud logging read --freshness` and the relay's freshness_filter add their
# time bound only to a filter that does not hold FILTER_TIME_WORD, and the
# cluster name in the autoscaler filter can hold it. Such a filter gets the
# bound written into it, so the read keeps its window either way.
FILTER_TIME_WORD = "timestamp"
FILTER_TIME_BOUND = 'timestamp>="{start}" AND ({filter})'
FILTER_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
AUTOSCALER_OUT_OF_RESOURCES = "scale.up.error.out.of.resources"
AUTOSCALER_RESERVATION_NOT_FOUND = "scale.up.error.reservation.not.found"
AUTOSCALER_STOCKOUT_MESSAGE_IDS = {
    AUTOSCALER_OUT_OF_RESOURCES,
    AUTOSCALER_RESERVATION_NOT_FOUND,
    "scale.up.error.quota.exceeded",
    "scale.up.error.ip.space.exhausted",
}
# The `needs_triage` marker on a §3.11 out-of-resources finding whose fix is
# a new ComputeClass: two files, the class and the workload that selects it,
# where a finding carries one path. Read by `triage_markers` in
# audit_report.py, which withholds these from the automatic sweep -- so the
# string has to match the one that file names, and the two files carry it
# separately because neither imports the other.
NEW_COMPUTE_CLASS_TRIAGE = "new-computeclass"
# The `needs_triage` marker on a §3.12(b) finding. Its fix changes a node pool or a
# class (for `TaintMissing`, a `NoSchedule` taint on a pool), and the collector reads
# nothing about the other Pods on that pool, so the automatic sweep leaves it to
# `/remediate`. The string matches `TRIAGE_REASONS` in audit_report.py.
CLASS_STATUS_TRIAGE = "class-status"

# §3.1: the zone span credited to an Autopilot cluster, which has no node
# pools to read and places nodes across its region's zones. Any value above
# one scores the same; two is the least that claim needs.
AUTOPILOT_ZONE_SPAN = 2
# Why `check_ccc_missing_fallbacks` could not judge a chain, as its hit's
# `unevaluated` value: the cluster's zone span was not read, or a priority
# names node pools, a pod family, an accelerator or nothing where a machine
# would go.
CCC_SPAN_UNREAD = "zone-span"
CCC_MACHINE_UNNAMED = "machine-unnamed"
# ... or a priority's `machineType` is one whose vCPU count is not parsed.
CCC_SIZE_UNKNOWN = "size-unknown"
# The order a hit lists those reasons in, one per dimension left unknown.
CCC_UNKNOWN_ORDER = (CCC_SPAN_UNREAD, CCC_MACHINE_UNNAMED, CCC_SIZE_UNKNOWN)
# §3.1 files a chain varying fewer obtainability dimensions than this.
CCC_DIMENSIONS_NEEDED = 2
# The reservation affinity that carries its own zones, which a class-level
# `priorityDefaults.location` cannot combine with.
SPECIFIC_RESERVATION_AFFINITY = "Specific"

# §3.8's ">20%", as a fraction, against the mean of the daily preemption
# rates the API returns.
SPOT_PREEMPTION_CEILING = 0.20
# Below this many daily intervals the mean is one bad day wide. A shape with
# fewer is reported as unmeasured rather than clean: a new machine type in a
# new region is exactly where a stockout hides, and it is also exactly where
# the history is too short to prove one.
SPOT_MIN_INTERVALS = 7
# Per cluster. A ComputeClass chain can name a dozen shapes and each is its own
# API round trip; past this the rest are named in `limitations` rather than
# read, because a collector that quietly stops looking is the failure this
# whole stream reports on.
SPOT_MAX_SHAPES = 8

# The label GKE stamps on every node with the name of its node pool.
NODEPOOL_LABEL = "cloud.google.com/gke-nodepool"
# §3.9's live backlog: the pods the scheduler itself has given up on. The read
# is server-filtered to Pending pods, never the whole pod list, and the
# scheduler's own verdict narrows it further: a pod Pending on an image pull
# or a volume attach has PodScheduled=True and does not count.
PODS_KIND = "pods"
# An unscheduled pod has no node yet, so the empty `spec.nodeName` narrows the
# read to the pods the scheduler still holds.
PENDING_PODS_QUERY = {"fieldSelector": "status.phase=Pending,spec.nodeName="}
PENDING_PHASE = "Pending"
POD_SCHEDULED_CONDITION = "PodScheduled"
CONDITION_FALSE = "False"
CONDITION_TRUE = "True"
# How GKE says a ComputeClass is misconfigured, as read live: a condition whose
# type ends in `Misconfigured` is True (`NodepoolMisconfigured`, reason `TaintMissing`,
# for a pool with the class label and no class taint; `CrdMisconfigured` for a named
# pool with autoscaling off), beside the summary condition `Health` at False.
CCC_MISCONFIGURED_SUFFIX = "Misconfigured"
CCC_HEALTH_CONDITION = "Health"
# §3.10(b), as read live from a throwaway cluster (GKE 1.35.8-gke.1796000) on
# 2026-11-24: for a class with node pool auto-creation on whose rule names a
# reservation that does not exist, a `...Misconfigured` condition is True with
# this reason, and its message names the reservation. GKE then does not use
# that rule. With auto-creation off and no matching node pool the reason is
# `NapDisabledAndNoMatchingNodegroups`, and the reservation is not named.
CCC_RESERVATION_NOT_FOUND_REASON = "ReservationNotFound"
# The end of the two §3.10(b) Impact sentences: what the workloads of the
# class get when GKE does not use a rule. The collector does not read
# `spec.whenUnsatisfiable`, so the sentence gives the result for each value.
# A class that omits the field has the default of its GKE version
# (`ScaleUpAnyway` before 1.33, `DoNotScaleUp` from 1.33), so the sentence
# names the default of each value too.
CLASS_RULE_UNUSED_EFFECT = (
    "its workloads get nodes from the rules below it. If no rule is below it, they wait if `whenUnsatisfiable` of "
    "the class is `DoNotScaleUp`, which is the default from GKE 1.33. With `ScaleUpAnyway`, the default before "
    "GKE 1.33, GKE can give them nodes that match no rule."
)
CLASS_RESERVATION_NOT_FOUND_IMPACT = (
    "GKE reports that a reservation named by a rule of this ComputeClass does not exist or cannot be used, so GKE "
    f"does not use that rule: {CLASS_RULE_UNUSED_EFFECT}"
)
CCC_CONDITION_EXCERPT = "status condition {type} is {state} ({reason}): {message}"
CCC_CONDITION_JOINER = "; "
# A condition message is GKE's text; this bounds what one excerpt quotes of it.
CCC_CONDITION_MESSAGE_CHARS = 200
UNSCHEDULABLE_REASON = "Unschedulable"
# The scheduler's own clauses for a refusal that a node, more of them or a
# different pool would lift: capacity and placement. A refusal that names
# none of these (an unbound claim, a volume binding wait) is not the pool's
# backlog, whatever the pod's selector says.
CAPACITY_REFUSAL_CLAUSES = (
    "Insufficient ",
    "untolerated taint",
    "didn't match Pod's node affinity/selector",
    "didn't match node selector",
    "Too many pods",
)

# §3.3's ">32 cores", §3.4's "> 10" rules, §3.7's 90%, and §3.10(c)'s idle
# reservation: at most half in use with at least this many instances idle.
LARGE_VM_VCPUS = 32
MAX_PRIORITY_RULES = 10
QUOTA_EXHAUSTION_RATIO = 0.9
RESERVATION_IDLE_RATIO = 0.5
RESERVATION_IDLE_MIN_INSTANCES = 4
# "Alternative family fallbacks" (§3.3, §3.8) means at least a second family.
MIN_FALLBACK_FAMILIES = 2
# §3.13: with fewer rules than this a class has no later rule to fall back to.
MIN_RULES_WITH_A_FALLBACK = 2
UNBACKED_MANUAL_FALLBACK = "ccc-unbacked-manual-fallback"
# The `needs_triage` marker on a §3.13 finding. Its fix adds node pools or
# turns node pool auto-creation on, and which of the two is the owners' call,
# so the automatic sweep leaves it to `/remediate`. The string matches
# `TRIAGE_REASONS` in audit_report.py.
MANUAL_POOL_TRIAGE = "manual-pool-fallback"
# The fields of a priority rule that §3.13 judges, in the order its excerpt
# names an option by.
RULE_LABEL_FIELDS = ("nodepools", "machineType", "machineFamily")
# The sentences of a §3.13 finding's detail. Each pair is (one, several).
OPTION_NOUN = ("option", "options")
HAVE = ("has", "have")
THEM = ("it", "them")
IT_NAMES = ("it names", "they name")
LEAVE_AND_LIST = ("leaves automatic node pool creation off and lists", "leave automatic node pool creation off and list")
OPTION_LIST_SEPARATOR = ", "
OPTION_LIST_LAST = " and "
SENTENCE_SEPARATOR = " "
OPTIONS_LISTED = "This class lists {count} machine options in order."
ONLY_OPTIONS_BACKED = "Only {options} {have} a node pool."
OPTIONS_BACKED = "{options} {have} a node pool."
OPTIONS_UNBACKED = "{options} {have} none, and automatic node pool creation is off, so GKE cannot create {them}."
POOLS_CANNOT_GROW = "If {pools} cannot grow, pods that use this class wait."
NO_OPTION_BACKED = "{options} {have} no node pool, and automatic node pool creation is off, so GKE cannot create {them}."
NAMED_POOLS_MISSING = ("{options} names no node pool that exists.", "{options} name no node pool that exists.")
SPARE_POOLS = (
    "Node pool {pools} has this class's label and matches {options}.",
    "Node pools {pools} have this class's label and match {options}.",
)
NO_OPTION = "no option"
NO_CHECKED_OPTION = "no option that was checked"
PODS_WAIT = "Pods that use this class wait."
NO_NODE_ADDED = "GKE adds no node for {options}."
OPTIONS_UNCHECKED = "{options} could not be checked: {names} no node pool and no machine type."
# §3.15: a node pool with accelerators that no taint keeps other pods off, in
# a cluster that also has an untainted node pool without accelerators.
GPU_POOL_MISSING_TAINT = "gpu-pool-missing-taint"
# §3.15 reads the pods on at most this many nodes of an unprotected pool, one
# server-filtered read each, and names at most this many workloads and this
# many of the cluster's other pools.
GPU_POOL_NODES_READ_MAX = 5
GPU_POOL_WORKLOADS_NAMED_MAX = 5
GPU_POOL_PLAIN_POOLS_NAMED_MAX = 3
FIELD_SELECTOR_KEY = "fieldSelector"
PODS_ON_NODE_SELECTOR = "spec.nodeName={node}"
# What stands for a node's name in a §3.15 finding's command: the read is one
# for each node, and a command that named the nodes would change with every
# replaced node, and the run's digest with it. The query is built with a
# plain token, which the URL encoding leaves as it is; the command that is
# published shows the slot as the procedure writes it.
NODE_NAME_PLACEHOLDER = "NODE_NAME"
NODE_NAME_SHOWN = "<node>"
DAEMONSET_KIND = "DaemonSet"
POD_FINISHED_PHASES = frozenset({"Succeeded", "Failed"})
# A container's resource fields, and the domain of NVIDIA's device resources:
# `nvidia.com/gpu`, and the other names that NVIDIA's device plugin can
# advertise: `nvidia.com/mig-…` for a MIG slice under its `mixed` MIG
# strategy, `nvidia.com/gpu.shared` for a shared GPU with
# `renameByDefault=true`.
CONTAINER_RESOURCE_FIELDS = ("requests", "limits")
GPU_RESOURCE_DOMAIN = "nvidia.com/"
# A quantity that declares none of a resource: `0`, `"0"`, `"0.0"`, or a zero
# with a suffix (`0m`). Chart templates write it for an optional resource.
ZERO_QUANTITY_RE = re.compile(r"^\s*[+-]?(?:0+(?:\.0*)?|\.0+)(?:[eE][+-]?\d+)?[A-Za-z]{0,2}\s*$")
NODE_POOL_OBJECT = "NodePool/{name}"
EXCERPT_SEPARATOR = "; "
# How a failed read is written to the log.
READ_FAILURE = "rc={rc}: {stderr}"
NO_STDERR = "no stderr"
# §3.15's grade when pods that request no GPU run on the pool now; without
# one it is the configuration alone, `SEVERITY`'s entry.
GPU_POOL_IN_USE_SEVERITY = "major"
# The sentences of a §3.15 finding's excerpt. The pods sentence comes before
# the list of other pools, so a long list is what a cut excerpt loses.
GPU_POOL_ACCELERATOR = "{count} x {kind}"
GPU_POOL_ACCELERATOR_COUNT_UNKNOWN = "?"
GPU_POOL_ACCELERATOR_KIND_UNKNOWN = "accelerator"
GPU_POOL_ACCELERATORS = "{accelerators} on {machine_type}"
GPU_POOL_NO_TAINT = "no NoSchedule or NoExecute taint in the pool's settings"
# Each pair is (one, several).
GPU_POOL_PLAIN_POOLS = (
    "the cluster also has an untainted node pool without accelerators ({pools})",
    "the cluster also has untainted node pools without accelerators ({pools})",
)
GPU_POOL_NO_NODE = "the pool has no node now, so no pod runs on it"
GPU_POOL_PODS_UNREAD = "the pods on its nodes were not read"
GPU_POOL_NODES_READ = "nodes read: {read} of {live}"
GPU_POOL_NO_STRAY_POD = (
    "no pod that requests no GPU runs on its nodes now ({nodes}; DaemonSet pods, system pods, finished pods and pods with a resource claim are not counted)"
)
GPU_POOL_STRAY_PODS = (
    "{count} pod that requests no GPU runs on its nodes now ({nodes}): {workloads}",
    "{count} pods that request no GPU run on its nodes now ({nodes}): {workloads}",
)
GPU_POOL_AND_MORE = " and {count} more"
UNKNOWN_MACHINE_TYPE = "an unknown machine type"
# Why §3.15 does not apply on Autopilot, and the one `limitations` sentence
# for a cluster whose pods read failed. The sentence carries no exit code, no
# tool output and no list of pools: it is read in chat, on a line the chat
# card caps, and in a cell of the ledger, which is the shorter of the two,
# and each finding's excerpt already says its pods were not read. It holds
# no semicolon, because a cluster's gaps are joined with one. The failure's
# detail goes to the log.
GPU_POOL_AUTOPILOT_REASON = "GKE Autopilot: GKE creates and manages the nodes, and exposes no user node pool whose taints could be missing."
GPU_POOL_PODS_UNREAD_LIMITATION = "pods on a GPU node pool with no taint could not be read, so such a pool's finding is graded on its settings alone"
# What a failed node pools read adds for §3.15 to that read's `limitations` sentence.
GPU_POOL_POOLS_UNREAD_CLAUSE = f"and {GPU_POOL_MISSING_TAINT} read no node pool's taints"
# §3.16: multi-value cloud.google.com/machine-family required nodeAffinity on a
# NAP-enabled Standard cluster without a ComputeClass.
NAP_MULTIFAMILY_NODE_AFFINITY = "nap-multifamily-node-affinity"
MACHINE_FAMILY_LABEL = "cloud.google.com/machine-family"
NODE_AFFINITY_IN_OPERATOR = "In"
MIN_MULTIFAMILY_VALUES = 2
NAP_MULTIFAMILY_SEVERITY = "minor"
NAP_MULTIFAMILY_IMPACT = (
    "Node auto-provisioning requires a single deterministic machine family to "
    "create a new node pool. Listing multiple `cloud.google.com/machine-family` "
    "values in required `nodeAffinity` without a ComputeClass prevents node "
    "auto-provisioning from selecting a target family, so scale-up falls back "
    "to the default family and fails (`no.scale.up.nap.pod.zonal.failing.predicates`) "
    "when existing node pools cannot satisfy the affinity."
)
NAP_MULTIFAMILY_AUTOPILOT_REASON = (
    "GKE Autopilot: admission rejects multi-value cloud.google.com/machine-family "
    "selectors and node affinities (autopilot-machine-family-selection-limitation)."
)
NAP_MULTIFAMILY_NO_NAP_REASON = (
    "Node auto-provisioning is disabled on this Standard cluster; multi-value "
    "cloud.google.com/machine-family nodeAffinity can still match existing manual "
    "node pools."
)
NAP_MULTIFAMILY_EXCERPT = (
    "required nodeAffinity lists multiple {label} values ({values}) on a NAP-enabled "
    "Standard cluster without selecting a ComputeClass"
)
# §3.17: Standard cluster with cluster-level NAP enabled where a direct TPU
# workload lacks a sufficient NAP TPU resource limit, or an auto-creating TPU
# ComputeClass has an explicit NAP TPU resource limit set below its slice size.
TPU_NAP_LIMIT_UNSET = "tpu-nap-limit-unset"
CLUSTER_LIST_FORMAT = (
    "json(name,location,locations,status,currentMasterVersion,autopilot.enabled,"
    "autoscaling.enableNodeAutoprovisioning,autoscaling.autoprovisioningLocations,"
    "autoscaling.resourceLimits,addonsConfig.configConnectorConfig.enabled,"
    "resourceLabels,nodePools)"
)
TPU_RESOURCE = "google.com/tpu"
TPU_ACCELERATOR_LABEL = "cloud.google.com/gke-tpu-accelerator"
TPU_TOPOLOGY_LABEL = "cloud.google.com/gke-tpu-topology"
RESTART_POLICY_ALWAYS = "Always"
# Canonical GCE TPU machine-type prefix -> GKE `cloud.google.com/gke-tpu-accelerator`
# / NAP `autoscaling.resourceLimits[].resourceType` identifier. Live `Node`
# labels take precedence; this map is the fallback for scaled-to-zero TPU pools.
TPU_MACHINE_PREFIX_TO_TYPE: dict[str, str] = {
    "ct3": "tpu-v3-device",
    "ct3p": "tpu-v3-slice",
    "ct4l": "tpu-v4-lite-device",
    "ct4p": "tpu-v4-podslice",
    "ct5l": "tpu-v5-lite-device",
    "ct5lp": "tpu-v5-lite-podslice",
    "ct5p": "tpu-v5p-slice",
    "ct6e": "tpu-v6e-slice",
    "tpu7x": "tpu7x",
    "tpu7": "tpu7",
}
# Default single-host slice topology implied when a scaled-to-zero TPU node pool
# omits `placementPolicy.tpuTopology`, keyed by `(tpu_type, chips_per_node)`.
TPU_SINGLE_HOST_TOPOLOGIES: dict[tuple[str, int], str] = {
    ("tpu-v4-podslice", 4): "2x2x1",
    ("tpu-v5-lite-podslice", 1): "1x1",
    ("tpu-v5-lite-podslice", 4): "2x2",
    ("tpu-v5-lite-podslice", 8): "2x4",
    ("tpu-v5-lite-device", 1): "1x1",
    ("tpu-v5-lite-device", 4): "2x2",
    ("tpu-v5-lite-device", 8): "2x4",
    ("tpu-v5p-slice", 4): "2x2x1",
    ("tpu-v6e-slice", 1): "1x1",
    ("tpu-v6e-slice", 4): "2x2",
    ("tpu-v6e-slice", 8): "2x4",
    ("tpu7x", 4): "2x2x1",
    ("tpu7", 4): "2x2x1",
}
TPU_MACHINE_CHIPS_RE = re.compile(r"-(\d+)t$")
TPU_TOPOLOGY_DELIMITER = "x"
TPU_TOPOLOGY_DIM_RE = re.compile(r"^[1-9]\d*$")
TPU_TOPOLOGY_MIN_DIMS = 2
TPU_MAX_SINGLE_HOST_CHIPS = 8
TPU_SINGLE_HOST_MAX_CHIPS_BY_TYPE: dict[str, int] = {
    # 4-chip/host families from `TPU_MACHINE_PREFIX_TO_TYPE` without entries in
    # `TPU_SINGLE_HOST_TOPOLOGIES` (keeps scaled-to-zero default topology
    # inference unchanged while giving multi-host classification exact ceilings).
    "tpu-v3-device": 4,
    "tpu-v3-slice": 4,
    "tpu-v4-lite-device": 4,
}
for _tpu_type, _tpu_chips in TPU_SINGLE_HOST_TOPOLOGIES:
    TPU_SINGLE_HOST_MAX_CHIPS_BY_TYPE[_tpu_type] = max(
        TPU_SINGLE_HOST_MAX_CHIPS_BY_TYPE.get(_tpu_type, 0), _tpu_chips
    )
TPU_TAINT_VALUE = "present"
TAINT_EFFECT_NO_SCHEDULE = "NoSchedule"
GKE_NODE_READINESS_TAINT_PREFIX = "readiness.k8s.io/"
TPU_ACCELERATOR_COUNT_LABEL = "cloud.google.com/gke-accelerator-count"
NODE_INSTANCE_TYPE_LABEL = "node.kubernetes.io/instance-type"
TPU_NAP_LIMIT_SEVERITY = "major"
TPU_NAP_LIMIT_IMPACT = (
    "Node Auto-Provisioning cannot create a TPU node pool for this workload or "
    "ComputeClass because the cluster's `autoscaling.resourceLimits` omits the "
    "requested TPU type or caps its maximum too low for the requested slice, "
    "leaving TPU pods Pending."
)
TPU_NAP_AUTOPILOT_REASON = (
    "GKE Autopilot: GKE manages TPU provisioning automatically and does not "
    "gate TPU workloads on user-configured cluster NAP `autoscaling.resourceLimits`."
)
TPU_NAP_NO_NAP_REASON = (
    "Cluster-level Node Auto-Provisioning (NAP) is disabled on this Standard cluster, "
    "so cluster `autoscaling.resourceLimits` do not govern TPU node pool creation."
)
TPU_NAP_POOLS_UNREAD_REASON = (
    "direct TPU workload(s) ({workloads}) require checking existing TPU node pools, "
    "and the node pools were not read: {failure}"
)
TPU_NAP_POOLS_UNREAD_LIMITATION = (
    f"{TPU_NAP_LIMIT_UNSET} could not verify existing TPU node pools for direct TPU "
    "workload(s) ({workloads}): the node pools were not read"
)
TPU_WORKLOAD_OMITTED_EXCERPT = (
    "requests {pod_chips} {resource} chip{pod_plural} on {tpu_type}{topology_clause} "
    "({required_chips} chip{req_plural} required), with no matching TPU node pool, "
    "and cluster NAP autoscaling.resourceLimits omits {tpu_type}"
)
TPU_WORKLOAD_MULTIHOST_OMITTED_EXCERPT = (
    "requests {pod_chips} {resource} chip{pod_plural} on {tpu_type}{topology_clause} "
    "({required_chips} chip{req_plural} per multi-host slice; NAP maximum must be > {required_chips}), "
    "with no matching TPU node pool, and cluster NAP autoscaling.resourceLimits omits {tpu_type}"
)
TPU_WORKLOAD_CAPPED_EXCERPT = (
    "requests {pod_chips} {resource} chip{pod_plural} on {tpu_type}{topology_clause} "
    "({required_chips} chip{req_plural} required), with no matching TPU node pool, "
    "and cluster NAP autoscaling.resourceLimits sets {tpu_type} maximum={limit} "
    "(< {required_chips} chip{req_plural})"
)
TPU_WORKLOAD_MULTIHOST_CAPPED_EXCERPT = (
    "requests {pod_chips} {resource} chip{pod_plural} on {tpu_type}{topology_clause} "
    "({required_chips} chip{req_plural} per multi-host slice), with no matching TPU node pool, "
    "and cluster NAP autoscaling.resourceLimits sets {tpu_type} maximum={limit} "
    "(must be > {required_chips} chips for atomic multi-host scaling)"
)
TPU_CC_CAPPED_CLAUSE = (
    "{tpu_type}{topology_clause} ({requirement}), but cluster NAP "
    "autoscaling.resourceLimits explicitly caps {tpu_type} maximum={limit}"
)
TPU_CC_ZERO_CLAUSE = (
    "{tpu_type}{topology_clause}, but cluster NAP "
    "autoscaling.resourceLimits explicitly sets {tpu_type} maximum={limit}"
)
TPU_CC_EXCERPT_PREFIX = "nodePoolAutoCreation is enabled with TPU priority "
# The name GKE gives the cluster-level default ComputeClass.
CLUSTER_DEFAULT_CLASS = "default"
# §3.14: CapacityBuffer readiness check (autoscaling.x-k8s.io/v1beta1, GKE 1.35.2+).
# Queried outside the main dump gate so clusters earlier than 1.35.2 without the CRD
# map cleanly to `checks_not_applicable` instead of failing the dump gate.
CAPACITY_BUFFER_CHECK = "capacity-buffer-not-ready"
CAPACITY_BUFFER_RESOURCE = "capacitybuffers.autoscaling.x-k8s.io"
CAPACITY_BUFFER_KIND = "CapacityBuffer"
KUBECTL_CHUNK_SIZE_ARG = "--chunk-size=500"
RESOURCE_TYPE_ABSENT_MARKERS = ("doesn't have a resource type", "no matches for kind")
CAPACITY_BUFFER_READY_FOR_PROVISIONING = "ReadyForProvisioning"
CAPACITY_BUFFER_LIMITED_BY_QUOTAS = "LimitedByQuotas"
CAPACITY_BUFFER_READY = "Ready"
CAPACITY_BUFFER_PROVISIONING = "Provisioning"
# Upstream kubernetes/autoscaler v1beta1 sets Provisioning=False (BufferIsEmpty)
# when desired replicas resolve to 0 (spec.replicas == 0, or a dynamic
# scalableRef buffer whose target is scaled to 0 with LimitedByQuotas != True).
CAPACITY_BUFFER_EMPTY_REASON = "BufferIsEmpty"
# Upstream v1beta1 emits ReadyForProvisioning, LimitedByQuotas, and Provisioning
# with no Ready condition in steady state (healthy buffers remain
# Provisioning=True / FakePodsInjected). When a controller also reports an
# integer status.readyReplicas below status.replicas (>0), wait 15 minutes from
# Provisioning's lastTransitionTime before flagging sustained shortfall.
CAPACITY_BUFFER_PROVISIONING_GRACE_S = 900
SECONDS_PER_MINUTE = 60
CAPACITY_BUFFER_MESSAGE_MAX_CHARS = 500
CAPACITY_BUFFER_SEVERITY_MAJOR = "major"
CAPACITY_BUFFER_SEVERITY_CRITICAL = "critical"
CAPACITY_BUFFER_NOT_APPLICABLE_REASON = (
    "Cluster API server does not serve capacitybuffers.autoscaling.x-k8s.io (requires GKE 1.35.2+)."
)
CAPACITY_BUFFER_IMPACT = (
    "CapacityBuffer cannot hold pre-warmed node headroom, so incoming workloads "
    "face cold scale-up delays or capacity exhaustion when traffic spikes."
)
RFC3339_UTC_SUFFIX = "Z"
RFC3339_UTC_OFFSET = "+00:00"
RFC3339_FRACTIONAL_RE = re.compile(r"(\.\d{6})\d+")
# What `_priority_family` returns for the N1 machine types whose names do not
# lead with the family (`custom-4-8192`, `f1-micro`, `g1-small`), and the family they are.
N1_TYPE_PREFIXES = frozenset({"custom", "f1", "g1"})
N1_FAMILY = "n1"
ERROR_EXCERPT_CHARS = 300
STDERR_EXCERPT_CHARS = 200
# `2026-09-30T14:43:39`: an RFC 3339 log timestamp cut to whole seconds.
TIMESTAMP_TO_SECONDS_CHARS = 19
# A `google.type.Money` carries `units` plus `nanos` billionths of a unit.
NANOS_PER_UNIT = 1e9

# A cluster target is `<project>/<location>/<name>`, the qualified name
# `collect.py` publishes: a bare name is not unique once two locations of one
# project hold a cluster of the same name, and `finish` refuses a document that
# lists one name twice. Project-scoped checks keep `project/<id>`.
QUALIFIED_TARGET_SEPARATOR = "/"
PROJECT_TARGET_PREFIX = "project/"
# A cluster the collector never read: not running, or its credentials failed.
# The nothing-collected guard does not count it as read.
UNREACHABLE_OUTCOME = "unreachable"
GATE_FAILED_OUTCOME = "gate-failed"
COLLECTED_OUTCOME = "collected"
# On a `project/<id>` entry whose `clusters list` completed and came back
# empty -- never a failed or zone-incomplete one. `audit_report.py` reads it
# (as `CLUSTERS_LISTED_KEY`) to tell a fleet with no clusters from a run that
# lost them, so the cluster checks' kind gap does not pin the run partial.
CLUSTERS_LISTED_KEY = "clusters_listed"
# §1's scope is the declared scope the agent passes, else every project the credential can see. These four are copied
# from `fleet_waste.py`, whose discovery this mirrors: a failed or narrowed
# project listing is one `project/UNENUMERATED_PROJECTS` target, so the loss
# is a row the document accounts for rather than a fleet that shrank to one
# project, and a project whose Kubernetes Engine API is off holds no cluster.
UNENUMERATED_PROJECTS_TARGET = PROJECT_TARGET_PREFIX + "UNENUMERATED_PROJECTS"
NO_PROJECT_IN_SCOPE_ERROR = (
    "no project in scope: there is no active gcloud project and `gcloud projects list` "
    "returned none, so this credential sees nothing to audit"
)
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
import credential_proxy_client  # noqa: E402
# The per-cluster kubeconfig directory: `credential_proxy_client.kubeconfig_dir`,
# the one resolver ($KUBE_AGENTS_KUBECONFIG_DIR when set, else
# `$HERMES_HOME/.kubeconfigs`), read once at import.
KUBECONFIG_DIR = credential_proxy_client.kubeconfig_dir()
import logging_reads  # noqa: E402
# The Config Connector read that `main` adds to the manifest: this stream's
# `manifest` fixes can edit Config Connector declarations, and `finish` says so
# on a fix whose object Config Connector does not apply.
import kcc_health  # noqa: E402

# The scope this collector was handed, set by main from the scope flags.
declared_scope = fleet_scope_args.DeclaredScope()

SCOPED_RUN_NOTE = (
    "scope narrowed to project {project!r} by `--project`: discovery was skipped, so no other "
    "project in this fleet was named or read, and this run cannot speak for their clusters."
)
API_DISABLED_MARKERS = ("SERVICE_DISABLED", "accessNotConfigured", "has not been used in project")
# Which project a refusal names, and whether it is the listed project's own:
# `collect.refusal_owner`, the one rule the collectors share; `refusal_owner`
# below reads it from there. The read it makes; `collect_fleet` answers a
# repeat of it from the first answer.
PROJECT_DESCRIBE_ARGV = ["gcloud", "projects", "describe"]
# §3.8's read. Its answer depends on region and machine type only, so
# `_advising_once` answers a repeat from the first success.
CAPACITY_HISTORY_ARGV = ["gcloud", "beta", "compute", "advice", "capacity-history"]
# gcloud's word for a zone that timed out during `clusters list`: the command
# still exits 0, with the clusters the other zones returned and this line on
# stderr, so the silent zone's clusters would read as nonexistent. See
# `fleet_drift.ZONE_TIMEOUT_MARKER`.
ZONE_TIMEOUT_MARKER = "did not respond"
# When the collector stops starting project reads, in seconds from its own
# start; `fleet_waste.py` carries the same bound for the same 600 s terminal
# call, and its comment has the reasoning. A project not reached by then
# becomes a `gate-failed` `project/<p>` target. It does not bound the
# cluster reads, which every fleet collector in this directory leaves open.
PROJECT_READ_DEADLINE_S = 420
# `gcloud projects list`'s own timeout; `fleet_waste.py` carries the same one
# and its reasoning.
PROJECTS_LIST_TIMEOUT_S = 240
PROJECT_DEADLINE_ERROR = (
    "not read: the collector stops starting project reads {budget} s after it starts, so the "
    "run can end inside its terminal timeout with a manifest, and this project's turn came "
    "after that. Rerun with `--project {project}` to read it on its own."
)
NO_CLUSTER_QUOTA_REASON = (
    "project {project!r} holds no cluster, so there is no region whose quota a cluster "
    "could exhaust"
)
# `regions describe` lists no `<FAMILY>_CPUS` metric for N4, C4, N4D, C4D and
# the other newer families. Their limits are in Service Usage's
# `cpus_per_vm_family` metric, which carries no usage, so §3.7's usage ratio
# cannot be taken for them. Noted, because a region with no such metric would
# otherwise read as a region with headroom.
FAMILY_QUOTA_UNMEASURED_NOTE = (
    "quota-exhaustion-risk did not measure the per-family CPU quota of {families} in {region}: "
    + collector_run.FAMILY_QUOTA_UNMEASURED_REASON
)
# The DR parity pre-check's note for a pool whose failover vCPUs it could not
# check against its family's quota in the DR region, so the region does not
# read as matching on a quota nobody measured. In the report's `notes`, not
# `limitations`: no `regions describe` read will ever list the metric. It
# carries no node or vCPU count, which change run to run and would defeat
# `manifest_delta`'s precheck on an unchanged fleet.
DR_FAMILY_QUOTA_UNMEASURED_NOTE = (
    "DR regional parity did not measure the per-family CPU quota of NodePool/{pool} ({machine_type}) "
    "in {region}: " + collector_run.FAMILY_QUOTA_UNMEASURED_REASON
)
FAMILY_LIST_SEPARATOR = ", "
# The families with a Service Usage per-family CPU bucket and no `regions
# describe` metric; owned by `collector_run`, which §3.12's reader shares.
PER_FAMILY_CPU_QUOTA_FAMILIES = collector_run.PER_FAMILY_CPU_QUOTA_FAMILIES
# A target's non-gap collector note (`findings-document.md`, `notes`).
NOTES_KEY = "notes"
# The fields `pool_families_by_region` reads off a discovery listing.
CLUSTER_LOCATION_FIELD = "location"
POOL_CONFIG_FIELD = "config"
POOL_MACHINE_TYPE_FIELD = "machineType"
NOTHING_COLLECTED_ERROR = (
    "nothing collected: none of the {count} project(s) in scope yielded a target -- each failed "
    "its cluster listing, went unread past the deadline, reached none of its clusters, or has "
    "the Compute Engine API off and no cluster. First: {first}"
)
# The opening of the note a filtered `projects list` leaves: the listing
# succeeded, so like the `--project` note it says what a run may have
# missed, never why nothing was collected.
FILTERED_LISTING_NOTE = "`gcloud projects list` rc=0 did not name the active project"
# Appended to the every-project-failed error when discovery itself failed:
# the active-project fallback is why the run held one project to fail, and the
# error is the one line §2 tells the worker to report.
DISCOVERY_FAILED_SUFFIX = "; project discovery also failed: {error}"
# `NOTHING_COLLECTED_ERROR`'s `first` when no target carries an error: the one
# way a project yields nothing without recording why.
NO_TARGET_REASON = (
    "no project in scope recorded an error, so each holds no cluster and has the Compute Engine API off"
)

# §2's standard exclusions. S1's list is the one `fleet_waste.py` and
# `collect.py` carry, copied rather than imported: this collector borrows only
# three leaf parsers from its siblings, imported inside the checks that use them,
# so a change to either sibling's exclusions cannot move this stream's.
SYSTEM_NAMESPACES = frozenset(
    {
        "kube-system", "kube-public", "kube-node-lease", "gmp-system", "gmp-public", "gke-gmp-system",
        "cnrm-system", "configconnector-operator-system", "krmapihosting-system", "istio-system",
        "asm-system", "anthos-identity-service", "gatekeeper-system", "composer-system",
        # Config Sync's ResourceGroup controller (config-management-* covers the rest).
        "resource-group-system",
    }
)
SYSTEM_NAMESPACE_PREFIXES = ("gke-", "config-management-")
ADDON_MANAGER_LABEL = "addonmanager.kubernetes.io/mode"
# The node label a workload selects a ComputeClass by, and a node pool
# carries to serve one; and the GPU resource and taint key §3.9 reads.
COMPUTE_CLASS_LABEL = "cloud.google.com/compute-class"
GPU_RESOURCE = "nvidia.com/gpu"
# A toleration with this operator and no key tolerates every taint.
TOLERATION_EXISTS = "Exists"
# GKE's built-in compute classes, as GKE documents them: selected through the
# same nodeSelector key, but provided by GKE rather than defined as
# `ComputeClass` objects, so a dump that lacks them does not mean the reference
# dangles. Matched exactly, because a nodeSelector value is case-sensitive and
# `balanced` selects nothing. Autopilot provides all of them; a Standard
# cluster provides only the two it can run Autopilot workloads through, so a
# Standard workload selecting `Balanced` stays Pending.
AUTOPILOT_BUILT_IN_COMPUTE_CLASSES = frozenset(
    {"Balanced", "Scale-Out", "Performance", "Accelerator", "autopilot", "autopilot-arm", "autopilot-spot"}
)
STANDARD_BUILT_IN_COMPUTE_CLASSES = frozenset({"autopilot", "autopilot-spot"})
OPT_OUT_LABEL = "kubeagents.x-k8s.io/stockout-audit"
OPT_OUT_VALUE = "exempt"
# §2's "non-production": one of these as a `-`/`_`-delimited token of a name,
# or as the value of one of the label keys below.
NON_PRODUCTION_TOKENS = frozenset({"test", "staging", "stage", "dev", "sandbox", "qa"})
ENVIRONMENT_LABEL_KEYS = ("environment", "env", "stage", "tier")
NAME_TOKEN_RE = re.compile(r"[-_]")
# §3.7 is about node capacity -- "GPU/TPU/CPU limits" in its own words -- and a
# region describe returns every Compute quota there is, 164 of them on
# `us-east4`. Without this filter a project at 92% of `BACKEND_BUCKETS` or
# `AFFINITY_GROUPS` publishes a `critical` stockout finding, and 95 of the 164
# metrics have nothing to do with whether the autoscaler can get a node.
_CAPACITY_QUOTA_RE = re.compile(r"(?:^|_)(?:CPUS|GPUS)(?:_ALL_REGIONS)?$|TPU")
# A `COMMITTED_*` metric limits how much capacity committed-use discounts can
# buy. At 100% it caps nothing the autoscaler asks for: nodes are bounded by
# the ordinary quota beside it.
_COMMITMENT_QUOTA_PREFIX = "COMMITTED_"
# How full a pool has to be for the ceiling arm to fire. §3.9 calls the
# ceiling "a hard stop, not a soft one, so 'close to it' means measurably
# close, not a judgment call".
NODEPOOL_CEILING_FRACTION = 0.9
# How each arm of §3.9 opens its excerpt clause. The arms share a slug, an
# object kind and a severity, so the excerpt is the one field that says which
# fired: audit_report.py's declared-intent join reads these two prefixes
# (`ZONE_LOCKED_ARM_MARK`, `CEILING_ARM_MARK`) to move a declared zone-locked
# pool and leave a pool at its ceiling a finding, and a test pins its copies
# to these. Reword them here and there together, never one side alone.
ZONE_LOCKED_ARM_PREFIX = "single-zone ("
CEILING_ARM_PREFIX = "at its autoscaling ceiling:"

# §3.9's Impact, one per arm. The arms share a slug and nothing else, so no
# single sentence is true of both: the zone-locked arm is about a stockout in
# one zone, and the ceiling arm fires on regional pools spanning three of
# them, where a zonal-stockout sentence is simply false. The blended sentence
# this replaces claimed both at once ("locked to a single zone or near its
# scaling ceiling: any zonal stockout or scale event halts cluster
# auto-scaling") and so was half wrong whichever arm published it.
_IMPACT_ZONE_LOCKED = (
    "Node pool is locked to a single zone: a stockout in that zone halts "
    "scale-up of this pool, and pods that can only run there -- pinned by a "
    "nodeSelector, or by a PersistentVolume that is a zonal disk in that zone "
    "-- stay Pending. The autoscaler backs off the failing node group on its "
    "own and keeps scaling the others, so the stall belongs to this pool "
    "rather than the cluster, until enough nodes cluster-wide go unready to "
    "trip the autoscaler's 45% health check and stop every operation."
)
# The ceiling arm's Impact is assembled rather than stored, because three of
# its clauses are contingent and the previous single sentence asserted all
# three unconditionally. See `_ceiling_impact`.
_CEILING_AT_LIMIT = "The pool is at its effective node ceiling ({live}/{ceiling}), so the autoscaler adds no further node to it"
_CEILING_NEAR_LIMIT = "The pool is at {percent:.0f}% of its effective node ceiling ({live}/{ceiling}), so at most {headroom} more {noun} can be added before scale-up stops there"
# Cluster autoscaler skips a node group only on `currentTargetSize >=
# MaxSize`, and target size is what it compares -- not the live Node count
# this check can see. A pool at 27 live may already be targeting 30.
_CEILING_TARGET_CAVEAT = (
    " -- and fewer if the autoscaler's target already sits above the live count, "
    "which is what it actually compares."
)
# Arm 2 does not require `not has_nap`, so on a NAP cluster every at-ceiling
# pool lands here, single-zone ones included. NAP creates a new pool for
# pending workloads, so "the next scale-up stops there" is false of the
# cluster even where it is true of the pool.
_CEILING_NAP_CLAUSE = (
    " Node auto-provisioning is on, so the cluster can create a different pool "
    "instead; what stops is this pool's growth, not the cluster's."
)
# "The limit is configuration rather than anything about supply" was the
# earlier claim and it is only half true. The *value* is configuration --
# nothing shrinks `maxSize` at runtime -- but reaching it is often a supply
# artefact: when one zonal MIG is backed off the autoscaler pushes the whole
# delta into the surviving zones, so "27/30" can be the footprint of a
# stockout next door. Regional CPU quota can also bind below the field.
_CEILING_SUPPLY_CLAUSE = (
    " That ceiling is configuration, not capacity -- but the pool may have "
    "reached it because scale-up was displaced here from a zone that could not "
    "supply, or because regional quota binds below the configured limit."
)

# §3.10(a): the reservation affinities that silently bypass a ComputeClass's
# priority chain.
BYPASSING_RESERVATION_AFFINITIES = ("AnyBestEffort", "Automatic")
# §3.10(d): the node pool affinity that consumes named reservations and nothing
# else, so a pool that carries it has no on-demand fallback.
POOL_SPECIFIC_RESERVATION = "SPECIFIC_RESERVATION"
# The path segments that come before the owner project and before the name in
# an affinity value that is a path: `projects/<owner>/reservations/<name>`.
RESERVATION_OWNER_SEGMENT = "projects"
RESERVATION_NAME_SEGMENT = "reservations"
# §3.10(c) on a shared reservation, read from the v1 `Reservation.shareSettings`
# that `gcloud compute reservations list` returns (Compute Engine REST v1,
# `ShareSettings`; discovery document revision 20261106). `shareType` is one of
# LOCAL, SPECIFIC_PROJECTS, ORGANIZATION and SHARE_TYPE_UNSPECIFIED, and an
# absent `shareSettings` or `shareType` is LOCAL. `projectMap` is valid only
# under SPECIFIC_PROJECTS and maps a consumer's project ID to
# `{"projectId": <the same ID>}`. The beta-only `folderMap` and `projects`
# are not v1 fields and are not read.
SHARE_SETTINGS_FIELD = "shareSettings"
SHARE_TYPE_FIELD = "shareType"
SHARE_PROJECT_MAP_FIELD = "projectMap"
SHARE_PROJECT_ID_FIELD = "projectId"
SHARE_TYPE_LOCAL = "LOCAL"
SHARE_TYPE_SPECIFIC_PROJECTS = "SPECIFIC_PROJECTS"
SHARE_TYPE_ORGANIZATION = "ORGANIZATION"
# What a `projectMap` entry may name: a project ID (GCP's own rule: 6 to 30
# characters, a lowercase letter first, lowercase letters, digits and hyphens,
# no trailing hyphen), or a project number. Anything else is dropped and
# counted, so no free text from the API reaches the excerpt the model reads.
PROJECT_ID_RE = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
PROJECT_NUMBER_RE = re.compile(r"[0-9]+")
# How many consumer projects one list in the excerpt names; the rest are
# counted. `audit_report.py` clips an excerpt at 2,000 characters, and a
# shared reservation can name dozens of consumers.
SHARED_RESERVATION_CONSUMERS_NAMED_MAX = 10
# The clauses a flagged shared reservation adds to its excerpt. The owner
# project always consumes its own reservation and the API refuses it in the
# share list, so `projectMap` never names it: the counts are "besides the owner".
SHARED_WITH_PROJECTS = "shareType=SPECIFIC_PROJECTS with {count} consumer project(s) besides the owner"
SHARED_WITH_NO_PROJECT = "shareType=SPECIFIC_PROJECTS with no consumer project besides the owner in projectMap"
SHARED_CONSUMERS_UNSPLIT = "consumer projects, not compared with the declared scope on this run: {projects}"
SHARED_CONSUMERS_IN_SCOPE = "in the declared scope ({count}): {projects}"
SHARED_CONSUMERS_OUT_OF_SCOPE = "outside the declared scope ({count}): {projects}"
SHARED_CONSUMERS_NONE = "none"
# The API keys `projectMap` by project number even when the share was made by
# ID, so a numeric consumer is matched against the declared projects' numbers,
# read with the describe that `collect.refusal_owner` already makes (one
# read per declared project per run, and only for an idle shared reservation
# with a numeric consumer). A number that matches none is outside the scope
# only when every declared project's number was read; otherwise it stays
# here, neither inside nor outside (as
# `fleet_scope_args.PROJECT_NUMBER_UNRESOLVED_ERROR` refuses to guess).
SHARED_CONSUMERS_UNRESOLVED = (
    "project numbers not compared with the declared scope, since not every declared project's number was read ({count}): {projects}"
)
PROJECT_NUMBER_FORMAT = "value(projectNumber)"
# The project-number read as a finding's command shows it: one read for each
# declared project, so the project is a slot, as NODE_NAME_SHOWN is for §3.15.
PROJECT_NUMBER_READ_SHOWN = f"gcloud projects describe <project> --format '{PROJECT_NUMBER_FORMAT}'"
# A number read has to fit in what is left of the run's budget
# (`collect_fleet`'s deadline): a read started later is not made, and the
# project counts as not read. The read's own timeout is the collector's.
SCOPE_NUMBER_READ_S = DEFAULT_TIMEOUT_S
# Why a declared project's number was not read, as the excerpt names it. No
# stderr: the class is what the reader needs, and a refusal's text is not
# for the model.
NUMBER_READ_TIMED_OUT = "timed out"
NUMBER_READ_FAILED = "rc={rc}"
NUMBER_READ_NOT_A_NUMBER = "not a number"
NUMBER_READ_NO_TIME = "not read before the run's deadline"
NUMBER_READ_UNREAD = "a declared project the install could not read"
NUMBER_READ_ITEM = "{project} ({reason})"
SHARED_NUMBERS_NOT_READ = "declared projects whose number was not read: {projects}"
# Set on a §3.10(c) hit whose split used the project-number reads; removed by
# `collect_project`, which stamps the read onto the hit's command.
NUMBERS_READ_KEY = "_scope_numbers_read"
# (one, several) for the `projectMap` entries dropped as not a project ID.
SHARED_CONSUMERS_REJECTED = (
    "1 projectMap entry that is not a project ID or number was omitted",
    "{count} projectMap entries that are not project IDs or numbers were omitted",
)
SHARED_WITH_ORGANIZATION = (
    "shareType=ORGANIZATION: any project in the organization can consume it, and the API lists no consumer projects for this share type"
)
# The clause that follows the idle count of a flagged shared reservation's
# excerpt, ahead of its consumers, when a project besides the owner may
# consume it. A node pool or ComputeClass in another project cannot find it
# by its bare name: GKE's node pool takes
# `--reservation=projects/<owner>/reservations/<name>` and a ComputeClass's
# `reservations.specific[]` entry takes `name` plus `project` ("To use a shared
# reservation from a different project, this field is required"), so the
# excerpt names it by this reference.
SHARED_RESERVATION_REFERENCE = "a project besides the owner may consume it as projects/{owner}/reservations/{name}"
# The consumer's side of the same reservation, right after the reference (#8343):
# the two spellings a consumer project writes, and the grant without which
# neither finds anything. GKE's "Consuming reserved zonal resources" has the
# owner project bind a custom role holding `compute.reservations.list` to
# the consumer's GKE service agent, addressed by the consumer's project
# NUMBER, which is what `projectMap` carries. Written by the collector and
# not left to the SOP: two SOP wordings asking the worker to say this were
# not followed on a live install (it wrote the owner's side only), and the
# excerpt is adopted verbatim at `finish`. Advice for the owner project; the
# audit grants nothing.
SHARED_RESERVATION_CONSUMER_SIDE = (
    "a consumer project names it as --reservation-affinity=specific "
    "--reservation=projects/{owner}/reservations/{name} on a node pool, or name: {name} with project: {owner} "
    "in a ComputeClass, and finds it only once the owner project grants a custom role holding "
    "compute.reservations.list to the consumer's GKE service agent: {agents}"
)
SHARED_RESERVATION_SERVICE_AGENT = "service-{number}@container-engine-robot.iam.gserviceaccount.com"
# The agent's address when the consumer is not named by number: a consumer
# given by project ID, or any consumer of an ORGANIZATION share.
SHARED_RESERVATION_SERVICE_AGENT_BY_ID = "service-<project number of {project}>@container-engine-robot.iam.gserviceaccount.com"
SHARED_RESERVATION_SERVICE_AGENT_ANY = "service-<consumer project number>@container-engine-robot.iam.gserviceaccount.com"
SHARED_RESERVATION_SERVICE_AGENTS_MORE = "and {count} more"
# How many service-agent addresses the consumer side spells out. It sits
# ahead of the consumer list on a line `audit_report.MAX_EXCERPT_CHARS`
# clips, and the list's own cap (`SHARED_RESERVATION_CONSUMERS_NAMED_MAX`)
# is sized for that list alone, so a long share keeps the scope split whole.
# The numbers past this are in the list that follows.
SHARED_RESERVATION_SERVICE_AGENTS_NAMED_MAX = 3
MISSING_RESERVATION_SEVERITY = "critical"
MISSING_RESERVATION_IMPACT = (
    "This node pool can consume only the named reservation, and that reservation does not exist in any of the "
    "pool's zones, so the pool cannot add a node; with autoscaling on, the autoscaler reports "
    "`scale.up.error.reservation.not.found`."
)
# The `needs_triage` marker on a §3.10(d) finding, and on a §3.11 finding for
# `scale.up.error.reservation.not.found`: each fix creates billed
# capacity or replaces the node pool, so the automatic sweep opens no pull
# request for it even if the published remediation is a manifest. Read by
# `triage_markers` in audit_report.py, as `NEW_COMPUTE_CLASS_TRIAGE` is.
RESERVED_POOL_TRIAGE = "reserved-pool"
# Entry keys that carry the two halves of §3.10(d) to `collect_fleet`, which
# removes them: a cluster's pools bound to named reservations, and a project's
# `{reservation name: zones}`.
RESERVED_POOLS_KEY = "_reserved_pools"
RESERVATION_ZONES_KEY = "_reservation_zones"
# §3.10(b), where the class status does not name the reservation. The sentence
# of the finding, and the entry key for a cluster's ComputeClass rules that
# consume only the reservations they name (`SPECIFIC_RESERVATION_AFFINITY`).
# `collect_fleet` removes the key.
CLASS_RESERVATION_MISSING_IMPACT = (
    "A rule of this ComputeClass consumes only a named reservation, and that reservation does not exist in a zone "
    f"that the rule can use, so GKE cannot use that rule: {CLASS_RULE_UNUSED_EFFECT}"
)
RESERVED_CLASSES_KEY = "_reserved_classes"
# Whose zones one named reservation of a class rule is compared in. In order:
# the zones of its own `reservations.specific[]` item, the rule's
# `location.zones`, and the zones in which the cluster makes nodes for the
# class. The words are part of the finding's excerpt.
CLASS_ZONES_OF_RESERVATION = "its own"
CLASS_ZONES_OF_RULE = "rule"
CLASS_ZONES_OF_CLUSTER = "cluster"
# The `needs_triage` marker on a §3.10(b) finding: one fix creates a
# reservation, which is billed, and the other fix changes the reservation rule
# of the class. The automatic sweep opens no pull request for it. Read by
# `triage_markers` in audit_report.py, as `NEW_COMPUTE_CLASS_TRIAGE` is.
RESERVED_CLASS_TRIAGE = "reserved-class"
# §3.10's slug, on the lines that file the ComputeClass forms.
RESERVATION_MISMATCH_RISK = "reservation-mismatch-risk"
# The excerpt texts of the reservation comparisons (§3.10(b) and (d)): where
# one named reservation was found, the zones in which a class rule's
# reservation was compared, and one class rule.
RESERVATION_FOUND_EXCERPT = "reservation {name}{compared}: found {where} of project {owner}"
RESERVATION_FOUND_ONLY_IN = "only in {zones}"
RESERVATION_FOUND_IN_NO_ZONE = "in no zone"
RESERVATION_ZONE_JOINER = ", "
CLASS_COMPARED_ZONES_EXCERPT = ", compared in {zones_of} zones {zones}"
CLASS_RULE_EXCERPT = "priority {rule}: reservations.affinity={affinity}; {found}"
RESERVATION_EXCERPT_JOINER = "; "
# Between the Impact sentences of a class that has the forms (a) and (b).
RESERVATION_IMPACT_JOINER = " "
# Between the commands of a class candidate, which rests on more than one read.
RESERVATION_COMMAND_JOINER = "; "
# What `_record_uncompared_reservations` calls the users of a reservation that
# it could not compare: the start of the sentence, and the noun.
RESERVED_POOLS_SUBJECT = "these node pools consume only a named reservation"
RESERVED_POOLS_NOUN = "node pools"
RESERVED_CLASSES_SUBJECT = "these ComputeClasses have a rule that consumes only a named reservation"
RESERVED_CLASSES_NOUN = "ComputeClasses"
# §3.11 for `scale.up.error.reservation.not.found`: the sentence of this id,
# since the check's own sentence is about supply, quota and pod IPs. It says
# what the log shows and gives the condition, not a present state: an entry
# can be 24 hours old, and the owner can have made the reservation since.
RESERVATION_NOT_FOUND_IMPACT = (
    "The autoscaler tried to add a node to a node pool that can consume only a named reservation, and that "
    "reservation was not found. While the reservation is not in one of the pool's zones, or this project cannot "
    "consume it, the pool cannot add a node."
)
# The slug of §3.11.
AUTOSCALER_CHECK = "autoscaler-out-of-resources"
# The kind of a §3.11 finding's object, `ScaleUpError/<message id>`.
SCALE_UP_ERROR_KIND = "ScaleUpError"
# Entry key that carries the instance groups of that id's entries to
# `collect_fleet`, which removes it: §3.10(d) files the same fault on the
# node pool, and one fault is one finding.
RESERVATION_SIGN_GROUPS_KEY = "_reservation_sign_groups"
# The key of a reserved pool's instance group names, which `reserved_pool`
# writes and `file_reserved_pools` reads.
RESERVED_POOL_GROUPS_KEY = "groups"
# How many more instance groups the excerpt of that id names after the first;
# the rest are a count.
RESERVATION_SIGN_MORE_GROUPS_SHOWN = 5
# Internal snapshot key populated on a cluster entry only when DR parity is
# active for a sweep, and popped by `collect_fleet` before emitting the manifest.
DR_CLUSTER_SNAPSHOT_KEY = "_dr_snapshot"
# Internal raw cluster metadata carried on a `not_running_entry` so DR pairing
# sees non-RUNNING standby/primary clusters and their `resourceLabels`, then
# popped by `collect_fleet` before emitting `manifest["clusters"]`.
DR_NOT_RUNNING_CLUSTER_KEY = "_dr_cluster"

# §3.7 DR regional machine-family parity pre-check constants.
DR_PARITY_REPORT_KEY = "dr_region_parity"
DR_PARITY_CHECK_NAME = "dr-region-machine-family-capacity"
DR_ROLE_LABEL_KEYS = ("dr-role", "dr_role", "failover-role", "failover_role", "topology-role")
DR_PRIMARY_ROLE_VALUES = frozenset({"primary", "active"})
DR_SECONDARY_ROLE_VALUES = frozenset({"dr", "secondary", "standby", "failover"})
DR_PAIR_LABEL_KEYS = ("dr-pair", "dr_pair", "failover-pair", "failover_pair")
DR_TARGET_REGION_LABEL_KEYS = (
    "dr-region",
    "dr_region",
    "failover-region",
    "failover_region",
    "secondary-region",
    "secondary_region",
)
DR_TARGET_CLUSTER_LABEL_KEYS = (
    "dr-cluster",
    "dr_cluster",
    "failover-cluster",
    "failover_cluster",
    "secondary-cluster",
    "secondary_cluster",
)
DR_PRIMARY_CLUSTER_LABEL_KEYS = ("primary-cluster", "primary_cluster")
DR_ANNOTATION_PREFIXES = ("kubeagents.x-k8s.io/", "dr.kubeagents.x-k8s.io/")
DR_CLUSTER_METADATA_FIELDS = ("resource_labels", "resourceLabels", "labels", "annotations")
DR_KNOWLEDGE_GLOB = "*.md"
DR_KNOWLEDGE_PAIR_KEYS = ("dr_pairs", "primary_dr_pairs")
DR_CAUSE_CAPACITY = "capacity"
DR_CAUSE_QUOTA = "quota"
DR_CAUSE_CAPACITY_AND_QUOTA = "capacity,quota"
DR_CPUS_QUOTA_METRIC = "CPUS"
DR_GPUS_QUOTA_SUFFIX = "GPUS"
DR_SEVERITY_CRITICAL = "critical"
DR_SEVERITY_MAJOR = "major"
DR_SOURCE_CLI = "cli"
DR_SOURCE_CLUSTER_METADATA = "cluster-metadata"
DR_SOURCE_CLUSTER_PAIR_PREFIX = "cluster-pair:"
DR_SOURCE_KNOWLEDGE_PREFIX = "knowledge:"
DR_SOURCE_FIXTURE_PREFIX = "fixture:"
DR_MACHINE_TYPES_ARGV = ("gcloud", "compute", "machine-types", "list")
DR_REGIONS_DESCRIBE_ARGV = ("gcloud", "compute", "regions", "describe")
DR_MACHINE_TYPE_ZONE_FILTER_FMT = "zone ~ ^{region}- AND deprecated.state!=OBSOLETE"
DR_MACHINE_TYPES_FORMAT = "json(name,zone,guestCpus,deprecated.state)"
DR_EMPTY_LIST_STDERR = "Listed 0 items."
DR_DEPRECATED_UNAVAILABLE_STATES = frozenset({"OBSOLETE", "DELETED"})
DR_POOL_NODE_COUNT_FIELDS = ("currentNodeCount", "liveNodeCount", "nodeCount", "initialNodeCount")
DR_DEFAULT_UNSPECIFIED_NODE_COUNT = 1
DR_COMPATIBILITY_CHECKS = (
    "CPU platform (architecture, instruction sets such as AVX/AVX-512, and memory-to-vCPU ratio)",
    "Local SSD support, NVMe/SCSI interface, and partition sizing",
    "GPU or accelerator model, count, driver/CUDA version, and interconnect compatibility",
    "Node image (COS/Ubuntu) and kernel/driver support for the replacement machine generation",
    "Minimum CPU platform (minCpuPlatform) constraints on node pools or workloads",
)
DR_STAGING_TEST_ADVICE = (
    "Run a staging workload compatibility and failover scale-up test on the alternative "
    "machine family before changing any production node pool or ComputeClass."
)
DR_QUOTA_STAGING_ADVICE = (
    "Validate regional quota headroom and run a staging failover scale-up test in the DR "
    "region before changing any production node pool or ComputeClass."
)
DR_QUOTA_CAPACITY_SEPARATION_NOTE = "Quota is separate from live capacity."
# Ordered candidate replacement families when a primary family is absent or
# quota-blocked in a DR region (filtered to families offered in the DR region
# when machine-type listings are available).
DR_MACHINE_FAMILY_ALTERNATIVES = {
    "n1": ("n2", "n4", "e2"),
    "n2": ("n4", "c3", "e2"),
    "n2d": ("n4", "c3d", "n2", "c3"),
    "n4": ("c3", "n2", "c4"),
    "e2": ("n4", "n2"),
    "c2": ("c3", "c4", "n4"),
    "c2d": ("c3d", "c4d", "n4"),
    "c3": ("c4", "n4", "c3d"),
    "c3d": ("c4d", "c3", "n4"),
    "c4": ("c3", "n4"),
    "t2d": ("c3d", "n2d", "n4"),
    "g2": ("a2", "a3"),
    "a2": ("g2", "a3"),
    "a3": ("a2", "g2"),
}
# Implied attached accelerators for fixed-GPU GCE machine families when a node
# pool listing omits `config.accelerators`.
DR_IMPLIED_ACCELERATORS = {
    "g2-standard-4": ("nvidia-l4", 1),
    "g2-standard-8": ("nvidia-l4", 1),
    "g2-standard-12": ("nvidia-l4", 1),
    "g2-standard-16": ("nvidia-l4", 1),
    "g2-standard-24": ("nvidia-l4", 2),
    "g2-standard-32": ("nvidia-l4", 1),
    "g2-standard-48": ("nvidia-l4", 4),
    "g2-standard-96": ("nvidia-l4", 8),
    "a2-highgpu-1g": ("nvidia-tesla-a100", 1),
    "a2-highgpu-2g": ("nvidia-tesla-a100", 2),
    "a2-highgpu-4g": ("nvidia-tesla-a100", 4),
    "a2-highgpu-8g": ("nvidia-tesla-a100", 8),
    "a2-megagpu-16g": ("nvidia-tesla-a100", 16),
    "a2-ultragpu-1g": ("nvidia-a100-80gb", 1),
    "a2-ultragpu-2g": ("nvidia-a100-80gb", 2),
    "a2-ultragpu-4g": ("nvidia-a100-80gb", 4),
    "a2-ultragpu-8g": ("nvidia-a100-80gb", 8),
    "a3-highgpu-1g": ("nvidia-h100-80gb", 1),
    "a3-highgpu-2g": ("nvidia-h100-80gb", 2),
    "a3-highgpu-4g": ("nvidia-h100-80gb", 4),
    "a3-highgpu-8g": ("nvidia-h100-80gb", 8),
    "a3-megagpu-8g": ("nvidia-h100-mega-80gb", 8),
    "a3-ultragpu-8g": ("nvidia-h200-141gb", 8),
}
DR_CUSTOM_TYPE_MARKER = "custom-"
DR_CUSTOM_SUBSTRING_MARKER = "-custom-"
# See `fleet_waste.AUDITABLE_STATUSES` for the reasoning, which applies
# unchanged here: GKE sets `RECONCILING` while work proceeds on a cluster whose
# API server stays up, it is transient and ordinary, and excluding it dropped
# clusters from audits for the duration of any routine config change. The
# enumeration helpers here are near-copies of fleet_waste.py's; the two
# collectors import only the leaf parsers they share, not each other's fleet
# walk, so a change to one stream's enumeration cannot move the other's.
AUDITABLE_STATUSES = frozenset({"RUNNING", "RECONCILING"})
IMPACT = {
    "ccc-missing-fallbacks": "Pinned to a single machine family or narrow configuration: any zonal capacity exhaustion causes scale-up to fail and leaves pods unschedulable.",
    "ccc-no-ondemand-floor": "If Spot VM capacity is preempted or exhausted in the region, the workload has no on-demand floor and remains permanently in Pending state.",
    "ccc-large-vm-scarcity": "Very large VM shapes (>32 cores) draw from thin regional capacity pools and are highly prone to sudden stockouts during scale-up.",
    "ccc-priority-starvation": "Excessive priority rules (>10) exceed the autoscaler solver cache limit, triggering backoff loops that starve lower priorities.",
    "ccc-mixed-disk-generations": "Stateful PV workload mixes Gen 2 and Gen 4 machine families, causing volume attachment failures and deadlocks when scaling across nodes.",
    "ccc-hyperdisk-incompatible": "Autoscaler fallback lands on an older machine family that does not support Hyperdisk, causing node provisioning or pod volume attachment to fail.",
    UNBACKED_MANUAL_FALLBACK: "Automatic node pool creation is off for this class, so GKE uses only the node pools that exist. A machine option with no node pool is one that GKE cannot use, and pods that use this class wait when its node pools cannot take them.",
    GPU_POOL_MISSING_TAINT: "Nothing in this node pool's settings keeps pods that request no GPU off its GPU machines, and the cluster has other node pools for them. Such pods can fill the GPU machines, so GPU capacity is paid for work that does not use it and GPU pods can be left waiting.",
    "quota-exhaustion-risk": f"A regional GCP capacity quota is at {QUOTA_EXHAUSTION_RATIO:.0%} or more of its limit; once it is reached, Cluster Autoscaler cannot provision additional nodes in that region even if physical capacity exists.",
    # Both arms of §3.9 set their own `impact` on the hit -- and a pool
    # matching both gets both sentences -- so this entry is the fallback
    # nothing reaches. It says only what every hit has in common: "cannot
    # scale when it needs to" was the previous wording and is false of a
    # zone-locked pool at 1 of 2 nodes, which scales fine until the zone
    # runs out.
    "single-zone-nodepool": "Node pool's scale-up has a single point of failure: it is locked to one zone, at its own configured ceiling, or both.",
    "reservation-mismatch-risk": "ComputeClass fallback priorities are rendered inert by Automatic reservation affinity, or expensive guaranteed reservation capacity sits idle during stockouts.",
    "dangling-compute-class": "Workload cannot be scheduled due to dangling class references, invalid CRD configuration, or missing node tolerations, causing permanent Pending state.",
    "spot-scarcity-risk": "Spot machine shapes have high historical preemption rates and severe obtainability constraints, putting workload uptime at extreme risk.",
    "autoscaler-out-of-resources": "Autoscaler has actively failed scale-up attempts due to physical cloud stockouts, quota exhaustion, or pod subnet IP exhaustion.",
    CAPACITY_BUFFER_CHECK: CAPACITY_BUFFER_IMPACT,
    NAP_MULTIFAMILY_NODE_AFFINITY: NAP_MULTIFAMILY_IMPACT,
    TPU_NAP_LIMIT_UNSET: TPU_NAP_LIMIT_IMPACT,
}
SEVERITY = {
    "ccc-missing-fallbacks": "critical",
    "ccc-no-ondemand-floor": "major",  # overridden to critical when referenced by an inference workload
    "ccc-large-vm-scarcity": "major",
    "ccc-priority-starvation": "critical",
    "ccc-mixed-disk-generations": "critical",
    "ccc-hyperdisk-incompatible": "critical",
    UNBACKED_MANUAL_FALLBACK: "major",
    GPU_POOL_MISSING_TAINT: "minor",  # overridden to major when pods that request no GPU run on the pool
    "quota-exhaustion-risk": "critical",
    "single-zone-nodepool": "major",
    "reservation-mismatch-risk": "major",  # overridden to critical for a broken/bypassed binding
    "dangling-compute-class": "critical",
    "spot-scarcity-risk": "major",
    "autoscaler-out-of-resources": "critical",
    CAPACITY_BUFFER_CHECK: CAPACITY_BUFFER_SEVERITY_CRITICAL,  # overridden to major for ReadyForProvisioning=False, partial LimitedByQuotas=True, and Provisioning=False
    NAP_MULTIFAMILY_NODE_AFFINITY: NAP_MULTIFAMILY_SEVERITY,
    TPU_NAP_LIMIT_UNSET: TPU_NAP_LIMIT_SEVERITY,
}


def log(msg: str) -> None:
    print(f"[fleet_stockout] {msg}", file=sys.stderr, flush=True)


def target_name(project: str, location: str, name: str) -> str:
    """The qualified cluster target; see `QUALIFIED_TARGET_SEPARATOR`."""
    return QUALIFIED_TARGET_SEPARATOR.join(part for part in (project, location, name) if part)


def _is_system_namespace(ns: str) -> bool:
    return ns in SYSTEM_NAMESPACES or ns.startswith(SYSTEM_NAMESPACE_PREFIXES)


def standard_excluded(obj: dict) -> str | None:
    """Which of §2's S1–S5 excludes `obj`, or None.

    Applied to every workload and ComputeClass before any check reads it, so
    an excluded workload neither fires a check nor makes a ComputeClass count
    as referenced by an inference or stateful workload.
    """
    meta = obj.get("metadata") or {}
    labels = meta.get("labels") or {}
    if _is_system_namespace(meta.get("namespace") or ""):
        return "S1"
    if ADDON_MANAGER_LABEL in labels:
        return "S2"
    if meta.get("ownerReferences"):
        return "S3"
    if labels.get(OPT_OUT_LABEL) == OPT_OUT_VALUE:
        return "S4"
    if (obj.get("spec") or {}).get("replicas") == 0:
        return "S5"
    return None


def _has_non_production_token(name: str) -> bool:
    return any(token in NON_PRODUCTION_TOKENS for token in NAME_TOKEN_RE.split((name or "").lower()))


def is_non_production(name: str, labels: dict | None = None, namespace: str = "") -> bool:
    """§2's "non-production", for the checks that name it (3.2, 3.8, 3.10)."""
    labels = labels or {}
    if labels.get(OPT_OUT_LABEL) == OPT_OUT_VALUE:
        return True
    if _has_non_production_token(name) or _has_non_production_token(namespace):
        return True
    return any(
        str(labels.get(key) or "").lower() in NON_PRODUCTION_TOKENS for key in ENVIRONMENT_LABEL_KEYS
    )


Run = collector_run.Run
listing_fields = collector_run.listing_fields
listed_node_pools = collector_run.listed_node_pools
LISTING_ARGV_KEY = collector_run.LISTING_ARGV_KEY
run_and_gate = collector_run.run_and_gate
region_of = collector_run.region_of
region_quotas_argv = collector_run.region_quotas_argv
fetch_region_quotas = collector_run.fetch_region_quotas
QUOTAS_FIELD = collector_run.REGION_QUOTAS_FIELD
GPU_QUOTA_METRICS = collector_run.GPU_QUOTA_METRICS
index_region_quotas = collector_run.index_region_quotas
machine_type_vcpus = collector_run.machine_type_vcpus
format_quota_number = collector_run._format_quota_number
select_cpu_quota_metric = collector_run._select_cpu_quota_metric
cpu_family_quota_unmeasured = collector_run.cpu_family_quota_unmeasured
select_quota_metric = collector_run._select_quota_metric
LISTED_NODE_POOLS_KEY = collector_run.LISTED_NODE_POOLS_KEY
FAMILY_CPU_QUOTA_SUFFIX = collector_run.FAMILY_CPU_QUOTA_SUFFIX
REGION_QUOTA_METRIC_KEY = collector_run.REGION_QUOTA_METRIC_KEY
# Regional GPU quota metrics reported by `gcloud compute regions describe`
# (extends the shared table in `collector_run.GPU_QUOTA_METRICS`).
DR_ACCELERATOR_QUOTA_METRICS = {
    **GPU_QUOTA_METRICS,
    "nvidia-rtx-pro-6000": "NVIDIA_RTX_PRO_6000_GPUS",
}
TIMEOUT_RC = collector_run.TIMEOUT_RC
paged_dump = collector_run.paged_dump
paged_command_text = collector_run.paged_command_text
CHAIN_SEPARATOR = collector_run.CHAIN_SEPARATOR
default_run = functools.partial(collector_run.default_run, timeout=DEFAULT_TIMEOUT_S)

# The per-cluster reads. ComputeClass is a CRD (`cloud.google.com`) outside the
# collections a paged read may page, and a cluster holds a handful, so it keeps
# its one-shot read; the four built-in kinds are paged, one kind at a time, so a
# cluster of a few hundred nodes no longer meets the credential proxy's output
# cap in one `-A -o json` dump.
COMPUTECLASS_KIND = "computeclasses"
PAGED_DUMP_KINDS = ("deployments", "statefulsets", "storageclasses", "nodes")


RunFn = Callable[..., Run]


def object_list(parsed: object) -> list | None:
    """`parsed` when it is a JSON list of objects, else `None` -- the shape
    `fleet_waste.object_list` requires of a list read, for the same reason:
    any other rc-0 shape iterates to nothing or crashes the first `.get`."""
    if isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed):
        return parsed
    return None


def output_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(argv_str: str, result: Run) -> dict:
    return {
        "command": argv_str,
        "rc": result.rc,
        "duration_s": round(result.duration_s, 2),
        "output_sha256": output_digest(result.stdout),
    }


def with_time_bound(filter_text: str, freshness: timedelta) -> str:
    """filter_text with its own time bound when it holds FILTER_TIME_WORD,
    which takes the read's own bound off; filter_text itself otherwise."""
    if FILTER_TIME_WORD not in filter_text:
        return filter_text
    start = datetime.now(timezone.utc) - freshness
    return FILTER_TIME_BOUND.format(start=start.strftime(FILTER_TIME_FORMAT), filter=filter_text)


def run_logging_read(
    argv: list[str], *, run: RunFn, project: str, filter_text: str, freshness: timedelta, limit: int,
    timeout_s: int = DEFAULT_TIMEOUT_S,
) -> Run:
    """One `gcloud logging read`, served by the broker's Cloud API relay when it can be.

    `argv` is the `gcloud` command and the other arguments say the same read.
    The relay answers without a `gcloud` start in the broker and returns the
    entries `gcloud` prints, as a JSON list, so the `Run` parses the same either
    way; when the relay does not give the whole answer, `argv` runs as before.
    `timeout_s` bounds the read as a whole: a relay read that spends it is the
    timeout `gcloud` would have been, and a `gcloud` run after the relay took
    its time gets what is left.
    """
    started = time.monotonic()
    try:
        stdout = logging_reads.read_json(
            project, logging_reads.freshness_filter(filter_text, freshness), limit, timeout_s=timeout_s
        )
    except logging_reads.ReadTimedOut as timed_out:
        return Run(argv, TIMEOUT_RC, "", str(timed_out), time.monotonic() - started)
    if stdout is not None:
        return Run(argv, 0, stdout, "", time.monotonic() - started)
    spent = int(time.monotonic() - started)
    # A relay that is not there answers at once, and `gcloud` then has the whole cap.
    # `read_json` raises once the cap is spent, so what is left here is above zero.
    return run(argv, timeout=max(timeout_s - spent, 1)) if spent else run(argv)


def kubeconfig_path(project: str, cluster: str, location: str) -> Path:
    return KUBECONFIG_DIR / f"kubeconfig_{project}_{cluster}_{location}.yaml"


def fetch_credentials(project: str, cluster: str, location: str, *, run: RunFn) -> tuple[Path, Run]:
    kc = kubeconfig_path(project, cluster, location)
    from collect import prepare_kubeconfig  # noqa: PLC0415 -- the one rule for the shared directory, in collect.py

    argv = ["gcloud", "container", "clusters", "get-credentials", cluster, "--location", location, "--project", project]
    note = prepare_kubeconfig(kc)
    if note:
        # The directory is not this run's to write through: gcloud is not
        # run through it, and the refusal is the result, as the shared rule's
        # other callers return it.
        log(f"{project}/{location}/{cluster}: {note}")
        return kc, Run(argv, KUBECONFIG_REFUSED_RC, "", note, 0.0)
    return kc, run(argv, env={**os.environ, "KUBECONFIG": str(kc)})


def not_running_entry(c: dict, project: str) -> dict:
    """A manifest target for a cluster whose state rules out auditing it.

    Filtering `clusters list` down to RUNNING is right -- a PROVISIONING
    cluster has no API server to read. Dropping the rest without a trace is
    not: the manifest is the run's only account of the fleet it saw, so a
    cluster absent from it reads exactly like a cluster that does not exist,
    and the document can publish a fleet-wide all-clear over a fleet quietly
    missing it. DEGRADED is the case that makes this bite. Recorded as a
    non-`collected` target, the loss is something the document has to place in
    `scope.skipped` with a reason. `collect.py` carries the same helper.
    """
    location = c.get("location") or c.get("zone") or ""
    return {
        "name": target_name(project, location, c.get("name", "")),
        "project": project,
        "location": location,
        "autopilot": bool((c.get("autopilot") or {}).get("enabled")),
        "has_nap": bool((c.get("autoscaling") or {}).get("enableNodeAutoprovisioning")),
        "outcome": UNREACHABLE_OUTCOME,
        "error": f"cluster status is {c.get('status') or 'unknown'}, which is neither RUNNING nor RECONCILING; no check was evaluated against it",
        # GKE's status, so `finish` does not count this cluster as one that
        # may run Config Connector (`audit_report.kcc_health`).
        kcc_health.CLUSTER_STATUS_FIELD: c.get("status") or "",
    }


def _not_running_with_dr(c: dict, project: str) -> dict:
    """`not_running_entry` carrying raw DR pairing metadata for `collect_fleet` to pop."""
    entry = not_running_entry(c, project)
    entry[DR_NOT_RUNNING_CLUSTER_KEY] = {
        "name": str(c.get("name") or ""),
        "project": project,
        "location": entry["location"],
        "autopilot": entry["autopilot"],
        "resource_labels": c.get("resourceLabels") or {},
        "node_pools": [],
        "live_node_counts": None,
        "pools_readable": False,
        "outcome": entry["outcome"],
        "error": entry["error"],
    }
    return entry


class NoProjectInScope(Exception):
    """The run has no project to read, which is not a fleet of empty projects:
    discovery named none, or, under a declared scope, the holder refused the
    run (nothing readable, the flags missing on a scoped sandbox, or a
    `--project` the scope does not list) and the message says which."""


def get_target_projects(cli_project: str | None, *, run: RunFn) -> tuple[list[str], str | None]:
    """The one `--project` names, else the declared scope the SOP passed from
    the fleet_scope tool (`--scope-projects`), else the active project plus
    every other listed project; a copy of `fleet_waste.get_target_projects`, which
    carries the reasoning. The second value is set when the scope is provably
    short of the fleet and becomes an `UNENUMERATED_PROJECTS_TARGET` entry.
    Raises `NoProjectInScope` when the credential sees no project."""
    if cli_project:
        override_error = declared_scope.override_error(cli_project)
        if override_error:
            raise NoProjectInScope(override_error)
        return [cli_project], SCOPED_RUN_NOTE.format(project=cli_project)

    if declared_scope.declared:
        # The declared scope the agent carried from the fleet_scope tool: the
        # sweep as given, nothing listed, the unread rows as the one note. A
        # declared scope with nothing readable is no fleet, reported as such
        # rather than widened to the listing.
        if not declared_scope.projects:
            raise NoProjectInScope(declared_scope.empty_error())
        log(f"scope: the install's declared scope, {len(declared_scope.projects)} project(s) from the fleet_scope tool")
        return list(declared_scope.projects), declared_scope.note()

    result = run(["gcloud", "config", "get-value", "project"])
    base = result.stdout.strip() if result.rc == 0 else ""
    projects = [base] if base else []

    list_result = run(["gcloud", "projects", "list", "--format", "value(projectId)"], timeout=PROJECTS_LIST_TIMEOUT_S)
    if list_result.rc != 0:
        stderr = list_result.stderr.strip()[:ERROR_EXCERPT_CHARS] or "no stderr"
        if not base:
            raise NoProjectInScope(
                f"project discovery failed: `gcloud config get-value project` rc={result.rc} "
                f"named no project and `gcloud projects list` rc={list_result.rc}: {stderr}"
            )
        partial = (
            f"`gcloud projects list` rc={list_result.rc}: {stderr}. The scope fell back to "
            f"the active project {base!r}; how many other projects the fleet holds is unknown."
        )
        log(f"WARNING: {partial}")
        return projects, partial

    listed = [p.strip() for p in (list_result.stdout or "").splitlines() if p.strip()]
    candidates = [p for p in listed if p != base]
    if not base and not candidates:
        raise NoProjectInScope(NO_PROJECT_IN_SCOPE_ERROR)
    projects.extend(candidates)
    if base and base not in listed:
        partial = (
            f"{FILTERED_LISTING_NOTE} {base!r}, "
            f"so it is filtered rather than complete: it returned {len(listed)} "
            "project(s) and this run reads clusters in one it did not return. How "
            "many other projects the fleet holds is unknown."
        )
        log(f"WARNING: {partial}")
        return projects, partial
    return projects, None


def _api_disabled(result: Run) -> bool:
    return result.rc != 0 and any(marker in result.stderr for marker in API_DISABLED_MARKERS)


class IncompleteEnumeration(RuntimeError):
    """`clusters list` answered, but a zone did not respond.

    Carries the clusters that did arrive, so they are still audited, while
    the project's own target reports the enumeration as incomplete: its
    checks compare against the project's whole cluster list, and a silent
    zone's clusters are missing from it. A caller that catches only
    `RuntimeError` still gets the conservative answer, the project unread."""

    def __init__(self, message: str, running: list[dict], not_running: list[dict]):
        super().__init__(message)
        self.running = running
        self.not_running = not_running


def refusal_names_project(project: str, stderr: str, *, run: RunFn) -> bool:
    """Whether an API-disabled refusal is `project`'s own; the one rule is
    `collect.refusal_names_project`, which carries the reasoning."""
    from collect import refusal_names_project as shared  # noqa: PLC0415 -- the one rule for an API refusal's owner, in collect.py

    return shared(project, stderr, run=run)


def refusal_owner(project: str, stderr: str, *, run: RunFn) -> tuple[bool, str]:
    """`refusal_names_project`'s answer with why when it is no; the one rule
    is `collect.refusal_owner`."""
    from collect import refusal_owner as shared  # noqa: PLC0415 -- the one rule for an API refusal's owner, in collect.py

    return shared(project, stderr, run=run)


def _describing_once(run: RunFn) -> RunFn:
    """`run`, answering a repeated `gcloud projects describe` from its first
    answer; a copy of `fleet_waste._describing_once`, which carries the
    reasoning. Here a project with both Kubernetes Engine and Compute Engine
    off is asked twice, once per refusal."""
    answers: dict[tuple[str, ...], Run] = {}

    def wrapped(argv: list[str], **kwargs) -> Run:
        if argv[: len(PROJECT_DESCRIBE_ARGV)] != PROJECT_DESCRIBE_ARGV:
            return run(argv, **kwargs)
        key = tuple(argv)
        if key not in answers:
            answers[key] = run(argv, **kwargs)
        return answers[key]

    return wrapped


def _is_readable_answer(result: Run) -> bool:
    """Whether `collect_cluster` takes `result` as a successful read: exit 0
    with no output or output that parses as JSON. An empty answer measured
    nothing, but it is an answer; only unparseable output is a failed read."""
    if result.rc != 0:
        return False
    if not result.stdout.strip():
        return True
    try:
        json.loads(result.stdout)
    except json.JSONDecodeError:
        return False
    return True


def _caching_once(run: RunFn, prefix: Sequence[str]) -> RunFn:
    """`run`, answering repeated read-only calls matching `prefix` from their
    first successful answer, serialized per argv across worker threads."""
    answers: dict[tuple[str, ...], Run] = {}
    locks: dict[tuple[str, ...], threading.Lock] = {}
    guard = threading.Lock()
    prefix_list = list(prefix)

    def wrapped(argv: list[str], **kwargs) -> Run:
        if argv[: len(prefix_list)] != prefix_list:
            return run(argv, **kwargs)
        key = tuple(argv)
        with guard:
            lock = locks.setdefault(key, threading.Lock())
        with lock:
            if key in answers:
                return answers[key]
            result = run(argv, **kwargs)
            if _is_readable_answer(result):
                answers[key] = result
            return result

    return wrapped


def _region_describing_once(run: RunFn) -> RunFn:
    """`run`, answering a repeated `gcloud compute regions describe` read from
    its first successful answer so `collect_project` and DR parity checks share
    regional quota lookups within one `collect_fleet` sweep."""
    return _caching_once(run, DR_REGIONS_DESCRIBE_ARGV)


def _advising_once(run: RunFn) -> RunFn:
    """`run`, answering a repeated `capacity-history` read from its first
    successful answer.

    The advice is keyed on project, region and machine type, none of them
    per-cluster, but the read is issued per cluster: a fleet of N clusters in
    one region asking about one Spot shape paid N identical calls. Clusters
    are read in parallel, so unlike `_describing_once` a lock per argv makes
    the racers wait for the first answer instead of each asking. Only an
    answer the caller reads as successful is kept: exit 0 with output that
    is empty or parses as JSON, so an empty history is asked once. A failed
    exit or garbled output is not kept, so a transient fault on one
    cluster's read leaves the next cluster free to ask again; the cache
    lives only as long as the `collect_fleet` call that made it.
    """
    return _caching_once(run, CAPACITY_HISTORY_ARGV)


def enumerate_clusters(project: str, *, run: RunFn) -> tuple[list[dict], list[dict]]:
    # `nodePools` so the Standard clusters' single-zone-nodepool read can take
    # them from here (`collector_run.listed_node_pools`), and `resourceLabels`
    # so explicit primary/DR cluster pairings are resolved with no second read.
    listing_argv = [
        "gcloud", "container", "clusters", "list", "--project", project,
        "--format", CLUSTER_LIST_FORMAT,
    ]
    result = run(listing_argv)
    if result.rc != 0:
        if _api_disabled(result):
            ours, why_not = refusal_owner(project, result.stderr, run=run)
            if ours:
                log(f"{project}: Kubernetes Engine API is not enabled; no cluster can exist here")
                return [], []
            raise RuntimeError(
                f"cluster enumeration refused (rc={result.rc}) and {why_not}, so this project's clusters are "
                f"unknown: {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}"
            )
        raise RuntimeError(f"cluster enumeration failed (rc={result.rc}): {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}")
    try:
        clusters = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"cluster enumeration returned no parseable JSON: {exc}") from exc
    # Not only a crash guard: an rc-0 `{}` iterates nothing and would record
    # the project as holding no cluster.
    if not isinstance(clusters, list) or not all(isinstance(c, dict) for c in clusters):
        raise RuntimeError("cluster enumeration returned JSON that is not a list of clusters")
    clusters = declared_scope.drop_excluded(project, clusters)
    running = [
        {
            "name": c["name"],
            "location": c.get("location"),
            "project": project,
            "autopilot": bool((c.get("autopilot") or {}).get("enabled")),
            # A cluster-level setting, not derivable from any one node
            # pool's own autoscaling config -- see `check_single_zone_nodepool`.
            "has_nap": bool((c.get("autoscaling") or {}).get("enableNodeAutoprovisioning")),
            "version": c.get("currentMasterVersion") or "",
            # The zones auto-created node pools land in -- see `cluster_zone_span`.
            "locations": c.get("locations") or [],
            "autoprovisioning_locations": (c.get("autoscaling") or {}).get("autoprovisioningLocations") or [],
            "nap_resource_limits": (c.get("autoscaling") or {}).get("resourceLimits") or [],
            "resource_labels": c.get("resourceLabels") or {},
            # Read first by the Config Connector read after the sweep.
            kcc_health.ADDON_FIELD: kcc_health.addon_enabled(c),
            **listing_fields(c, listing_argv),
        }
        for c in clusters
        if c.get("status") in AUDITABLE_STATUSES
    ]
    not_running = [_not_running_with_dr(c, project) for c in clusters if c.get("status") not in AUDITABLE_STATUSES]
    incomplete = [line.strip() for line in result.stderr.splitlines() if ZONE_TIMEOUT_MARKER in line]
    if incomplete:
        detail = " ".join(incomplete)[:ERROR_EXCERPT_CHARS]
        log(f"{project}: clusters list returned {len(clusters)} cluster(s) but is incomplete: {detail}")
        raise IncompleteEnumeration(f"clusters list rc=0 but incomplete: {detail}", running, not_running)
    return running, not_running


# --------------------------------------------------------------------------- #
# ComputeClass structural analysis (3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.12)
# --------------------------------------------------------------------------- #


def _gce_int(value: object, default: int | None = None) -> int | None:
    """An int64 out of a GCE JSON response, which serialises them as strings.

    `{"count": "100", "inUseCount": "3"}` is what `gcloud compute reservations
    list --format json` returns -- the Google API int64-to-string convention,
    reproduced verbatim by gcloud's `resource_projector`. Dividing two of them
    raises `TypeError`, and `collect_fleet`'s per-target guard turns that into
    a `gate-failed` entry, so one string-typed reservation would cost its whole
    project every check rather than one finding.

    `default` is for a field the API omits when it is zero -- proto3 JSON drops
    default values, so an unused reservation carries no `inUseCount` at all,
    and reading that absence as "unknown, skip" hides the maximum-waste case
    the check exists to find.
    """
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _priority_is_spot(p: dict) -> bool:
    return bool(p.get("spot")) or p.get("provisioningModel") == "SPOT"


def _priority_family(p: dict) -> str:
    if p.get("machineFamily"):
        return p["machineFamily"]
    mt = p.get("machineType") or ""
    return mt.split("-", 1)[0] if mt else ""


def _priority_size_class(p: dict) -> str:
    """A coarse vCPU-count bucket, used only to detect that priorities vary
    *some* size dimension -- not the precise count §3.3 reasons about.

    The vCPU count comes from the cost collector's parser. A trailing-number
    read took `n2-custom-4-8192`'s memory in MB for its size, so two custom
    shapes differing only in memory varied size and two differing in vCPUs
    did not. "" for a priority naming no `machineType`, and for one whose
    count the parser does not know (`_priority_size_unknown`)."""
    from fleet_waste import _machine_type_vcpus  # shared with fleet-wide-cost-analysis's own vCPU parser

    vcpus = _machine_type_vcpus(p.get("machineType") or "")
    return str(vcpus) if vcpus else ""


def _priority_size_unknown(p: dict) -> bool:
    """A `machineType` whose vCPU count is not parsed: an accelerator or
    shared-core shape. Its size is unknown, not absent."""
    return bool(p.get("machineType")) and not _priority_size_class(p)


def _priority_zones(p: dict, default_zones: list | tuple = ()) -> tuple[str, ...]:
    """The zones a priority will attempt, from either of the CRD's two homes
    or the class-level default.

    `location.zones` is the field, per
    `skills/gke-compute-classes/references/compute-class-crd-fields.md`. There
    is no top-level `priorities[].zones`, so reading one scored the Zone
    dimension 0 on every ComputeClass in the fleet and left §3.1 counting three
    dimensions while calling it four -- a chain whose priorities differ only in
    zone and one other dimension scored 1/4 and published `critical`.

    `reservations.specific[].zones` is the second home: the same reference notes
    that `location.zones` cannot be combined with `affinity: Specific`, so a
    chain using specific reservations expresses its zone spread there instead.

    `default_zones` is `spec.priorityDefaults.location.zones`, which the same
    reference says applies to every priority: the repository's own templates
    spell their zone spread there and on no priority. It fills a priority that
    names no zones of its own, and never one with `affinity: Specific`.
    """
    location_zones = (p.get("location") or {}).get("zones") or []
    specific = (p.get("reservations") or {}).get("affinity") == SPECIFIC_RESERVATION_AFFINITY
    if not location_zones and not specific:
        location_zones = default_zones
    reserved_zones = [
        zone
        for entry in ((p.get("reservations") or {}).get("specific") or [])
        for zone in (entry.get("zones") or [])
    ]
    return tuple(sorted(set(location_zones) | set(reserved_zones)))


def _priority_is_pod_family(p: dict) -> bool:
    """Does this priority delegate the machine shape to GKE rather than name one?

    An Autopilot-mode ComputeClass (`spec.autopilot.enabled`) writes its chain as
    `podFamily: general-purpose` instead of a `machineFamily`/`machineType`. GKE's
    own capacity broker then chooses the shape at scale-up time, across families
    and zones.
    """
    return bool(p.get("podFamily")) and not p.get("machineFamily") and not p.get("machineType")


def _priority_names_no_machine(p: dict) -> bool:
    """Does this priority leave its machine to something the collector does not read?

    The CRD lets a priority name neither `machineFamily` nor `machineType`: a
    `nodepools` rule targets manual pools whose machines live on the pools, a
    `gpu`/`tpu` rule can leave the VM to GKE, and a `podFamily` rule hands GKE
    the family outright. Its family and size are unknown, not absent. So is
    one naming only `spot` or a location, which leaves the shape to GKE.
    """
    return not (p.get("machineFamily") or p.get("machineType"))


def cluster_zone_span(cluster: dict, node_pools: list[dict], pools_readable: bool) -> int | None:
    """How many zones this cluster's nodes can land in, or None when unknown.

    The largest of three counts: the cluster's node `locations`, which a
    ComputeClass's auto-created pools span on a regional cluster; the node
    auto-provisioning locations when set; and the union of the existing
    pools' `locations`. The cluster's `location` is a region name and settles
    nothing. Taking the widest errs toward not filing a `critical` on a class
    GKE can place in more zones than the existing pools happen to cover. An
    Autopilot cluster with none of these read is regional across the region's
    zones by construction. Anything else is unknown, and §3.1 then scores no
    zone spread it cannot see.
    """
    pool_zones = {zone for pool in node_pools for zone in (pool.get("locations") or [])} if pools_readable else set()
    span = max(len(cluster.get("locations") or []), len(cluster.get("autoprovisioning_locations") or []), len(pool_zones))
    if span:
        return span
    if cluster.get("autopilot"):
        return AUTOPILOT_ZONE_SPAN
    return None


def check_ccc_missing_fallbacks(cc: dict, cluster_zones: int | None = None) -> dict | None:
    """§3.1: fewer than two obtainability dimensions varied across the chain.

    Zone counts as varied when the chain can place in more than one zone,
    not only when priorities differ in zone: §3.1's own Do-NOT-flag example,
    a multi-zone `c3` falling back to `n4` and `n2`, varies family and zone
    with every priority on the same zones. A priority reaches more than one
    zone if it lists two or more, or lists none on a cluster whose nodes span
    more than one (`cluster_zones`, from `cluster_zone_span`).

    With the span unknown, a chain varying exactly one other dimension has a
    verdict that turns on the span: the hit comes back with `unevaluated` set,
    and the caller files the check unevaluated for the cluster rather than a
    `critical` nobody established. A chain the span cannot rescue -- nothing
    else varied, or every priority zoned -- is judged as usual.

    A chain that fails with a priority naming no machine
    (`_priority_names_no_machine`) is unevaluated the same way: that
    priority's family and size could supply the dimensions the chain lacks,
    and scoring it as an empty family filed a `critical` reading
    `families=[] sizes=[]` against a class that pins none. A chain whose named
    priorities already vary two dimensions passes regardless.

    So every dimension is varied, not varied or unknown, and the chain files
    only when the varied ones are short of two and the unknown ones could not
    make up the difference. Otherwise the hit's `unevaluated` lists the
    reason for each unknown dimension, in `CCC_UNKNOWN_ORDER`.
    """
    priorities = (cc.get("spec") or {}).get("priorities") or []
    if not priorities:
        return None
    # §3.1 flags a chain "pinned to a single machine family". A pod-family
    # priority is pinned to no machine family at all -- it hands the choice to
    # GKE, which is the broadest fallback the API can express, so there is
    # nothing here to flag.
    #
    # Scoring the dimensions anyway is what made this the fleet's loudest false
    # positive. `_priority_family` reads only `machineFamily`/`machineType`, so
    # every pod-family entry returned "", `families` came back *empty*, and an
    # unreadable chain scored the same 0/4 as a genuinely pinned one. That fired
    # `critical` against `autopilot`, `autopilot-arm` and `autopilot-spot` -- the
    # classes GKE pre-installs and reconciles on every Autopilot cluster -- so
    # each cluster contributed three findings whose own remediation had to
    # conclude `kind: manual`, because a GKE-managed object has no manifest in
    # the GitOps clone to write to. 49 of one run's 67 findings were this.
    #
    # `all()`, not `any()`: a chain mixing pod-family and machine-typed entries
    # was hand-authored and its machine-typed entries are real pins, so it is
    # not exempt. It is never filed either: its pod-family entries leave family
    # and size unknown, and with those two open it either varies enough or
    # comes back `unevaluated` with `CCC_MACHINE_UNNAMED` -- a gap the manifest
    # names rather than a silence.
    if all(_priority_is_pod_family(p) for p in priorities):
        return None
    default_zones = (((cc.get("spec") or {}).get("priorityDefaults") or {}).get("location") or {}).get("zones") or []
    zones_of = [_priority_zones(p, default_zones) for p in priorities]
    families = {_priority_family(p) for p in priorities if _priority_family(p)}
    spots = {_priority_is_spot(p) for p in priorities}
    sizes = {_priority_size_class(p) for p in priorities if _priority_size_class(p)}
    zones = {z for z in zones_of if z}
    unzoned = any(not z for z in zones_of)
    multi_zone = (
        len(zones) > 1
        or any(len(z) > 1 for z in zones)
        or (unzoned and cluster_zones is not None and cluster_zones > 1)
    )
    # Each dimension is varied, not varied, or unknown. Unknown ones map to
    # the reason the collector could not read them: a priority that leaves
    # its machine to pools or GKE hides its family and size; an unparsed
    # machine type hides its size where two priorities could differ in it;
    # an unread span hides whether an unzoned priority reaches two zones.
    no_machine = any(_priority_names_no_machine(p) for p in priorities)
    size_unparsed = len(priorities) > 1 and any(_priority_size_unknown(p) for p in priorities)
    varied = {"family": len(families) > 1, "spot": len(spots) > 1, "size": len(sizes) > 1, "zone": multi_zone}
    unknown = {
        "family": {CCC_MACHINE_UNNAMED} if no_machine else set(),
        "size": ({CCC_MACHINE_UNNAMED} if no_machine else set()) | ({CCC_SIZE_UNKNOWN} if size_unparsed else set()),
        "zone": {CCC_SPAN_UNREAD} if unzoned and cluster_zones is None else set(),
    }
    dimensions_varied = sum(varied.values())
    if dimensions_varied >= CCC_DIMENSIONS_NEEDED:
        return None
    hit = {
        "object": f"ComputeClass/{cc['metadata']['name']}",
        "excerpt": f"priorities vary {dimensions_varied}/4 obtainability dimensions (families={sorted(families)}, spot-mix={sorted(spots)}, sizes={sorted(sizes)}, zones={sorted(zones)})",
    }
    open_dimensions = [d for d, reasons in unknown.items() if reasons and not varied[d]]
    if dimensions_varied + len(open_dimensions) >= CCC_DIMENSIONS_NEEDED:
        reasons = set().union(*(unknown[d] for d in open_dimensions))
        hit["unevaluated"] = tuple(r for r in CCC_UNKNOWN_ORDER if r in reasons)
    return hit


def check_ccc_no_ondemand_floor(cc: dict, referenced_by_inference: bool) -> dict | None:
    priorities = (cc.get("spec") or {}).get("priorities") or []
    if not priorities:
        return None
    if not all(_priority_is_spot(p) for p in priorities):
        # §3.2's second arm. An On-Demand floor exists, but an inference
        # workload tries Spot first, so a preemption still evicts a serving pod
        # mid-request before the floor is reached. The default `major` rather
        # than the all-Spot escalation's `critical`: the pod does come back.
        if referenced_by_inference and _priority_is_spot(priorities[0]):
            return {
                "object": f"ComputeClass/{cc['metadata']['name']}",
                "excerpt": f"{len(priorities)} priorities, Spot first with an On-Demand fallback after it; referenced by an inference workload",
            }
        return None
    # The guard `check_ccc_missing_fallbacks` carries, for the reason §3.1
    # already gives and §3.2 omits: `autopilot-spot` is one of the three classes
    # GKE pre-installs and reconciles on every Autopilot cluster, its whole
    # chain is the single priority `{podFamily: general-purpose, spot: true}`,
    # and it is GKE-managed, so there is no manifest in the GitOps clone to
    # append an On-Demand rule to. §3.2's remediation is `kind: manifest`; on
    # this object it cannot be written, which is precisely why §3.1 excludes the
    # same three. Being all-Spot is what that class *is*, not a way someone
    # misconfigured it, and the finding's own recommendation conceded as much by
    # telling the reader to go and declare a different class instead. It fired
    # once per Autopilot cluster on every run -- 17 of one run's 18 findings.
    #
    # Not suppressed when an inference workload actually selects it. There the
    # risk is real and immediate in a way the §3.2 escalation already grades
    # `critical`, and a manual finding beats silence even though the object
    # still has no manifest. Nothing on this fleet selects any ComputeClass at
    # all, so today this branch costs the ledger nothing and saves it 17.
    if all(_priority_is_pod_family(p) for p in priorities) and not referenced_by_inference:
        return None
    hit = {"object": f"ComputeClass/{cc['metadata']['name']}", "excerpt": f"{len(priorities)} priorities, all Spot, no On-Demand floor"}
    if referenced_by_inference:
        # §3.2's escalation, reusing ai-security-audit's own discriminators
        # (`collect.py`'s image and accelerator patterns) rather than a second "which
        # workloads count as inference" rule the two SOPs could drift apart
        # on.
        hit["severity"] = "critical"
        hit["excerpt"] += "; referenced by an inference workload"
    return hit


def check_ccc_large_vm_scarcity(cc: dict) -> list[dict]:
    from fleet_waste import _machine_type_vcpus  # shared with fleet-wide-cost-analysis's own vCPU parser

    priorities = (cc.get("spec") or {}).get("priorities") or []
    families = {_priority_family(p) for p in priorities if _priority_family(p)}
    if len(families) >= MIN_FALLBACK_FAMILIES:
        return []
    # One candidate per ComputeClass, naming every large shape: the finding
    # identity is (check, cluster, namespace, object), so one candidate per
    # priority gave two findings the same id, which `finish` refuses.
    large = []
    for p in priorities:
        mt = p.get("machineType") or ""
        vcpus = _machine_type_vcpus(mt)
        if vcpus and vcpus > LARGE_VM_VCPUS and f"{mt} ({vcpus} vCPU)" not in large:
            large.append(f"{mt} ({vcpus} vCPU)")
    if not large:
        return []
    return [{"object": f"ComputeClass/{cc['metadata']['name']}", "excerpt": f"priorities request {', '.join(large)} with only {len(families)} machine famil{'y' if len(families) == 1 else 'ies'} in the chain"}]


def check_ccc_priority_starvation(cc: dict) -> dict | None:
    priorities = (cc.get("spec") or {}).get("priorities") or []
    if len(priorities) > MAX_PRIORITY_RULES:
        return {"object": f"ComputeClass/{cc['metadata']['name']}", "excerpt": f"{len(priorities)} priority rules (> {MAX_PRIORITY_RULES})"}
    return None


def check_ccc_mixed_disk_generations(cc: dict, stateful_referencing: bool) -> dict | None:
    if not stateful_referencing:
        return None
    priorities = (cc.get("spec") or {}).get("priorities") or []
    families = {_priority_family(p) for p in priorities if _priority_family(p)}
    has_gen2 = bool(families & GEN2_FAMILIES)
    has_gen4 = bool(families & GEN4_HYPERDISK_FAMILIES)
    if has_gen2 and has_gen4:
        return {"object": f"ComputeClass/{cc['metadata']['name']}", "excerpt": f"priorities mix Gen 2 ({sorted(families & GEN2_FAMILIES)}) and Gen 4/Hyperdisk ({sorted(families & GEN4_HYPERDISK_FAMILIES)}) families on a stateful, PV-backed workload"}
    return None


def check_ccc_hyperdisk_incompatible(cc: dict, uses_hyperdisk: bool) -> dict | None:
    if not uses_hyperdisk:
        return None
    priorities = (cc.get("spec") or {}).get("priorities") or []
    families = {_priority_family(p) for p in priorities if _priority_family(p)}
    incompatible = families & HYPERDISK_INCOMPATIBLE_FAMILIES
    if incompatible:
        return {"object": f"ComputeClass/{cc['metadata']['name']}", "excerpt": f"fallback includes Hyperdisk-incompatible families {sorted(incompatible)}"}
    return None


def _manual_fallback_class(cc: dict) -> bool:
    """§3.13's scope: node pool auto-creation is not on and the class lists a
    rule to fall back to.

    `is not True`, as `check_dangling_compute_class` reads the field: the CRD
    defaults it to off. A class in Autopilot mode (`spec.autopilot.enabled`)
    is out of scope: GKE creates its nodes, so it has no manual pool to lack.
    """
    spec = cc.get("spec") or {}
    if (spec.get("nodePoolAutoCreation") or {}).get("enabled") is True or (spec.get("autopilot") or {}).get("enabled") is True:
        return False
    return len(spec.get("priorities") or []) >= MIN_RULES_WITH_A_FALLBACK


def _class_pools(class_name: str, node_pools: list[dict]) -> list[dict]:
    """The node pools that carry the class label."""
    return [pool for pool in node_pools if ((pool.get("config") or {}).get("labels") or {}).get(COMPUTE_CLASS_LABEL) == class_name]


def _cluster_default_class(cc: dict) -> bool:
    """The class §3.13 leaves to the SOP's by-hand list. Where a cluster's
    default-class setting is on, node pools serve the class named `default`
    without the class label, and this collector does not read that setting."""
    return (cc.get("metadata") or {}).get("name") == CLUSTER_DEFAULT_CLASS


def _pool_family(machine_type: str) -> str:
    """A pool's machine family. Compute Engine names an N1 custom type with no
    family prefix (`custom-4-8192`) and the N1 shared-core types `f1-micro`
    and `g1-small`; every other family leads its types (`n2-custom-4-8192`)."""
    family = _priority_family({"machineType": machine_type})
    return N1_FAMILY if family in N1_TYPE_PREFIXES else family


def _rule_pools(rule: dict, class_name: str, node_pools: list[dict]) -> list[str] | None:
    """The names of the node pools that back one priority rule, or None when
    the rule names neither pools nor a machine, so the pool list cannot answer.

    A `nodepools` rule is backed by a pool it names; one existing name is
    enough. A `machineType` or `machineFamily` rule is backed by a pool that
    carries the class label and has that type or family; a pool without the
    label is not the class's.
    """
    named = rule.get("nodepools") or []
    if named:
        existing = {pool.get("name") for pool in node_pools}
        return [pool_name for pool_name in named if pool_name in existing]
    if _priority_names_no_machine(rule):
        return None
    own = [(pool.get("name") or "", (pool.get("config") or {}).get("machineType") or "") for pool in _class_pools(class_name, node_pools)]
    if rule.get("machineType"):
        return [pool_name for pool_name, machine_type in own if machine_type == rule["machineType"]]
    return [pool_name for pool_name, machine_type in own if _pool_family(machine_type) == rule["machineFamily"]]


def _and_list(parts: list[str]) -> str:
    """`a`, `a and b`, `a, b and c`."""
    if len(parts) <= 1:
        return "".join(parts)
    return f"{OPTION_LIST_SEPARATOR.join(parts[:-1])}{OPTION_LIST_LAST}{parts[-1]}"


def _option_what(rule: dict) -> str:
    """What one option asks for, as the finding names it: its node pools, its
    machine type or its machine family; empty for a rule that names none."""
    for field in RULE_LABEL_FIELDS:
        if rule.get(field):
            value = rule[field]
            return OPTION_LIST_SEPARATOR.join(value) if isinstance(value, list) else str(value)
    return ""


def _options(positions: list[int], priorities: list[dict], pools_of: list[list[str] | None] | None = None) -> str:
    """`option 1 (default-pool)`, `options 2 (n4) and 3 (c3)`: the options at
    these 1-based places, each with what it asks for when it names something.
    With `pools_of`, an option that names node pools shows the ones that
    exist, not the names it lists."""
    named = []
    for position in positions:
        rule = priorities[position - 1]
        what = OPTION_LIST_SEPARATOR.join(pools_of[position - 1] or []) if pools_of and rule.get("nodepools") else _option_what(rule)
        named.append(f"{position} ({what})" if what else str(position))
    return f"{OPTION_NOUN[len(positions) > 1]} {_and_list(named)}"


def _sentence_start(text: str) -> str:
    """The text with its first letter in upper case and the rest as it is."""
    return text[:1].upper() + text[1:]


def check_ccc_unbacked_manual_fallback(cc: dict, node_pools: list[dict]) -> dict | None:
    """§3.13: a class in `_manual_fallback_class`'s scope with a priority rule
    no node pool backs. GKE creates no pool for that rule, so the fallback the
    class lists does not exist.

    A rule `_rule_pools` cannot judge is neither counted as backed nor
    flagged; the excerpt names it. The cluster default class is not judged
    here (`_cluster_default_class`).

    The excerpt is the finding's detail on the ledger, written for a reader
    who does not know ComputeClasses: a priority rule is an "option".
    """
    if not _manual_fallback_class(cc) or _cluster_default_class(cc):
        return None
    name = cc["metadata"]["name"]
    priorities = cc["spec"]["priorities"]
    pools_of = [_rule_pools(rule, name, node_pools) for rule in priorities]
    unbacked = [position for position, pools in enumerate(pools_of, 1) if pools == []]
    backed = [position for position, pools in enumerate(pools_of, 1) if pools]
    unjudged = [position for position, pools in enumerate(pools_of, 1) if pools is None]
    if not unbacked:
        return None
    # An option that names node pools is not one GKE would create a pool for,
    # so a missing named pool gets its own sentence.
    named_missing = [position for position in unbacked if priorities[position - 1].get("nodepools")]
    no_pool = [position for position in unbacked if position not in named_missing]
    many = len(no_pool) > 1
    all_checked = not unjudged
    backing = list(dict.fromkeys(pool_name for position in backed for pool_name in pools_of[position - 1]))
    # A node pool with the class's label that is behind no option. Pods may
    # still run on it, so with one the detail says only what GKE does not do.
    spare = [
        (pool.get("name") or "", (pool.get("config") or {}).get("machineType") or "")
        for pool in _class_pools(name, node_pools)
        if pool.get("name") not in backing
    ]
    sentences = [OPTIONS_LISTED.format(count=len(priorities))]
    if backed:
        # "Only" speaks for every option, so it needs every option checked.
        options_backed = _options(backed, priorities, pools_of)
        template = ONLY_OPTIONS_BACKED if all_checked else OPTIONS_BACKED
        sentences.append(template.format(options=options_backed if all_checked else _sentence_start(options_backed), have=HAVE[len(backed) > 1]))
        if no_pool:
            sentences.append(OPTIONS_UNBACKED.format(options=_sentence_start(_options(no_pool, priorities)), have=HAVE[many], them=THEM[many]))
    elif no_pool:
        sentences.append(NO_OPTION_BACKED.format(options=_sentence_start(_options(no_pool, priorities)), have=HAVE[many], them=THEM[many]))
    if named_missing:
        sentences.append(NAMED_POOLS_MISSING[len(named_missing) > 1].format(options=_sentence_start(_options(named_missing, priorities))))
    if unjudged:
        several = len(unjudged) > 1
        sentences.append(OPTIONS_UNCHECKED.format(options=_sentence_start(_options(unjudged, priorities)), names=IT_NAMES[several]))
    if spare:
        pools = _and_list([f"{pool_name} ({machine_type})" if machine_type else pool_name for pool_name, machine_type in spare])
        sentences.append(SPARE_POOLS[len(spare) > 1].format(pools=pools, options=NO_OPTION if all_checked else NO_CHECKED_OPTION))
        sentences.append(NO_NODE_ADDED.format(options=_options(unbacked, priorities)))
    elif all_checked:
        # What follows for pods is said only where every option was checked:
        # an option the pool list cannot answer may still place them.
        sentences.append(POOLS_CANNOT_GROW.format(pools=_and_list(backing)) if backed else PODS_WAIT)
    return {"object": f"ComputeClass/{name}", "excerpt": SENTENCE_SEPARATOR.join(sentences), "needs_triage": MANUAL_POOL_TRIAGE}


def _reads_pool_labels(workload: dict, compute_classes_by_name: dict[str, dict]) -> bool:
    """Whether `check_dangling_compute_class`'s nodePoolAutoCreation arm
    applies to `workload`: it selects an existing ComputeClass whose
    auto-creation is not on, so only the node pool labels can clear it."""
    spec = workload.get("spec") or {}
    template_spec = ((spec.get("template") or {}).get("spec")) or spec
    selector = (template_spec.get("nodeSelector") or {}).get(COMPUTE_CLASS_LABEL)
    cc = compute_classes_by_name.get(selector) if selector else None
    return cc is not None and ((cc.get("spec") or {}).get("nodePoolAutoCreation") or {}).get("enabled") is not True


def _reported_class_conditions(cc: dict) -> list[tuple[str, str, str]]:
    """`(type, reason, excerpt)` of each status condition in which GKE reports
    the class: a `...Misconfigured` condition as `True`, or `Health` as `False`."""
    reported = []
    for condition in (cc.get("status") or {}).get("conditions") or []:
        if not isinstance(condition, dict):
            continue
        kind, state = condition.get("type"), condition.get("status")
        misconfigured = str(kind or "").endswith(CCC_MISCONFIGURED_SUFFIX) and state == CONDITION_TRUE
        if misconfigured or (kind == CCC_HEALTH_CONDITION and state == CONDITION_FALSE):
            reason = condition.get("reason") or ""
            message = " ".join(str(condition.get("message") or "").split())[:CCC_CONDITION_MESSAGE_CHARS]
            reported.append((kind, reason, CCC_CONDITION_EXCERPT.format(type=kind, state=state, reason=reason, message=message)))
    return reported


def _names_missing_reservation(kind: str, reason: str) -> bool:
    return kind != CCC_HEALTH_CONDITION and reason == CCC_RESERVATION_NOT_FOUND_REASON


def check_class_reservation_status(cc: dict) -> dict | None:
    """SOP 3.10(b), from GKE's own verdict on the class: one hit when a
    `...Misconfigured` condition is `True` with the reason
    `ReservationNotFound`. The message names the reservation."""
    reported = [excerpt for kind, reason, excerpt in _reported_class_conditions(cc) if _names_missing_reservation(kind, reason)]
    if not reported:
        return None
    return {
        "object": f"ComputeClass/{cc['metadata']['name']}",
        "excerpt": CCC_CONDITION_JOINER.join(reported),
        "severity": MISSING_RESERVATION_SEVERITY,
        "impact": CLASS_RESERVATION_NOT_FOUND_IMPACT,
        "needs_triage": RESERVED_CLASS_TRIAGE,
    }


def class_reservation_hit(affinity_hit: dict | None, missing_hit: dict | None) -> dict | None:
    """One §3.10 hit for a ComputeClass, from its affinity form (a) and its
    missing-reservation form (b). The finding identity is (check, cluster,
    namespace, object), so a class with the two forms gets one candidate, as
    `check_ccc_large_vm_scarcity` files one. That candidate holds the two
    excerpts and the two Impact sentences.

    It keeps the marker of (b). So the automatic sweep opens no pull request
    for the fix of (a) on that class while (b) is open: one identity holds one
    marker, and a fix of (b) can create a billed reservation."""
    if not affinity_hit or not missing_hit:
        return affinity_hit or missing_hit
    return {
        **missing_hit,
        "excerpt": RESERVATION_EXCERPT_JOINER.join([affinity_hit["excerpt"], missing_hit["excerpt"]]),
        "impact": RESERVATION_IMPACT_JOINER.join([affinity_hit.get("impact") or IMPACT[RESERVATION_MISMATCH_RISK], missing_hit["impact"]]),
    }


def check_compute_class_status(cc: dict, *, reservation_filed: bool = False) -> dict | None:
    """SOP 3.12(b): GKE's own verdict on the class. One hit when the status
    carries a `...Misconfigured` condition as `True` or `Health` as `False`,
    with each such condition's reason and message as the excerpt. A class with
    no status yet, or with no condition in that state, is not judged.

    `reservation_filed` says that `check_class_reservation_status` filed the
    class's missing reservation under 3.10(b). Those conditions are then left
    out here, and so is `Health` when no other condition says that the class
    is misconfigured: one fault is one finding."""
    reported = _reported_class_conditions(cc)
    if reservation_filed:
        reported = [c for c in reported if not _names_missing_reservation(c[0], c[1])]
        if all(kind == CCC_HEALTH_CONDITION for kind, _, _ in reported):
            return None
    if not reported:
        return None
    return {
        "object": f"ComputeClass/{cc['metadata']['name']}",
        "excerpt": CCC_CONDITION_JOINER.join(excerpt for _, _, excerpt in reported),
        "needs_triage": CLASS_STATUS_TRIAGE,
    }


def check_dangling_compute_class(workload: dict, compute_classes_by_name: dict[str, dict], node_pool_labels: set[str] | None, *, autopilot: bool = False) -> dict | None:
    """`node_pool_labels` is `None` when the pool labels are unknown -- an
    Autopilot cluster with no user node pools, or a `node-pools list` the
    caller could not read -- and a set, possibly empty, when they are known.

    The second arm used to test the set for truthiness, which silently
    conflated the two: a Standard cluster whose pools carry no
    `cloud.google.com/compute-class` label at all is the arm's own target case,
    and an empty set turned it off there. Only `None` turns it off now, and
    §3.9's `limitations` sentence is what says the read failed.
    """
    spec = workload.get("spec") or {}
    template_spec = ((spec.get("template") or {}).get("spec")) or spec
    # Deployments and StatefulSets are namespaced, and `derive_finding_id` keys
    # on (check, cluster, namespace, object): without this, `Deployment/api` in
    # `team-a` and in `team-b` share one identity, so one is dropped and the
    # delta alternates between them run to run.
    namespace = (workload.get("metadata") or {}).get("namespace", "")
    obj = f"{workload['kind']}/{workload['metadata']['name']}"
    selector = (template_spec.get("nodeSelector") or {}).get(COMPUTE_CLASS_LABEL)
    if selector and selector not in compute_classes_by_name:
        built_ins = AUTOPILOT_BUILT_IN_COMPUTE_CLASSES if autopilot else STANDARD_BUILT_IN_COMPUTE_CLASSES
        if selector in built_ins:
            # GKE provides it and provisions its nodes, so neither the dangling
            # arm nor the node-pool arm below has anything to compare against.
            return None
        return {"namespace": namespace, "object": obj, "excerpt": f"nodeSelector references ComputeClass {selector!r}, which does not exist"}
    if selector:
        cc = compute_classes_by_name[selector]
        # `is not True`, not `is False`: the CRD's field defaults to off, so the
        # ordinary way to leave auto-creation disabled is to omit
        # `nodePoolAutoCreation` altogether, and reading that absence as
        # "enabled" exempts the common case from the check.
        auto_create = ((cc.get("spec") or {}).get("nodePoolAutoCreation") or {}).get("enabled")
        if auto_create is not True and node_pool_labels is not None and selector not in node_pool_labels:
            return {"namespace": namespace, "object": obj, "excerpt": f"references ComputeClass {selector!r} with nodePoolAutoCreation disabled and no matching node pool label/taint"}
    if selector:
        # `limits` as well as `requests`. The canonical GPU manifest -- Google's
        # own documentation, and effectively every real workload -- sets
        # `nvidia.com/gpu` under `limits` alone. Kubernetes defaults `requests`
        # from `limits` on a Pod, but these are Deployment and StatefulSet pod
        # *templates*, which are not defaulted, so a requests-only read makes
        # this check inert rather than failing.
        def _wants_gpu(container: dict) -> bool:
            resources = container.get("resources") or {}
            return any(
                GPU_RESOURCE in (resources.get(field) or {})
                for field in ("requests", "limits")
            )

        requests_gpu = any(_wants_gpu(c) for c in template_spec.get("containers") or [])
        # A keyless `operator: Exists` tolerates every taint, the GPU one included.
        tolerates_gpu = any(
            t.get("key") == GPU_RESOURCE or (not t.get("key") and t.get("operator") == TOLERATION_EXISTS)
            for t in template_spec.get("tolerations") or []
        )
        if requests_gpu and not tolerates_gpu:
            return {"namespace": namespace, "object": obj, "excerpt": f"GPU workload references ComputeClass {selector!r} without an nvidia.com/gpu toleration"}
    return None


# --------------------------------------------------------------------------- #
# 3.9 single-zone-nodepool
# --------------------------------------------------------------------------- #


def _ceiling_impact(ceiling: int, live: int, has_nap: bool) -> str:
    """§3.9's ceiling Impact, with only the clauses that hold.

    The sentence this replaces said "the next scale-up stops there whatever
    capacity the zone has" at any fullness over 90%, and cluster autoscaler
    skips a node group on exactly one condition: `currentTargetSize >=
    nodeGroup.MaxSize()`. At the check's own worked example, `27 >= 30` is
    false and the next scale-up adds three more nodes. A 90% threshold
    guarantees 10% headroom, so the claim was true at exactly one point in the
    band that fires it -- and a test asserted it at 27/30.
    """
    headroom = ceiling - live
    if headroom <= 0:
        return _CEILING_AT_LIMIT.format(live=live, ceiling=ceiling) + "." + (
            _CEILING_NAP_CLAUSE if has_nap else ""
        ) + _CEILING_SUPPLY_CLAUSE
    near = _CEILING_NEAR_LIMIT.format(
        percent=live / ceiling * 100,
        live=live,
        ceiling=ceiling,
        headroom=headroom,
        noun="node" if headroom == 1 else "nodes",
    )
    return (
        near
        + _CEILING_TARGET_CAVEAT
        + (_CEILING_NAP_CLAUSE if has_nap else "")
        + _CEILING_SUPPLY_CLAUSE
    )


def _pool_ceiling(autoscaling: dict, locations: list) -> tuple[int | None, str]:
    """The pool's real node ceiling, and the field the number came from.

    `maxNodeCount` is per *location* -- the GKE API's own wording is "maximum
    number of nodes for one location in the NodePool" -- while
    `totalMaxNodeCount` is pool-wide; the two are mutually exclusive. The live
    count this is compared against is a pool total summed over every zone, so
    reading the per-zone field as a pool ceiling makes a three-zone pool look
    three times as full as it is. That matters more than it sounds: multi-zone
    is precisely what the zone-locked arm's remediation tells operators to
    build, so taking this check's advice was what armed its false positive.

    Returns `(None, "")` for any input that does not pin both numbers. A pool
    whose `autoscaling` is present but disabled has no ceiling to be near, and
    a pool with no `locations` has an unknown zone span -- multiplying
    `maxNodeCount` by an assumed 1 there would call a three-zone pool at 30%
    full 90% full, which is the false positive this function exists to remove,
    re-armed by a missing field.
    """
    if not autoscaling.get("enabled"):
        return None, ""
    total_max = _gce_int(autoscaling.get("totalMaxNodeCount"))
    if total_max:
        return total_max, "totalMaxNodeCount"
    per_zone = _gce_int(autoscaling.get("maxNodeCount"))
    if not per_zone:
        return None, ""
    zones = len(locations)
    if zones == 0:
        return None, ""
    if zones == 1:
        return per_zone, "maxNodeCount"
    return per_zone * zones, f"maxNodeCount {per_zone}/zone x {zones} zones"


def refused_for_capacity(message: str) -> bool:
    """Whether the scheduler's message names a capacity or placement clause
    (`CAPACITY_REFUSAL_CLAUSES`)."""
    return any(clause in message for clause in CAPACITY_REFUSAL_CLAUSES)


def is_unschedulable(pod: dict) -> bool:
    """A Pending pod the scheduler has refused for capacity or placement:
    `PodScheduled` is `False` with reason `Unschedulable` and a message naming
    one of the scheduler's capacity or placement clauses. A Pending pod whose
    `PodScheduled` is `True` is placed and waiting on something else (an
    image, a volume attach); a pod with no such condition yet has not been
    looked at; a pod refused for an unbound claim or a volume binding wait
    is not held by the pool. None of those is backlog."""
    status = pod.get("status") or {}
    if status.get("phase") != PENDING_PHASE:
        return False
    for condition in status.get("conditions") or []:
        if isinstance(condition, dict) and condition.get("type") == POD_SCHEDULED_CONDITION:
            return (
                condition.get("status") == CONDITION_FALSE
                and condition.get("reason") == UNSCHEDULABLE_REASON
                and refused_for_capacity(str(condition.get("message") or ""))
            )
    return False


def workload_of(pod: dict) -> str:
    """The name a reader knows the pod by: the cost collector's sizing owner
    (the controller reference, a Deployment in place of its ReplicaSet, the
    pod itself when unowned), so both streams name one workload the same way."""
    # The cost stream's owner rule, shared rather than copied.
    from fleet_waste import _sizing_owner

    return _sizing_owner(pod.get("metadata") or {})[1]


def pool_label_index(node_pools: list[dict], nodes: list[dict]) -> dict[tuple[str, str], set[str]]:
    """Which pools carry each label, from the live `Node` objects plus each
    pool's `config.labels`: the retrospective collector's reader, so a selector
    resolves against the labels GKE stamped rather than a prediction of them."""
    # The retrospective's label reader, shared rather than copied.
    from upgrade_retrospective import pool_labels

    index = pool_labels({"nodePools": node_pools}, nodes)
    # A pool with no live node has no node to stamp its own name on; the
    # record names it, so a selector on the pool label still finds it.
    for pool in node_pools:
        name = str(pool.get("name", ""))
        if name:
            index.setdefault((NODEPOOL_LABEL, name), set()).add(name)
    return index


def pool_taint_records(node_pools: list[dict]) -> dict[str, dict]:
    """Each pool's config taints in the scheduler's shape, the retrospective's
    reader, built once per cluster."""
    from upgrade_retrospective import pool_records_of

    return pool_records_of({"nodePools": node_pools})


def pinned_pool(pod: dict, node_pools: list[dict], label_index: dict[tuple[str, str], set[str]], records: dict[str, dict] | None = None) -> str | None:
    """The one pool the scheduler could place the pod on, or None. A pool is a
    candidate when its nodes carry every pair of the pod's `nodeSelector` and
    the pod tolerates the pool's blocking taints; the pod is this pool's
    backlog only when it is the sole candidate. Two candidates pin it to
    neither. On a cluster with one pool, every selected pod is that pool's.
    An empty selector pins the pod nowhere; a pod held by affinity alone is
    not read here. The question is where the pod can go, not which pool it
    prefers, so the retrospective's narrowing rule does not apply. `records`
    is `pool_taint_records(node_pools)`, built once per cluster by the caller."""
    from upgrade_retrospective import _tolerates, pod_tolerations

    spec = pod.get("spec") or {}
    selector = spec.get("nodeSelector") or {}
    if not selector:
        return None
    tolerations = pod_tolerations(spec)
    if records is None:
        records = pool_taint_records(node_pools)
    candidates = []
    for pool in node_pools:
        name = str(pool.get("name", ""))
        if not all(name in label_index.get((str(k), str(v)), set()) for k, v in selector.items()):
            continue
        if not all(_tolerates(tolerations, taint) for taint in records.get(name, {}).get("taints", [])):
            continue
        candidates.append(name)
    return candidates[0] if len(candidates) == 1 else None


def read_unschedulable_pods(*, run: RunFn, env: dict) -> tuple[list[dict], str]:
    """The cluster's Unschedulable pods, from one server-filtered paged read of
    its Pending pods. `(pods, "")` on success; `([], why)` when the read
    failed, for a `limitations` sentence: the arms grade without it, so the
    failure costs the backlog clause and nothing else."""
    parsed, result = paged_dump((PODS_KIND,), run=run, env=env, query=PENDING_PODS_QUERY)
    if parsed is None:
        return [], f"rc={result.rc}: {result.stderr.strip()[:STDERR_EXCERPT_CHARS] or 'no stderr'}"
    return [p for p in parsed.get("items") or [] if isinstance(p, dict) and is_unschedulable(p)], ""


def backlog_clause(pods: list[dict]) -> str:
    """The harm a reader acts on, in one clause: how many pods the scheduler
    refuses, which workload they belong to, and that this pool is where they
    are pinned. One shape for every count, the noun plural even at 1: the
    ledger is graded on the clause, and a count of one is the live state of
    a fleet whose desired count sits one above the pool's capacity."""
    counts: dict[str, int] = {}
    for pod in pods:
        workload = workload_of(pod)
        counts[workload] = counts.get(workload, 0) + 1
    if len(counts) == 1:
        workloads = next(iter(counts))
    else:
        workloads = ", ".join(f"{w} ({n})" for w, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    return f"{len(pods)} Unschedulable pods of {workloads} select this pool and cannot be placed"


def check_single_zone_nodepool(pool: dict, has_nap: bool, current_node_count: int, *, multi_zone_machine_types: frozenset[str] = frozenset(), unschedulable_pods: Sequence[dict] = ()) -> dict | None:
    """`current_node_count` must be the pool's *live* node count (counted
    from the cluster's own `Node` objects, grouped by the
    `cloud.google.com/gke-nodepool` label) -- `initialNodeCount` is a
    creation-time field the GKE API never updates as the autoscaler scales
    the pool, so it cannot stand in for "how close to `maxNodeCount` is this
    pool right now".

    The two arms are not exclusive and the check must not pick one. A
    single-zone pool at 2/2 returned only the zone-locked sentence, which
    makes the stall contingent on a future stockout when scale-up is already
    stopped for a reason that has nothing to do with supply. Both conditions
    hold, so both are reported.

    `multi_zone_machine_types` holds the machine type of every untainted pool
    on the cluster that spans more than one zone. A zonal pool is spared only when
    one of them is its own machine type and it carries no taints: that pool
    is somewhere its pods can go when the zone stocks out. Any multi-zone pool
    used to spare every zonal one, which let a GPU pool pinned to one zone
    beside a regional default pool pass -- the zone-locked pool this check is
    for. The excerpt names what was tested, a fact this call was given.

    `unschedulable_pods` are the pods `pinned_pool` resolved to this pool that
    the scheduler refuses right now. They decide nothing: the arms do.
    They are the live backlog the excerpt then names, because "at its
    ceiling" tells an operator the pool cannot grow and not that anything is
    waiting on it.
    """
    locations = pool.get("locations") or []
    autoscaling = pool.get("autoscaling") or {}
    config = pool.get("config") or {}
    machine_type = config.get("machineType") or ""
    taints = config.get("taints") or []
    fallback = bool(machine_type) and machine_type in multi_zone_machine_types and not taints
    # Exactly one: an empty `locations` is an unknown zone span, as
    # `_pool_ceiling` reads it, not a pool locked to a zone.
    zone_locked = len(locations) == 1 and autoscaling.get("enabled") and not has_nap and not fallback
    ceiling, basis = _pool_ceiling(autoscaling, locations)
    at_ceiling = bool(ceiling) and current_node_count >= NODEPOOL_CEILING_FRACTION * ceiling
    if not zone_locked and not at_ceiling:
        return None
    excerpts, impacts = [], []
    if zone_locked:
        if taints:
            keys = ", ".join(sorted({str(t.get("key", "")) for t in taints if isinstance(t, dict)}))
            why = f"tainted ({keys}), so no other pool is counted as its fallback"
        else:
            why = f"no multi-zone node pool of machine type {machine_type or 'unknown'} on the cluster"
        excerpts.append(f"{ZONE_LOCKED_ARM_PREFIX}{locations}), autoscaling enabled, no NAP, {why}")
        impacts.append(_IMPACT_ZONE_LOCKED)
    if at_ceiling:
        # Name the arm and the zone span. This condition has nothing to do with
        # zones -- it fires on a regional pool spanning three of them -- but it
        # is published under a slug called `single-zone-nodepool`, and a bare
        # "9/10 live nodes" left the reader nothing to tell the two arms apart.
        # 3.9 keys its impact and its remediation off this prefix, so a run
        # stops proposing multi-zone node pools to an operator who has them.
        excerpts.append(
            f"{CEILING_ARM_PREFIX} {current_node_count}/{ceiling} live nodes "
            f"({current_node_count / ceiling * 100:.0f}% of {basis}), zones {locations}"
        )
        impacts.append(_ceiling_impact(ceiling, current_node_count, has_nap))
    if unschedulable_pods:
        excerpts.append(backlog_clause(list(unschedulable_pods)))
    return {
        "object": f"NodePool/{pool.get('name', '')}",
        "excerpt": "; ".join(excerpts),
        "impact": " ".join(impacts),
    }


# --------------------------------------------------------------------------- #
# 3.15 gpu-pool-missing-taint
# --------------------------------------------------------------------------- #


def has_accelerators(pool: dict) -> bool:
    """Whether the node pool's settings list GPUs: `config.accelerators` is
    GKE's list of them. A pool without that list is not this check's subject."""
    return bool((pool.get("config") or {}).get("accelerators"))


def blocks_untolerating_pods(taints: Sequence[dict]) -> bool:
    """Whether one of a pool's taints, in the scheduler's shape
    (`pool_taint_records`), keeps a pod with no toleration off its nodes: any
    key, a blocking effect. GKE's own `nvidia.com/gpu=present:NoSchedule`, a
    ComputeClass taint and an owner's own dedicated taint all do; a
    `PreferNoSchedule` taint does not."""
    from upgrade_retrospective import BLOCKING_TAINT_EFFECTS

    return any((taint.get("effect") or "") in BLOCKING_TAINT_EFFECTS for taint in taints)


def pool_opted_out(pool: dict) -> bool:
    """The standard exclusion S4 for a node pool: the opt-out label among the node labels in the
    pool's settings (`config.labels`). It is read from the settings, so it is
    read the same for a pool with no node; a label put on a live node by hand
    is not read."""
    return ((pool.get("config") or {}).get("labels") or {}).get(OPT_OUT_LABEL) == OPT_OUT_VALUE


def declares_none(quantity: object) -> bool:
    """Whether a resource quantity is a declared zero: the key is there and
    asks for nothing."""
    return bool(ZERO_QUANTITY_RE.match(str(quantity)))


def pod_requests_gpu(pod: dict) -> bool:
    """Whether any container of the pod asks for an NVIDIA device resource,
    under `requests` or `limits` (Kubernetes defaults a missing request to
    the limit): `nvidia.com/gpu`, or another name in that domain, which
    NVIDIA's device plugin can be set to advertise a MIG slice or a shared
    GPU by. A declared zero asks for none, so it is no request; a quantity
    that does not read as zero counts as one."""
    spec = pod.get("spec") or {}
    containers = [*(spec.get("containers") or []), *(spec.get("initContainers") or [])]
    return any(
        str(resource).startswith(GPU_RESOURCE_DOMAIN) and not declares_none(quantity)
        for container in containers
        if isinstance(container, dict)
        for field in CONTAINER_RESOURCE_FIELDS
        for resource, quantity in ((container.get("resources") or {}).get(field) or {}).items()
    )


def pods_without_gpu(pods: Sequence[dict], node_names: Sequence[str]) -> list[dict]:
    """The pods on these nodes that §3.15 counts: on one of the nodes, not
    finished, not a DaemonSet's (every node runs those), not in a system
    namespace, requesting no GPU, and holding no resource claim. A pod with a
    resource claim may take its GPU through the claim, which this read cannot
    resolve, so it is left out rather than named as work that needs no GPU."""
    on_nodes = set(node_names)
    counted = []
    for pod in pods:
        if not isinstance(pod, dict):
            continue
        meta = pod.get("metadata") or {}
        spec = pod.get("spec") or {}
        if spec.get("nodeName") not in on_nodes:
            continue
        if (pod.get("status") or {}).get("phase") in POD_FINISHED_PHASES:
            continue
        if any(isinstance(o, dict) and o.get("kind") == DAEMONSET_KIND for o in meta.get("ownerReferences") or []):
            continue
        if _is_system_namespace(str(meta.get("namespace") or "")):
            continue
        if pod_requests_gpu(pod) or spec.get("resourceClaims"):
            continue
        counted.append(pod)
    return counted


def pods_on_node_query(node_name: str) -> dict[str, str]:
    """The server-side filter of one node's pods."""
    return {FIELD_SELECTOR_KEY: PODS_ON_NODE_SELECTOR.format(node=node_name)}


def read_pods_on_nodes(node_names: Sequence[str], *, run: RunFn, env: dict) -> tuple[list[dict] | None, str]:
    """The pods on each of these nodes, one server-filtered paged read a
    node. `(pods, "")` on success; `(None, why)` when a read failed: the
    finding then files on the pool's settings alone, and `why` is for the log."""
    pods: list[dict] = []
    for name in node_names:
        parsed, result = paged_dump((PODS_KIND,), run=run, env=env, query=pods_on_node_query(name))
        if parsed is None:
            return None, READ_FAILURE.format(rc=result.rc, stderr=result.stderr.strip()[:STDERR_EXCERPT_CHARS] or NO_STDERR)
        pods.extend(p for p in parsed.get("items") or [] if isinstance(p, dict))
    return pods, ""


def _named_with_rest(names: Sequence[str], limit: int) -> str:
    """`names` joined, the first `limit` of them, with the rest counted."""
    shown = OPTION_LIST_SEPARATOR.join(names[:limit])
    return shown + GPU_POOL_AND_MORE.format(count=len(names) - limit) if len(names) > limit else shown


def gpu_pool_unprotected(pool: dict, taints: Sequence[dict], plain_pools: Sequence[str]) -> bool:
    """What the pool's settings alone decide: it has accelerators, no blocking
    taint and no opt-out label, and the cluster has another pool
    (`plain_pools`) for a pod with no toleration. No pod is read for a pool
    this clears."""
    return has_accelerators(pool) and bool(plain_pools) and not blocks_untolerating_pods(taints) and not pool_opted_out(pool)


def check_gpu_pool_missing_taint(
    pool: dict, taints: Sequence[dict], plain_pools: Sequence[str], live_node_count: int, stray_pods: Sequence[dict] | None, nodes_read: int
) -> dict | None:
    """A node pool with accelerators that no blocking taint protects, on a
    cluster that also has a node pool a pod with no toleration can run on
    instead: one without accelerators and without a blocking taint of its
    own (`plain_pools`, their names). `taints` are the pool's own, in the
    scheduler's shape.

    GKE taints a GPU pool itself only when the cluster already has a pool
    without GPUs, and its page says it does not apply the taint to existing
    GPU nodes when such a pool comes later, so a pool can stay without one.
    On a cluster with GPU pools only there is nowhere else for a pod to go
    and no taint is GKE's own state: not a finding. Nor is it one where every
    other pool is tainted, because the GPU pool is then the cluster's only
    pool for ordinary pods; nor where the owners set the standard opt-out
    label on the pool (`pool_opted_out`).

    The pool's settings decide the finding. The pods decide its grade:
    `stray_pods` are the pods `pods_without_gpu` kept from the read of
    `nodes_read` of the pool's `live_node_count` nodes, or `None` when that
    read failed. With one or more the pool is being used by work that needs
    no GPU and the finding is `GPU_POOL_IN_USE_SEVERITY`; with none, with no
    node, or with the pods unread, it is the configuration alone."""
    if not gpu_pool_unprotected(pool, taints, plain_pools):
        return None
    config = pool.get("config") or {}
    accelerators = OPTION_LIST_SEPARATOR.join(
        GPU_POOL_ACCELERATOR.format(
            count=a.get("acceleratorCount", GPU_POOL_ACCELERATOR_COUNT_UNKNOWN), kind=a.get("acceleratorType", GPU_POOL_ACCELERATOR_KIND_UNKNOWN)
        )
        for a in config.get("accelerators") or []
        if isinstance(a, dict)
    )
    excerpts = [
        GPU_POOL_ACCELERATORS.format(accelerators=accelerators, machine_type=config.get("machineType") or UNKNOWN_MACHINE_TYPE),
        GPU_POOL_NO_TAINT,
    ]
    hit: dict = {"object": NODE_POOL_OBJECT.format(name=pool.get("name", ""))}
    nodes = GPU_POOL_NODES_READ.format(read=nodes_read, live=live_node_count)
    if not live_node_count:
        excerpts.append(GPU_POOL_NO_NODE)
    elif stray_pods is None:
        excerpts.append(GPU_POOL_PODS_UNREAD)
    elif not stray_pods:
        excerpts.append(GPU_POOL_NO_STRAY_POD.format(nodes=nodes))
    else:
        counts: dict[str, int] = {}
        for pod in stray_pods:
            workload = f"{(pod.get('metadata') or {}).get('namespace', '')}/{workload_of(pod)}"
            counts[workload] = counts.get(workload, 0) + 1
        ranked = [f"{w} ({n})" for w, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        excerpts.append(
            GPU_POOL_STRAY_PODS[len(stray_pods) > 1].format(count=len(stray_pods), nodes=nodes, workloads=_named_with_rest(ranked, GPU_POOL_WORKLOADS_NAMED_MAX))
        )
        hit["severity"] = GPU_POOL_IN_USE_SEVERITY
    excerpts.append(GPU_POOL_PLAIN_POOLS[len(plain_pools) > 1].format(pools=_named_with_rest(list(plain_pools), GPU_POOL_PLAIN_POOLS_NAMED_MAX)))
    hit["excerpt"] = EXCERPT_SEPARATOR.join(excerpts)
    return hit


# --------------------------------------------------------------------------- #
# 3.16 nap-multifamily-node-affinity
# --------------------------------------------------------------------------- #


def _required_node_selector_terms(template_spec: dict) -> list[dict]:
    """Return `requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms`
    dict entries from `template_spec`, tolerating missing or non-dict shapes."""
    affinity = template_spec.get("affinity")
    if not isinstance(affinity, dict):
        return []
    node_affinity = affinity.get("nodeAffinity")
    if not isinstance(node_affinity, dict):
        return []
    required = node_affinity.get("requiredDuringSchedulingIgnoredDuringExecution")
    if not isinstance(required, dict):
        return []
    terms = required.get("nodeSelectorTerms")
    if not isinstance(terms, list):
        return []
    return [term for term in terms if isinstance(term, dict)]


def _selects_compute_class_via_affinity(terms: list[dict]) -> bool:
    """Whether any required nodeSelectorTerm targets a ComputeClass via
    `cloud.google.com/compute-class` (`In` with a non-empty value list)."""
    for term in terms:
        exprs = term.get("matchExpressions")
        if not isinstance(exprs, list):
            continue
        for expr in exprs:
            if not isinstance(expr, dict):
                continue
            if expr.get("key") != COMPUTE_CLASS_LABEL or expr.get("operator") != NODE_AFFINITY_IN_OPERATOR:
                continue
            values = expr.get("values")
            if isinstance(values, list) and any(isinstance(v, str) and v.strip() for v in values):
                return True
    return False


def check_nap_multifamily_node_affinity(workload: dict) -> dict | None:
    """§3.16: a workload on a NAP-enabled Standard cluster whose required
    `nodeAffinity` lists two or more distinct `cloud.google.com/machine-family`
    values in a single `In` expression without selecting a ComputeClass or
    pinning a single machine family via `nodeSelector`.

    Preferred affinity (`preferredDuringSchedulingIgnoredDuringExecution`),
    single-value `In` expressions, non-`In` operators (`NotIn`, `Exists`), and
    multiple `nodeSelectorTerms` each carrying one family value are not flagged:
    live tests on GKE 1.36.4 showed NAP provisions a pool for single-value
    terms while failing with `no.scale.up.nap.pod.zonal.failing.predicates` on
    a multi-value `In` list."""
    spec = workload.get("spec")
    if not isinstance(spec, dict):
        return None
    template = spec.get("template")
    template_spec = template.get("spec") if isinstance(template, dict) else None
    if not isinstance(template_spec, dict):
        template_spec = spec

    node_selector = template_spec.get("nodeSelector")
    if isinstance(node_selector, dict):
        if node_selector.get(COMPUTE_CLASS_LABEL):
            return None
        if node_selector.get(MACHINE_FAMILY_LABEL):
            return None

    terms = _required_node_selector_terms(template_spec)
    if not terms or _selects_compute_class_via_affinity(terms):
        return None

    multi_values: list[str] = []
    for term in terms:
        exprs = term.get("matchExpressions")
        if not isinstance(exprs, list):
            continue
        for expr in exprs:
            if not isinstance(expr, dict):
                continue
            if expr.get("key") != MACHINE_FAMILY_LABEL or expr.get("operator") != NODE_AFFINITY_IN_OPERATOR:
                continue
            raw_values = expr.get("values")
            if not isinstance(raw_values, list):
                continue
            distinct = list(dict.fromkeys(v.strip() for v in raw_values if isinstance(v, str) and v.strip()))
            if len(distinct) >= MIN_MULTIFAMILY_VALUES:
                for family in distinct:
                    if family not in multi_values:
                        multi_values.append(family)

    if len(multi_values) < MIN_MULTIFAMILY_VALUES:
        return None

    meta = workload.get("metadata") or {}
    kind = workload.get("kind") or ""
    name = meta.get("name") or ""
    if not kind or not name:
        return None
    return {
        "namespace": meta.get("namespace", ""),
        "object": f"{kind}/{name}",
        "excerpt": NAP_MULTIFAMILY_EXCERPT.format(
            label=MACHINE_FAMILY_LABEL,
            values=OPTION_LIST_SEPARATOR.join(multi_values),
        ),
    }


# --------------------------------------------------------------------------- #
# 3.17 tpu-nap-limit-unset
# --------------------------------------------------------------------------- #


class TpuPoolCapability(NamedTuple):
    """Existing non-ComputeClass TPU node-pool capability on a cluster."""

    tpu_type: str
    topology: str
    chips_per_node: int | None
    blocking_taints: tuple[tuple[str, str, str], ...] = ()


def _nap_resource_limits_map(resource_limits: Sequence[dict] | None) -> dict[str, int]:
    """Map NAP `autoscaling.resourceLimits[].resourceType` -> integer `maximum`.

    GKE serialises `int64` `maximum` as a JSON string and omits it when proto3's
    default (`0`) is set, so an entry naming `resourceType` without `maximum`
    means `maximum == 0`. Entries with unparseable non-null `maximum` are skipped.
    """
    limits: dict[str, int] = {}
    for entry in resource_limits or []:
        if not isinstance(entry, dict):
            continue
        rtype = str(entry.get("resourceType") or "").strip()
        if not rtype:
            continue
        raw_max = entry.get("maximum")
        maximum = 0 if raw_max is None else _gce_int(raw_max, default=None)
        if maximum is not None:
            limits[rtype] = max(limits[rtype], maximum) if rtype in limits else maximum
    return limits


def _parse_tpu_topology_chips(topology: object) -> int | None:
    """Multiply `x`-delimited positive dimensions of a TPU topology (`2x4` -> 8)."""
    if not isinstance(topology, str):
        return None
    parts = [part.strip() for part in topology.strip().lower().split(TPU_TOPOLOGY_DELIMITER)]
    if len(parts) < TPU_TOPOLOGY_MIN_DIMS or not all(TPU_TOPOLOGY_DIM_RE.fullmatch(p) for p in parts):
        return None
    chips = 1
    for part in parts:
        chips *= int(part)
    return chips


def _parse_tpu_quantity(quantity: object) -> int | None:
    """Parse a `google.com/tpu` quantity: `0` for declared zero, positive int, or None."""
    if quantity is None or isinstance(quantity, bool):
        return None
    if declares_none(quantity):
        return 0
    if isinstance(quantity, int):
        return quantity if quantity > 0 else None
    raw = str(quantity).strip()
    if TPU_TOPOLOGY_DIM_RE.fullmatch(raw):
        return int(raw)
    return None


def _container_tpu_chips(container: dict) -> int:
    """TPU chips requested by one container (`requests` or `limits`, max of both)."""
    resources = container.get("resources") or {}
    chips = 0
    for field in CONTAINER_RESOURCE_FIELDS:
        parsed = _parse_tpu_quantity((resources.get(field) or {}).get(TPU_RESOURCE))
        if parsed and parsed > chips:
            chips = parsed
    return chips


def _pod_tpu_chips(template_spec: dict) -> int:
    """Effective `google.com/tpu` chip request across containers and initContainers."""
    regular_sum = sum(
        _container_tpu_chips(container)
        for container in (template_spec.get("containers") or [])
        if isinstance(container, dict)
    )
    init_max = 0
    for container in template_spec.get("initContainers") or []:
        if not isinstance(container, dict):
            continue
        chips = _container_tpu_chips(container)
        if container.get("restartPolicy") == RESTART_POLICY_ALWAYS:
            regular_sum += chips
        elif chips > init_max:
            init_max = chips
    return max(regular_sum, init_max)


def _pod_single_node_label(template_spec: dict, key: str) -> str:
    """Return a single required value for `key` from `nodeSelector` or single-term `nodeAffinity`."""
    node_selector = template_spec.get("nodeSelector")
    selector_val = node_selector.get(key) if isinstance(node_selector, dict) else None
    if selector_val is not None and str(selector_val).strip():
        return str(selector_val).strip()
    terms = _required_node_selector_terms(template_spec)
    if len(terms) != 1:
        return ""
    matched: set[str] = set()
    for expr in terms[0].get("matchExpressions") or []:
        if not isinstance(expr, dict) or expr.get("key") != key:
            continue
        if expr.get("operator") != NODE_AFFINITY_IN_OPERATOR:
            return ""
        values = [str(v).strip() for v in (expr.get("values") or []) if str(v).strip()]
        if len(values) != 1:
            return ""
        matched.add(values[0])
    return next(iter(matched)) if len(matched) == 1 else ""


def _custom_tpu_blocking_taints(taints: Sequence[dict] | None) -> tuple[tuple[str, str, str], ...]:
    """Extract standing custom `NoSchedule`/`NoExecute` taints on a TPU pool or node.

    Skips GKE's default `google.com/tpu=present:NoSchedule` taint (auto-tolerated
    by GKE's TPU admission webhook on Pods requesting `google.com/tpu`), node-state
    and Cluster Autoscaler startup taints (`collect._is_node_state_taint`), and
    GKE Node Readiness Controller `readiness.k8s.io/*` startup taints.
    """
    if not taints:
        return ()
    from collect import _is_node_state_taint
    from upgrade_retrospective import BLOCKING_TAINT_EFFECTS

    out: set[tuple[str, str, str]] = set()
    for taint in taints:
        if not isinstance(taint, dict):
            continue
        effect = str(taint.get("effect") or "")
        if effect not in BLOCKING_TAINT_EFFECTS:
            continue
        key = str(taint.get("key") or "")
        value = str(taint.get("value") or "")
        if key == TPU_RESOURCE and value == TPU_TAINT_VALUE and effect == TAINT_EFFECT_NO_SCHEDULE:
            continue
        if _is_node_state_taint(key) or key.startswith(GKE_NODE_READINESS_TAINT_PREFIX):
            continue
        out.add((key, value, effect))
    return tuple(sorted(out))


def _machine_type_tpu_chips(machine_type: str) -> int | None:
    """Extract per-node TPU chip count from a GCE TPU machine type (`*-<N>t`)."""
    match = TPU_MACHINE_CHIPS_RE.search(machine_type.strip().lower())
    return int(match.group(1)) if match else None


def _existing_tpu_pools(
    node_pools: Sequence[dict],
    nodes: Sequence[dict],
    live_node_count_by_pool: dict[str, int],
) -> frozenset[TpuPoolCapability]:
    """Discover existing non-ComputeClass TPU pools from live `Node` labels/taints
    and from `nodePools[]` config (for autoscaling pools — live or scaled to zero —
    and for live static pools whose TPU node labels have not appeared yet)."""
    dict_pools = [pool for pool in node_pools if isinstance(pool, dict)]
    pool_records = pool_taint_records(dict_pools) if dict_pools else {}
    pool_chips_by_name: dict[str, int | None] = {}
    pool_taints_by_name: dict[str, tuple[tuple[str, str, str], ...]] = {}
    for pool in dict_pools:
        pool_name = str(pool.get("name") or "")
        if not pool_name:
            continue
        machine_type = str((pool.get("config") or {}).get("machineType") or "")
        pool_chips_by_name[pool_name] = _machine_type_tpu_chips(machine_type)
        pool_taints_by_name[pool_name] = _custom_tpu_blocking_taints(
            (pool_records.get(pool_name) or {}).get("taints")
        )

    caps: set[TpuPoolCapability] = set()
    live_tpu_pool_names: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        labels = (node.get("metadata") or {}).get("labels") or {}
        if labels.get(COMPUTE_CLASS_LABEL):
            continue
        tpu_type = str(labels.get(TPU_ACCELERATOR_LABEL) or "").strip()
        if not tpu_type:
            continue
        pool_name = str(labels.get(NODEPOOL_LABEL) or "")
        if pool_name:
            live_tpu_pool_names.add(pool_name)
        topology = str(labels.get(TPU_TOPOLOGY_LABEL) or "").strip()
        status = node.get("status") or {}
        chips = (
            _parse_tpu_quantity((status.get("capacity") or {}).get(TPU_RESOURCE))
            or _parse_tpu_quantity((status.get("allocatable") or {}).get(TPU_RESOURCE))
            or _parse_tpu_quantity(labels.get(TPU_ACCELERATOR_COUNT_LABEL))
            or pool_chips_by_name.get(pool_name)
            or _machine_type_tpu_chips(str(labels.get(NODE_INSTANCE_TYPE_LABEL) or ""))
        )
        node_taints = _custom_tpu_blocking_taints((node.get("spec") or {}).get("taints"))
        merged_taints = tuple(sorted(set(node_taints) | set(pool_taints_by_name.get(pool_name, ()))))
        caps.add(
            TpuPoolCapability(
                tpu_type,
                topology,
                chips if (chips and chips > 0) else None,
                merged_taints,
            )
        )

    for pool in node_pools:
        if not isinstance(pool, dict):
            continue
        config = pool.get("config") or {}
        pool_labels = config.get("labels") or {}
        if pool_labels.get(COMPUTE_CLASS_LABEL):
            continue
        pool_name = str(pool.get("name") or "")
        autoscaling_on = bool((pool.get("autoscaling") or {}).get("enabled"))
        has_live = live_node_count_by_pool.get(pool_name, 0) > 0
        # Do not check `initialNodeCount`: it is creation-time only and never
        # updated when a static pool is manually resized to zero nodes.
        if not (autoscaling_on or has_live):
            continue
        if pool_name and pool_name in live_tpu_pool_names and not autoscaling_on:
            continue
        machine_type = str(config.get("machineType") or "").strip().lower()
        prefix = machine_type.split("-", 1)[0] if machine_type else ""
        tpu_type = str(pool_labels.get(TPU_ACCELERATOR_LABEL) or "").strip() or TPU_MACHINE_PREFIX_TO_TYPE.get(
            prefix, ""
        )
        if not tpu_type:
            continue
        chips = _machine_type_tpu_chips(machine_type)
        topology = str(
            (pool.get("placementPolicy") or {}).get("tpuTopology")
            or pool_labels.get(TPU_TOPOLOGY_LABEL)
            or ""
        ).strip()
        if not topology and chips is not None:
            topology = TPU_SINGLE_HOST_TOPOLOGIES.get((tpu_type, chips), "")
        caps.add(TpuPoolCapability(tpu_type, topology, chips, pool_taints_by_name.get(pool_name, ())))
    return frozenset(caps)


def _is_multihost_tpu_slice(tpu_type: str, topo_chips: int | None, per_node_chips: int | None) -> bool:
    """Whether `(tpu_type, topo_chips, per_node_chips)` describes a multi-host TPU slice.

    When `per_node_chips` is known (`google.com/tpu` request, `tpu.count`, or
    node capacity), a slice is multi-host whenever `topo_chips > per_node_chips`
    (for example v5e `2x4` = 8 chips at 4 chips/node on `ct5lp-hightpu-4t`) or
    whenever `tpu_type` is a known TPU family whose single-host ceiling
    (`TPU_SINGLE_HOST_MAX_CHIPS_BY_TYPE`) is below `topo_chips`. When
    `per_node_chips` is absent, falls back to `TPU_MAX_SINGLE_HOST_CHIPS`.
    """
    if topo_chips is None:
        return False
    if per_node_chips is not None and per_node_chips > 0:
        if topo_chips > per_node_chips:
            return True
        known_max = TPU_SINGLE_HOST_MAX_CHIPS_BY_TYPE.get(tpu_type)
        return known_max is not None and topo_chips > known_max
    max_single_host = TPU_SINGLE_HOST_MAX_CHIPS_BY_TYPE.get(tpu_type, TPU_MAX_SINGLE_HOST_CHIPS)
    return topo_chips > max_single_host


def _tpu_nap_limit_covers(limit: int, required_chips: int, *, is_multihost: bool) -> bool:
    """Whether an explicit NAP TPU `maximum` satisfies a slice's chip requirement.

    GKE Node Auto-Provisioning requires `maximum >= required_chips` for
    single-host slices, and strictly `maximum > required_chips` for multi-host
    slices so GKE can scale the slice atomically.
    """
    if limit <= 0:
        return False
    if required_chips == 0:
        return True
    return limit > required_chips if is_multihost else limit >= required_chips


def _tpu_pool_matches_workload(
    existing_pools: frozenset[TpuPoolCapability],
    tpu_type: str,
    topology: str,
    pod_chips: int,
    tolerations: Sequence[dict] = (),
) -> bool:
    """Whether any existing non-ComputeClass TPU pool can schedule this workload."""
    req_topo_chips = _parse_tpu_topology_chips(topology) if topology else None
    tolerate_fn = None
    tol_list = list(tolerations)
    for cap in existing_pools:
        if cap.tpu_type != tpu_type:
            continue
        if cap.blocking_taints:
            if tolerate_fn is None:
                from upgrade_retrospective import _tolerates as tolerate_fn
            if not all(
                tolerate_fn(tol_list, {"key": k, "value": v, "effect": e})
                for k, v, e in cap.blocking_taints
            ):
                continue
        if topology:
            if cap.topology == topology and (cap.chips_per_node is None or cap.chips_per_node >= pod_chips):
                return True
            if (
                not cap.topology
                and cap.chips_per_node is not None
                and req_topo_chips == cap.chips_per_node
                and cap.chips_per_node >= pod_chips
            ):
                return True
        else:
            pool_topo_chips = _parse_tpu_topology_chips(cap.topology) if cap.topology else None
            is_multihost = _is_multihost_tpu_slice(cap.tpu_type, pool_topo_chips, cap.chips_per_node)
            if not is_multihost and (cap.chips_per_node is None or cap.chips_per_node >= pod_chips):
                return True
    return False


def check_tpu_nap_limit_unset_workload(
    workload: dict,
    nap_limits: dict[str, int],
    *,
    existing_tpu_pools: frozenset[TpuPoolCapability] = frozenset(),
) -> dict | None:
    """§3.17 Arm 1: direct TPU Deployment/StatefulSet blocked by missing or
    insufficient cluster NAP `autoscaling.resourceLimits`.

    Workloads selecting a `ComputeClass` (`cloud.google.com/compute-class`) route
    through ComputeClass provisioning rather than direct NAP TPU generation, so
    Arm 1 exempts them and Arm 2 evaluates auto-creating TPU ComputeClasses.
    """
    spec = workload.get("spec")
    if not isinstance(spec, dict):
        return None
    template = spec.get("template")
    template_spec = template.get("spec") if isinstance(template, dict) else None
    if not isinstance(template_spec, dict):
        template_spec = spec
    node_selector = template_spec.get("nodeSelector")
    if isinstance(node_selector, dict) and node_selector.get(COMPUTE_CLASS_LABEL):
        return None
    if _selects_compute_class_via_affinity(_required_node_selector_terms(template_spec)):
        return None
    pod_chips = _pod_tpu_chips(template_spec)
    if pod_chips <= 0:
        return None
    tpu_type = _pod_single_node_label(template_spec, TPU_ACCELERATOR_LABEL)
    if not tpu_type:
        return None
    topology = _pod_single_node_label(template_spec, TPU_TOPOLOGY_LABEL)
    tolerations = [t for t in (template_spec.get("tolerations") or []) if isinstance(t, dict)]
    if _tpu_pool_matches_workload(existing_tpu_pools, tpu_type, topology, pod_chips, tolerations):
        return None
    topo_chips = _parse_tpu_topology_chips(topology) if topology else None
    required_chips = max(topo_chips or 0, pod_chips)
    is_multihost = _is_multihost_tpu_slice(tpu_type, topo_chips, pod_chips)
    limit = nap_limits.get(tpu_type)
    if limit is not None and _tpu_nap_limit_covers(limit, required_chips, is_multihost=is_multihost):
        return None

    meta = workload.get("metadata") or {}
    namespace = meta.get("namespace", "")
    kind = workload.get("kind") or ""
    name = meta.get("name") or ""
    if not kind or not name:
        return None
    obj = f"{kind}/{name}"
    topology_clause = f" (topology {topology})" if topology else ""
    pod_plural = "" if pod_chips == 1 else "s"
    req_plural = "" if required_chips == 1 else "s"
    if limit is None:
        omitted_template = TPU_WORKLOAD_MULTIHOST_OMITTED_EXCERPT if is_multihost else TPU_WORKLOAD_OMITTED_EXCERPT
        excerpt = omitted_template.format(
            pod_chips=pod_chips,
            resource=TPU_RESOURCE,
            pod_plural=pod_plural,
            tpu_type=tpu_type,
            topology_clause=topology_clause,
            required_chips=required_chips,
            req_plural=req_plural,
        )
    else:
        capped_template = TPU_WORKLOAD_MULTIHOST_CAPPED_EXCERPT if is_multihost else TPU_WORKLOAD_CAPPED_EXCERPT
        excerpt = capped_template.format(
            pod_chips=pod_chips,
            resource=TPU_RESOURCE,
            pod_plural=pod_plural,
            tpu_type=tpu_type,
            topology_clause=topology_clause,
            required_chips=required_chips,
            req_plural=req_plural,
            limit=limit,
        )
    return {"namespace": namespace, "object": obj, "excerpt": excerpt}


def check_tpu_nap_limit_unset_compute_class(cc: dict, nap_limits: dict[str, int]) -> dict | None:
    """§3.17 Arm 2: auto-creating TPU `ComputeClass` blocked by an *explicit*
    cluster NAP TPU resource limit set to `<= 0`, `< required_chips` (single-host),
    or `<= required_chips` (multi-host slice).

    Live verification on GKE 1.36.4 confirmed that a `ComputeClass` with
    `nodePoolAutoCreation.enabled: true` and explicit `priorities[].tpu`
    bypasses NAP's omitted-TPU-key gate (`ResourceLimiter.GetMax` treats omitted
    keys as unconstrained) and is only blocked when `autoscaling.resourceLimits`
    explicitly caps that TPU type too low for the requested slice.
    """
    spec = cc.get("spec") or {}
    if (spec.get("autopilot") or {}).get("enabled") is True:
        return None
    if (spec.get("nodePoolAutoCreation") or {}).get("enabled") is not True:
        return None
    blocked_clauses: list[str] = []
    seen: set[tuple[str, str, int, bool, int]] = set()
    for priority in spec.get("priorities") or []:
        if not isinstance(priority, dict):
            continue
        tpu = priority.get("tpu")
        if not isinstance(tpu, dict):
            continue
        tpu_type = str(tpu.get("type") or "").strip()
        if not tpu_type or tpu_type not in nap_limits:
            continue
        limit = nap_limits[tpu_type]
        topology = str(tpu.get("topology") or "").strip()
        topo_chips = _parse_tpu_topology_chips(topology) if topology else None
        raw_count = _gce_int(tpu.get("count"))
        count = raw_count if (raw_count is not None and raw_count > 0) else 0
        required_chips = max(topo_chips or 0, count)
        is_multihost = _is_multihost_tpu_slice(tpu_type, topo_chips, count or None)
        if _tpu_nap_limit_covers(limit, required_chips, is_multihost=is_multihost):
            continue
        key = (tpu_type, topology, required_chips, is_multihost, limit)
        if key in seen:
            continue
        seen.add(key)
        topology_clause = f" (topology {topology})" if topology else ""
        if required_chips > 0:
            if is_multihost:
                requirement = f"multi-host slice of {required_chips} chips; NAP maximum must be > {required_chips}"
            else:
                req_plural = "" if required_chips == 1 else "s"
                requirement = f"{required_chips} chip{req_plural} required"
            blocked_clauses.append(
                TPU_CC_CAPPED_CLAUSE.format(
                    tpu_type=tpu_type,
                    topology_clause=topology_clause,
                    requirement=requirement,
                    limit=limit,
                )
            )
        else:
            blocked_clauses.append(
                TPU_CC_ZERO_CLAUSE.format(
                    tpu_type=tpu_type,
                    topology_clause=topology_clause,
                    limit=limit,
                )
            )
    if not blocked_clauses:
        return None
    name = (cc.get("metadata") or {}).get("name", "")
    return {
        "object": f"ComputeClass/{name}",
        "excerpt": f"{TPU_CC_EXCERPT_PREFIX}{EXCERPT_SEPARATOR.join(blocked_clauses)}",
    }


# --------------------------------------------------------------------------- #
# 3.10 reservation-mismatch-risk
# --------------------------------------------------------------------------- #


class ReservationShare(NamedTuple):
    """What `reservation_share` reads from one reservation."""

    # The v1 `shareSettings.shareType` as the API spells it, LOCAL when the
    # reservation carries no `shareSettings` or no `shareType`.
    share_type: str
    # The consumers of a SPECIFIC_PROJECTS share, one per `projectMap`
    # entry, each a project ID or an all-digit project number, sorted and
    # without repeats; empty for every other share type.
    consumers: tuple[str, ...]
    # The `projectMap` entries that named neither, and were dropped.
    rejected: int = 0


def reservation_share(reservation: object) -> ReservationShare | None:
    """The share type and the consumer projects of one reservation.

    `reservation` is one entry of `gcloud compute reservations list
    --format=json`, which reads the v1 API. The function makes no read of its
    own and changes nothing, so any collector can call it on an entry it
    already holds.

    - `share_type` is `shareSettings.shareType` as given: `LOCAL`,
      `SPECIFIC_PROJECTS`, `ORGANIZATION`, or another value the API adds. An
      absent `shareSettings`, or one with no `shareType`, is `LOCAL`.
    - `consumers` holds one project per `shareSettings.projectMap` entry:
      the entry's `projectId` if it is a project ID, else its key if that is
      one, else whichever of the two is an all-digit project number (in that
      order). The v1 reference says key and `projectId` are the same ID; this
      reads one of them, so an entry is never counted twice. Sorted, without
      repeats. A consumer that is all digits is a project number the caller
      has to resolve before comparing it with project IDs. Read only under
      `SPECIFIC_PROJECTS`, the one type the reference allows a `projectMap`
      for; an `ORGANIZATION` share names no consumers. The owner project is
      never among them: it always consumes its own reservation, and the API
      refuses it in the share list, so `projectMap` does not carry it.
    - `rejected` counts the entries in which neither the key nor `projectId`
      is a project ID (`PROJECT_ID_RE`) or number (`PROJECT_NUMBER_RE`).
      Their text is dropped, never returned.

    Returns None when the entry cannot be read: it is no JSON object, its
    `shareSettings` is no object, its `shareType` is no string, or a
    `SPECIFIC_PROJECTS` share's `projectMap` is present and no object. Only
    v1 fields are read: the beta `folderMap` and `projects` are ignored."""
    if not isinstance(reservation, dict):
        return None
    settings = reservation.get(SHARE_SETTINGS_FIELD)
    if settings is None:
        return ReservationShare(SHARE_TYPE_LOCAL, ())
    if not isinstance(settings, dict):
        return None
    share_type = settings.get(SHARE_TYPE_FIELD)
    if share_type is None:
        share_type = SHARE_TYPE_LOCAL
    if not isinstance(share_type, str):
        return None
    if share_type != SHARE_TYPE_SPECIFIC_PROJECTS:
        return ReservationShare(share_type, ())
    project_map = settings.get(SHARE_PROJECT_MAP_FIELD)
    if project_map is None:
        return ReservationShare(share_type, ())
    if not isinstance(project_map, dict):
        return None
    consumers: set[str] = set()
    rejected = 0
    for key, config in project_map.items():
        project_id = config.get(SHARE_PROJECT_ID_FIELD) if isinstance(config, dict) else None
        names = [name for name in (project_id, key) if isinstance(name, str)]
        chosen = next((n for n in names if PROJECT_ID_RE.fullmatch(n)), None) or next(
            (n for n in names if PROJECT_NUMBER_RE.fullmatch(n)), None
        )
        if chosen is None:
            rejected += 1
        else:
            consumers.add(chosen)
    return ReservationShare(share_type, tuple(sorted(consumers)), rejected)


class ScopeNumbers(NamedTuple):
    """The declared projects' numbers, as `ScopeNumberLookup` read them."""

    # `{project number: project ID}` for every declared project whose number
    # was read.
    by_number: dict[str, str]
    # Whether every declared project's number was read: only then is a number
    # that matches none of them outside the scope.
    complete: bool
    # `(project, why)` for each declared project whose number was asked for
    # and not read, and for each unread declared project, sorted.
    not_read: tuple[tuple[str, str], ...] = ()


class ScopeNumberLookup:
    """Reads the project numbers of the declared scope, each at most once a
    run, for every thread that asks. `projects` are read; `unread` are the
    declared projects the install could not read, whose numbers are not asked
    for and leave the answer incomplete.

    A call reads only until every number it is handed has matched, since an
    in-scope verdict needs only its match while an outside one needs every
    number; what it learns is kept for the next call. A read is not started
    when `SCOPE_NUMBER_READ_S` no longer fits before `deadline`. Each project
    has its own lock, so no lock is held across another project's read."""

    def __init__(self, projects: frozenset[str], unread: frozenset[str], run: RunFn, deadline: float | None = None) -> None:
        self.projects = sorted(projects - unread)
        self.unread = unread
        self.run = run
        self.deadline = deadline
        self.guard = threading.Lock()
        self.locks: dict[str, threading.Lock] = {}
        self.numbers: dict[str, str] = {}
        self.failures: dict[str, str] = {}

    def _read(self, project: str) -> None:
        with self.guard:
            lock = self.locks.setdefault(project, threading.Lock())
        with lock:
            if project in self.numbers or project in self.failures:
                return
            if self.deadline is not None and time.monotonic() + SCOPE_NUMBER_READ_S > self.deadline:
                self.failures[project] = NUMBER_READ_NO_TIME
                return
            result = self.run([*PROJECT_DESCRIBE_ARGV, project, "--format", PROJECT_NUMBER_FORMAT])
            number = result.stdout.strip()
            if result.rc == TIMEOUT_RC:
                self.failures[project] = NUMBER_READ_TIMED_OUT
            elif result.rc != 0:
                self.failures[project] = NUMBER_READ_FAILED.format(rc=result.rc)
            elif not PROJECT_NUMBER_RE.fullmatch(number):
                self.failures[project] = NUMBER_READ_NOT_A_NUMBER
            else:
                self.numbers[project] = number

    def __call__(self, wanted: frozenset[str] = frozenset()) -> ScopeNumbers:
        for project in self.projects:
            with self.guard:
                known = set(self.numbers.values())
            if wanted and wanted <= known:
                break
            self._read(project)
        with self.guard:
            by_number = {number: project for project, number in self.numbers.items()}
            complete = not self.unread and all(p in self.numbers for p in self.projects)
            not_read = sorted({**self.failures, **{p: NUMBER_READ_UNREAD for p in self.unread}}.items())
        return ScopeNumbers(by_number, complete, tuple(not_read))


def _needs_scope_numbers(reservation: dict, scope_projects: frozenset[str] | None) -> frozenset[str]:
    """The consumers named by number that the split of this reservation has
    to match; empty when there are none, or no split."""
    share = reservation_share(reservation)
    if scope_projects is None or share is None or share.share_type != SHARE_TYPE_SPECIFIC_PROJECTS:
        return frozenset()
    return frozenset(p for p in share.consumers if PROJECT_NUMBER_RE.fullmatch(p))


def shared_reservation_clause(reservation: dict, scope_projects: frozenset[str] | None, scope_numbers: ScopeNumbers | None = None) -> str | None:
    """The clause a flagged reservation's excerpt gains when it is shared, or
    None for a LOCAL one, an unknown share type, or `shareSettings` that
    `reservation_share` cannot read, so those excerpts stay as they were.

    `scope_projects` is the install's declared scope, or None when this run
    has none to compare with: then the consumers are listed unsplit.
    `scope_numbers` maps the declared projects' numbers to their IDs: a
    numeric consumer that matches one is in the scope under its ID, one that
    matches none is outside when the numbers are complete, and every other
    numeric consumer, or every one when `scope_numbers` is None, is listed as
    not compared."""
    share = reservation_share(reservation)
    if share is None:
        return None
    if share.share_type == SHARE_TYPE_ORGANIZATION:
        return SHARED_WITH_ORGANIZATION
    if share.share_type != SHARE_TYPE_SPECIFIC_PROJECTS:
        return None
    def named(projects: list[str]) -> str:
        return _named_with_rest(projects, SHARED_RESERVATION_CONSUMERS_NAMED_MAX) or SHARED_CONSUMERS_NONE

    if not share.consumers:
        clauses = [SHARED_WITH_NO_PROJECT]
    elif scope_projects is None:
        clauses = [SHARED_WITH_PROJECTS.format(count=len(share.consumers))]
        clauses.append(SHARED_CONSUMERS_UNSPLIT.format(projects=named(list(share.consumers))))
    else:
        known = scope_numbers.by_number if scope_numbers else {}
        complete = bool(scope_numbers and scope_numbers.complete)
        inside: list[str] = []
        outside: list[str] = []
        numbers: list[str] = []
        for p in share.consumers:
            if not PROJECT_NUMBER_RE.fullmatch(p):
                (inside if p in scope_projects else outside).append(p)
            elif p in known:
                inside.append(known[p])
            elif complete:
                outside.append(p)
            else:
                numbers.append(p)
        inside = sorted(set(inside))
        # Counted after the numbers resolve: one project listed by both its
        # number and its ID is one consumer, as the lists below show it.
        clauses = [SHARED_WITH_PROJECTS.format(count=len(inside) + len(outside) + len(numbers))]
        clauses.append(SHARED_CONSUMERS_IN_SCOPE.format(count=len(inside), projects=named(inside)))
        clauses.append(SHARED_CONSUMERS_OUT_OF_SCOPE.format(count=len(outside), projects=named(outside)))
        if numbers:
            clauses.append(SHARED_CONSUMERS_UNRESOLVED.format(count=len(numbers), projects=named(numbers)))
            if scope_numbers and scope_numbers.not_read:
                items = [NUMBER_READ_ITEM.format(project=p, reason=why) for p, why in scope_numbers.not_read]
                clauses.append(SHARED_NUMBERS_NOT_READ.format(projects=named(items)))
    if share.rejected:
        clauses.append(SHARED_CONSUMERS_REJECTED[share.rejected > 1].format(count=share.rejected))
    return EXCERPT_SEPARATOR.join(clauses)


def shared_reservation_consumer_side(owner: str, name: str, share: ReservationShare) -> str:
    """The consumer's side of a shared reservation (`SHARED_RESERVATION_CONSUMER_SIDE`):
    the reference a consumer project writes and the grant it needs, with one
    service-agent address per named consumer, at most
    `SHARED_RESERVATION_SERVICE_AGENTS_NAMED_MAX` and the rest counted. A consumer
    named by project ID, and any consumer of an ORGANIZATION share, gets the
    address with its number left for the reader to fill in."""
    if share.share_type == SHARE_TYPE_SPECIFIC_PROJECTS and share.consumers:
        agents = [
            SHARED_RESERVATION_SERVICE_AGENT.format(number=consumer)
            if PROJECT_NUMBER_RE.fullmatch(consumer)
            else SHARED_RESERVATION_SERVICE_AGENT_BY_ID.format(project=consumer)
            for consumer in share.consumers[:SHARED_RESERVATION_SERVICE_AGENTS_NAMED_MAX]
        ]
        extra = len(share.consumers) - SHARED_RESERVATION_SERVICE_AGENTS_NAMED_MAX
        if extra > 0:
            agents.append(SHARED_RESERVATION_SERVICE_AGENTS_MORE.format(count=extra))
        listed = ", ".join(agents)
    else:
        listed = SHARED_RESERVATION_SERVICE_AGENT_ANY
    return SHARED_RESERVATION_CONSUMER_SIDE.format(owner=owner, name=name, agents=listed)


def check_reservation(
    reservation: dict,
    scope_projects: frozenset[str] | None = None,
    scope_numbers: Callable[[frozenset[str]], ScopeNumbers] | None = None,
    owner: str | None = None,
) -> dict | None:
    """§3.10(c): a reservation at most half used with at least
    `RESERVATION_IDLE_MIN_INSTANCES` idle. A shared one's excerpt also names
    who may consume it (`shared_reservation_clause`), split against
    `scope_projects`, the install's declared scope, when the run has one.
    `scope_numbers` is called only for a flagged reservation with a numeric
    consumer to match; the hit then carries `NUMBERS_READ_KEY`. `owner` is
    the project whose `reservations list` holds it: when a project besides
    the owner may consume it, the excerpt carries the reference that
    project uses (`SHARED_RESERVATION_REFERENCE`) after the idle count, then
    the consumer's side (`shared_reservation_consumer_side`)."""
    specific = reservation.get("specificReservation") or {}
    # `inUseCount` defaults to 0 rather than to "unknown": proto3 JSON omits a
    # zero int64, so the reservation nothing is consuming -- the one §3.10(c)
    # most wants -- is exactly the one that arrives without the field.
    count = _gce_int(specific.get("count"))
    in_use = _gce_int(specific.get("inUseCount"), 0)
    if count is None or in_use is None or count == 0:
        return None
    ratio = in_use / count
    if ratio <= RESERVATION_IDLE_RATIO and (count - in_use) >= RESERVATION_IDLE_MIN_INSTANCES:
        # A reservation name is unique per zone, and every reservation is filed
        # under `project/<p>`, so the zone is what keeps two same-named ones
        # from deriving one finding id -- the `Quota/<region>:<metric>` shape.
        from fleet_waste import _location_of  # the cost stream's located objects use the same parser

        zone = _location_of(reservation)
        excerpt = f"inUseCount={in_use}/{count} ({ratio * 100:.0f}% used, {count - in_use} idle)"
        wanted = _needs_scope_numbers(reservation, scope_projects)
        numbers = scope_numbers(wanted) if scope_numbers and wanted else None
        share = reservation_share(reservation)
        consumed_elsewhere = share is not None and (
            share.share_type == SHARE_TYPE_ORGANIZATION or (share.share_type == SHARE_TYPE_SPECIFIC_PROJECTS and bool(share.consumers or share.rejected))
        )
        if owner and consumed_elsewhere:
            excerpt += EXCERPT_SEPARATOR + SHARED_RESERVATION_REFERENCE.format(owner=owner, name=reservation.get("name", ""))
            excerpt += EXCERPT_SEPARATOR + shared_reservation_consumer_side(owner, reservation.get("name", ""), share)
        shared = shared_reservation_clause(reservation, scope_projects, numbers)
        if shared:
            excerpt += EXCERPT_SEPARATOR + shared
        hit = {
            "object": f"Reservation/{zone}:{reservation.get('name', '')}",
            "excerpt": excerpt,
            "severity": "major",
        }
        if numbers is not None:
            hit[NUMBERS_READ_KEY] = True
        return hit
    return None


def check_reservation_affinity(cc: dict) -> dict | None:
    priorities = (cc.get("spec") or {}).get("priorities") or []
    for p in priorities:
        affinity = ((p.get("reservations") or {}).get("affinity") or "")
        if affinity in BYPASSING_RESERVATION_AFFINITIES:
            return {
                "object": f"ComputeClass/{cc['metadata']['name']}",
                "excerpt": f"reservations.affinity={affinity!r} bypasses this ComputeClass's priority chain",
                "severity": "critical",
            }
    return None


def reservations_argv(project: str) -> list[str]:
    return ["gcloud", "compute", "reservations", "list", "--project", project, "--format", "json"]


def reserved_pool(pool: dict, project: str) -> dict | None:
    """The zones, the `(owner project, name)` reservations and the instance
    groups of a production node pool that consumes only named reservations
    (§3.10(d)); None for every other pool. Run inside `collect_cluster`, so a
    value it cannot read costs that cluster and not the fleet."""
    config = pool.get("config") or {}
    affinity = config.get("reservationAffinity") or {}
    if affinity.get("consumeReservationType") != POOL_SPECIFIC_RESERVATION:
        return None
    zones, values = pool.get("locations") or [], affinity.get("values") or []
    if not zones or not values:
        return None
    # §3.10 does not flag non-production.
    if is_non_production(pool.get("name", ""), {**(config.get("resourceLabels") or {}), **(config.get("labels") or {})}):
        return None
    return {
        "pool": pool.get("name", ""),
        "zones": sorted(zones),
        "reservations": sorted(reservation_owner(value, project) for value in values),
        # By name, as the autoscaler's `reservation.not.found` entries are
        # compared. A value that is no string names no group.
        RESERVED_POOL_GROUPS_KEY: sorted(url.rsplit("/", 1)[-1] for url in pool.get("instanceGroupUrls") or [] if isinstance(url, str)),
    }


def reservation_owner(value: str, project: str) -> tuple[str, str]:
    """`(owner project, reservation name)` of one affinity value. A bare name
    is a reservation of the cluster's own project; a shared reservation is
    named `projects/<owner>/reservations/<name>`. Either form can carry more
    segments (`<name>/reservationBlocks/<block>`, a full URL), which name a
    part of the same reservation. A path with no project
    (`zones/<zone>/reservations/<name>`) is a reservation of the cluster's own
    project."""
    parts = value.split("/")
    if RESERVATION_NAME_SEGMENT not in parts[:-1]:
        return project, parts[0]
    name = parts[parts.index(RESERVATION_NAME_SEGMENT) + 1]
    if RESERVATION_OWNER_SEGMENT in parts[:-1]:
        return parts[parts.index(RESERVATION_OWNER_SEGMENT) + 1], name
    return project, name


def reservation_zones(reservations: list[dict]) -> dict[str, list[str]]:
    """`{reservation name: its zones}` over one project's `reservations list`.
    Every reservation counts, non-production too: a pool that names one is
    not missing it."""
    from fleet_waste import _location_of  # as `check_reservation` reads the zone

    zones: dict[str, list[str]] = {}
    for reservation in reservations:
        zones.setdefault(reservation.get("name", ""), []).append(_location_of(reservation))
    return zones


def file_reserved_pools(entry: dict, zones_by_project: dict[str, dict[str, list[str]]], swept: frozenset[str]) -> None:
    """§3.10(d) for one cluster entry: a node pool that consumes only named
    reservations, none of which exists in any of the pool's zones.

    Run by `collect_fleet` after the cluster reads and the project reads, since
    each holds one half. `zones_by_project` has the projects whose reservations
    were read; `swept` has every project of the run.

    It also removes the entry's §3.11 candidate for
    `scale.up.error.reservation.not.found` when each instance group that the
    autoscaler named is of a pool filed here."""
    slug = "reservation-mismatch-risk"
    unread: list[str] = []
    outside: list[str] = []
    filed_groups: set[str] = set()
    for reserved in entry.pop(RESERVED_POOLS_KEY, []):
        found = [(owner, name, zones_by_project.get(owner, {}).get(name, [])) for owner, name in reserved["reservations"]]
        if any(set(zones) & set(reserved["zones"]) for _, _, zones in found):
            # One zone that holds a named reservation is enough to add a node.
            continue
        owners = sorted({owner for owner, _, _ in found})
        unread_owners = [owner for owner in owners if owner in swept and owner not in zones_by_project]
        outside_owners = [owner for owner in owners if owner not in swept]
        if unread_owners:
            unread.append(f"{reserved['pool']} (project {', '.join(unread_owners)})")
        elif outside_owners:
            outside.append(f"{reserved['pool']} (project {', '.join(outside_owners)})")
        else:
            where = RESERVATION_EXCERPT_JOINER.join(_reservation_found(owner, name, zones) for owner, name, zones in found)
            entry["candidates"].append(
                _emit(
                    slug,
                    {
                        "object": f"NodePool/{reserved['pool']}",
                        "severity": MISSING_RESERVATION_SEVERITY,
                        "excerpt": f"reservationAffinity={POOL_SPECIFIC_RESERVATION}, pool zones {', '.join(reserved['zones'])}; {where}",
                        "impact": MISSING_RESERVATION_IMPACT,
                        "needs_triage": RESERVED_POOL_TRIAGE,
                        # Both reads: the pool's affinity and zones, then the
                        # reservations of each owner project.
                        "command": "; ".join([reserved["command"], *(shlex.join(reservations_argv(owner)) for owner in owners)]),
                    },
                )
            )
            filed_groups.update(reserved.get(RESERVED_POOL_GROUPS_KEY, []))
    sign_groups = entry.pop(RESERVATION_SIGN_GROUPS_KEY, None)
    if sign_groups and set(sign_groups) <= filed_groups:
        # One fault, one finding: each group that the autoscaler named is of a
        # pool filed above, and that finding's impact names the autoscaler's
        # id. The log read stays recorded as run.
        sign = (AUTOSCALER_CHECK, f"{SCALE_UP_ERROR_KIND}/{AUTOSCALER_RESERVATION_NOT_FOUND}")
        entry["candidates"] = [c for c in entry["candidates"] if (c["check"], c["object"]) != sign]
    _record_uncompared_reservations(entry, slug, unread, outside, RESERVED_POOLS_SUBJECT, RESERVED_POOLS_NOUN)


def _reservation_found(owner: str, name: str, zones: list[str], compared: str = "") -> str:
    """Where one named reservation was found, for the excerpt of the two
    reservation comparisons. `compared` names the zones of the comparison when
    they are not in the excerpt already."""
    where = RESERVATION_FOUND_ONLY_IN.format(zones=RESERVATION_ZONE_JOINER.join(sorted(zones))) if zones else RESERVATION_FOUND_IN_NO_ZONE
    return RESERVATION_FOUND_EXCERPT.format(name=name, compared=compared, where=where, owner=owner)


def _record_uncompared_reservations(entry: dict, slug: str, unread: list[str], outside: list[str], subject: str, noun: str) -> None:
    """What the two reservation comparisons could not judge, on the entry: the
    users of a reservation whose owner project was not read in this run
    (`unread`), or is not a project of this run (`outside`)."""
    limitations: list[str] = []
    if unread:
        # Unevaluated, as a failed read is everywhere else here: the check
        # recorded as run would publish these as compared and clean.
        reason = f"{subject}, and the reservations of its owner project were not read in this run: {', '.join(unread)}"
        unevaluated = entry.get("checks_unevaluated", [])
        earlier = next((e for e in unevaluated if e["check"] == slug), None)
        if earlier:
            earlier["reason"] = f"{earlier['reason']}; {reason}"
        else:
            entry["checks_unevaluated"] = sorted([*unevaluated, {"check": slug, "reason": reason}], key=lambda e: e["check"])
        entry["commands"] = [c for c in entry["commands"] if c["check"] != slug]
        limitations.append(f"{slug} could not be judged: {reason}")
    if outside:
        limitations.append(
            f"{slug} did not compare these {noun} with the reservation they name, because its "
            f"owner project is not a project ID of this run: {', '.join(outside)}"
        )
    if limitations:
        entry["limitations"] = "; ".join([*filter(None, [entry.get("limitations")]), *limitations])


def reserved_class_rules(cc: dict, project: str, cluster_zones: list[str] | tuple[str, ...] = ()) -> list[dict]:
    """The priority rules of a ComputeClass that consume only named
    reservations (§3.10(b)): for each, its 1-based place and its reservations.
    A reservation is `(owner project, name, zones, whose zones)`. A
    reservation with no `project` is one of the cluster's own project. A name
    is read as `reservation_owner` reads the value of a node pool.

    The zones are those in which the rule can use the reservation. In order:
    the `zones` of the reservation's own `specific[]` item, as
    `_priority_zones` reads them; the rule's `location.zones`;
    `cluster_zones`, the zones in which the cluster makes nodes for the class.
    With none of the three, the zones are empty and each zone counts.

    An item whose `name` or `project` is not text is not a reservation, and a
    `zones` value that is not a list of text gives no zone: such a value must
    not stop the fleet step."""
    rules = []
    for place, priority in enumerate((cc.get("spec") or {}).get("priorities") or [], start=1):
        reservations = priority.get("reservations") if isinstance(priority, dict) else None
        if not isinstance(reservations, dict) or reservations.get("affinity") != SPECIFIC_RESERVATION_AFFINITY:
            continue
        location = priority.get("location")
        rule_zones = _zone_names(location.get("zones")) if isinstance(location, dict) else []
        named = []
        for item in reservations.get("specific") or []:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"]:
                continue
            if not isinstance(item.get("project") or project, str):
                continue
            homes = (
                (_zone_names(item.get("zones")), CLASS_ZONES_OF_RESERVATION),
                (rule_zones, CLASS_ZONES_OF_RULE),
                (sorted(cluster_zones), CLASS_ZONES_OF_CLUSTER),
            )
            zones, zones_of = next((home for home in homes if home[0]), ([], ""))
            named.append((*reservation_owner(item["name"], item.get("project") or project), zones, zones_of))
        if named:
            rules.append({"class": cc["metadata"]["name"], "rule": place, "reservations": sorted(named)})
    return rules


def _zone_names(value: object) -> list[str]:
    """`value`, sorted, when it is a list of zone names; else no zone."""
    return sorted(value) if isinstance(value, list) and all(isinstance(zone, str) for zone in value) else []


def file_reserved_classes(entry: dict, zones_by_project: dict[str, dict[str, list[str]]], swept: frozenset[str]) -> None:
    """§3.10(b) for one cluster entry, where GKE's status does not name the
    reservation: a ComputeClass rule that consumes only named reservations,
    none of which exists in a zone in which the rule can use it. Each named
    reservation has its own zones, as `reserved_class_rules` gives them. With
    no zone known for a reservation, one zone that holds it is enough.

    Run by `collect_fleet` beside `file_reserved_pools`, with the same two
    halves. One finding for a class, with each such rule in its excerpt. A
    class that has a candidate of the affinity form (§3.10(a)) keeps one
    candidate: `class_reservation_hit` joins the two."""
    slug = RESERVATION_MISMATCH_RISK
    unread: list[str] = []
    outside: list[str] = []
    missing: dict[str, list[tuple[str, list[str], str]]] = {}
    for reserved in entry.pop(RESERVED_CLASSES_KEY, []):
        found = [(owner, name, zones, zones_of, zones_by_project.get(owner, {}).get(name, [])) for owner, name, zones, zones_of in reserved["reservations"]]
        if any(held and (not zones or set(held) & set(zones)) for _, _, zones, _, held in found):
            continue
        owners = sorted({owner for owner, _, _, _, _ in found})
        unread_owners = [owner for owner in owners if owner in swept and owner not in zones_by_project]
        outside_owners = [owner for owner in owners if owner not in swept]
        target = f"ComputeClass/{reserved['class']}"
        if unread_owners:
            unread.append(f"{target} (project {', '.join(unread_owners)})")
        elif outside_owners:
            outside.append(f"{target} (project {', '.join(outside_owners)})")
        else:
            where = RESERVATION_EXCERPT_JOINER.join(
                _reservation_found(
                    owner,
                    name,
                    held,
                    CLASS_COMPARED_ZONES_EXCERPT.format(zones_of=zones_of, zones=RESERVATION_ZONE_JOINER.join(zones)) if zones else "",
                )
                for owner, name, zones, zones_of, held in found
            )
            excerpt = CLASS_RULE_EXCERPT.format(rule=reserved["rule"], affinity=SPECIFIC_RESERVATION_AFFINITY, found=where)
            missing.setdefault(reserved["class"], []).append((excerpt, owners, reserved["command"]))
    for name, rules in missing.items():
        owners = sorted({owner for _, rule_owners, _ in rules for owner in rule_owners})
        hit = {
            "object": f"ComputeClass/{name}",
            "severity": MISSING_RESERVATION_SEVERITY,
            "excerpt": RESERVATION_EXCERPT_JOINER.join(excerpt for excerpt, _, _ in rules),
            "impact": CLASS_RESERVATION_MISSING_IMPACT,
            "needs_triage": RESERVED_CLASS_TRIAGE,
            # Both reads: the classes, then the reservations of each owner project.
            "command": RESERVATION_COMMAND_JOINER.join([rules[0][2], *(shlex.join(reservations_argv(owner)) for owner in owners)]),
        }
        # The cluster step filed the affinity form of this class, if it has one.
        earlier = next((c for c in entry["candidates"] if c["check"] == slug and c["object"] == hit["object"]), None)
        if earlier:
            entry["candidates"][entry["candidates"].index(earlier)] = _emit(slug, class_reservation_hit(earlier, hit))
        else:
            entry["candidates"].append(_emit(slug, hit))
    _record_uncompared_reservations(entry, slug, unread, outside, RESERVED_CLASSES_SUBJECT, RESERVED_CLASSES_NOUN)


# --------------------------------------------------------------------------- #
# 3.7 quota-exhaustion-risk
# --------------------------------------------------------------------------- #


def pool_families_by_region(clusters: Sequence[dict]) -> dict[str, set[str]]:
    """The machine families with a Service Usage per-family CPU bucket
    (`PER_FAMILY_CPU_QUOTA_FAMILIES`) among the node pools each region's
    clusters listed at discovery. A cluster whose listing carried no
    `nodePools` adds nothing."""
    by_region: dict[str, set[str]] = {}
    for cluster in clusters:
        pools = cluster.get(LISTED_NODE_POOLS_KEY)
        region = region_of(str(cluster.get(CLUSTER_LOCATION_FIELD) or ""))
        if not isinstance(pools, list) or not region:
            continue
        for pool in pools:
            config = pool.get(POOL_CONFIG_FIELD) if isinstance(pool, dict) else None
            machine_type = config.get(POOL_MACHINE_TYPE_FIELD) if isinstance(config, dict) else None
            family = _pool_family(machine_type) if isinstance(machine_type, str) else ""
            if family in PER_FAMILY_CPU_QUOTA_FAMILIES:
                by_region.setdefault(region, set()).add(family)
    return by_region


def unmeasured_family_quotas(quotas: Sequence[dict], families: set[str]) -> list[str]:
    """The families, upper case and sorted, whose `<FAMILY>_CPUS` metric a
    region's `regions describe` quotas do not list."""
    listed = {str(q.get(REGION_QUOTA_METRIC_KEY) or "") for q in quotas if isinstance(q, dict)}
    return sorted(f.upper() for f in families if f"{f.upper()}{FAMILY_CPU_QUOTA_SUFFIX}" not in listed)


def check_quota(quota: dict, region: str) -> dict | None:
    metric = str(quota.get("metric") or "")
    if not _CAPACITY_QUOTA_RE.search(metric) or metric.startswith(_COMMITMENT_QUOTA_PREFIX):
        return None
    limit, usage = quota.get("limit"), quota.get("usage", 0)
    if not isinstance(limit, (int, float)) or not isinstance(usage, (int, float)):
        return None
    if not limit:
        return None
    ratio = usage / limit
    if ratio >= QUOTA_EXHAUSTION_RATIO:
        # The region is in the object because the same metric is a separate
        # quota in every region, and without it two regions' `CPUS` shared one
        # finding id.
        return {"object": f"Quota/{region}:{metric}", "excerpt": f"{region}: {metric}: {usage}/{limit} ({ratio * 100:.0f}%)"}
    return None


# --------------------------------------------------------------------------- #
# §3.7 DR regional machine-family availability & quota parity pre-check
# --------------------------------------------------------------------------- #


def _dr_cluster_metadata(cluster: dict) -> dict[str, str]:
    """Normalized string metadata across a cluster's labels and annotations."""
    merged: dict[str, str] = {}
    for source_key in DR_CLUSTER_METADATA_FIELDS:
        raw = cluster.get(source_key)
        if not isinstance(raw, dict):
            continue
        for key, value in raw.items():
            if value is None:
                continue
            text = str(value).strip()
            if text:
                merged[str(key).strip().lower()] = text
    return merged


def _dr_cluster_excluded(cluster: dict) -> bool:
    """Whether a primary cluster is non-production or carries the S4 opt-out label."""
    meta = _dr_cluster_metadata(cluster)
    if meta.get(OPT_OUT_LABEL.lower()) == OPT_OUT_VALUE:
        return True
    return is_non_production(str(cluster.get("name") or ""), meta)


def _dr_meta_value(metadata_map: dict[str, str], keys: Sequence[str]) -> str:
    """First non-empty value for any bare or prefixed DR metadata key."""
    for key in keys:
        if key in metadata_map:
            return metadata_map[key]
        for prefix in DR_ANNOTATION_PREFIXES:
            prefixed = f"{prefix}{key}"
            if prefixed in metadata_map:
                return metadata_map[prefixed]
    return ""


def _dr_machine_type_vcpus(machine_type: str) -> int | None:
    """vCPU count for a GCE machine type, covering standard, custom, and GPU shapes."""
    return machine_type_vcpus(machine_type)


def _dr_is_custom_machine_type(machine_type: str) -> bool:
    normalized = (machine_type or "").strip().lower()
    return normalized.startswith(DR_CUSTOM_TYPE_MARKER) or DR_CUSTOM_SUBSTRING_MARKER in normalized


def _dr_pool_accelerators(pool: dict) -> list[tuple[str, int]]:
    """Attached `(accelerator_type, count_per_node)` pairs for a node pool."""
    config = pool.get("config") or {}
    found: list[tuple[str, int]] = []
    for accel in config.get("accelerators") or []:
        if not isinstance(accel, dict):
            continue
        accel_type = str(accel.get("acceleratorType") or "").strip().lower()
        count = _gce_int(accel.get("acceleratorCount"), 0) or 0
        if accel_type and count > 0:
            found.append((accel_type, count))
    if found:
        return found
    machine_type = str(config.get("machineType") or "").strip().lower()
    implied = DR_IMPLIED_ACCELERATORS.get(machine_type)
    return [implied] if implied else []


def _dr_pool_node_count(pool: dict, live_node_counts: dict[str, int] | None = None) -> int:
    """Current node count for a node pool: authoritative live counts first, then pool count fields."""
    pool_name = str(pool.get("name") or "")
    if live_node_counts is not None:
        return max(0, int(live_node_counts.get(pool_name, 0)))
    for field in DR_POOL_NODE_COUNT_FIELDS:
        if field in pool and pool.get(field) is not None:
            parsed = _gce_int(pool.get(field))
            if parsed is not None and parsed >= 0:
                return parsed
    return DR_DEFAULT_UNSPECIFIED_NODE_COUNT


def _dr_zone_name(raw_zone: object) -> str:
    text = str(raw_zone or "").strip()
    return text.rsplit("/", 1)[-1] if "/" in text else text


def _dr_offered_shapes(
    dr_machine_types: Sequence[dict], dr_region: str
) -> tuple[set[str], set[str], dict[str, int]]:
    """`(offered_machine_types, offered_families, guest_cpus_by_type)` in `dr_region`."""
    region_prefix = f"{dr_region.strip().lower()}-"
    offered_types: set[str] = set()
    offered_families: set[str] = set()
    guest_cpus_by_type: dict[str, int] = {}
    for entry in dr_machine_types:
        if not isinstance(entry, dict):
            continue
        deprecated_state = str((entry.get("deprecated") or {}).get("state") or "").strip().upper()
        if deprecated_state in DR_DEPRECATED_UNAVAILABLE_STATES:
            continue
        name = str(entry.get("name") or "").strip().lower()
        if not name:
            continue
        zone = _dr_zone_name(entry.get("zone")).lower()
        if zone and not zone.startswith(region_prefix):
            continue
        offered_types.add(name)
        family = _pool_family(name)
        if family:
            offered_families.add(family)
        guest_cpus = _gce_int(entry.get("guestCpus"))
        if guest_cpus is not None and guest_cpus > 0:
            guest_cpus_by_type[name] = guest_cpus
    return offered_types, offered_families, guest_cpus_by_type


def _dr_quota_index(dr_quotas: Sequence[dict]) -> dict[str, tuple[float, float, float]]:
    """`{metric: (limit, usage, headroom)}` for finite numeric quotas in a region describe."""
    indexed = index_region_quotas(list(dr_quotas))
    return {
        metric.upper(): (limit, usage, max(0.0, limit - usage))
        for metric, (limit, usage) in indexed.items()
    }


def _dr_select_alternatives(
    family: str,
    offered_families: set[str],
    *,
    machine_types_readable: bool = True,
) -> list[str]:
    """Candidate alternative machine families actually offered in the DR region."""
    candidates = DR_MACHINE_FAMILY_ALTERNATIVES.get(family.lower(), ())
    if not candidates:
        return []
    if machine_types_readable:
        return [alt for alt in candidates if alt in offered_families]
    return list(candidates)


def parse_knowledge_dr_pairs(knowledge_dir: Path | str | None) -> list[dict]:
    """Read explicit primary/DR cluster pairings from `knowledge/` Markdown frontmatter.

    Accepts a `dr_pairs` (or `primary_dr_pairs`) list of mappings in YAML
    frontmatter, or a top-level `primary_cluster` with `dr_region`/`dr_cluster`.
    Missing directories or malformed notes are skipped without failing the run.
    """
    if not knowledge_dir:
        return []
    root = Path(knowledge_dir)
    if not root.is_dir():
        return []
    try:
        import yaml  # noqa: PLC0415 -- optional; matches audit_report.py/collect.py
    except ImportError:
        log(f"knowledge DR pairs skipped: PyYAML is not installed while reading {root}")
        return []
    from audit_report import split_frontmatter  # noqa: PLC0415

    pairs: list[dict] = []
    for note_path in sorted(root.rglob(DR_KNOWLEDGE_GLOB)):
        try:
            frontmatter = split_frontmatter(note_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        if not frontmatter:
            continue
        try:
            loaded = yaml.safe_load(frontmatter)
        except Exception:  # noqa: BLE001 -- malformed note must not abort the audit
            continue
        if not isinstance(loaded, dict):
            continue
        raw_items: list[dict] = []
        for list_key in DR_KNOWLEDGE_PAIR_KEYS:
            value = loaded.get(list_key)
            if isinstance(value, list):
                raw_items.extend(item for item in value if isinstance(item, dict))
        if not raw_items and loaded.get("primary_cluster") and (loaded.get("dr_region") or loaded.get("dr_cluster")):
            raw_items.append(loaded)
        for item in raw_items:
            primary_cluster = str(item.get("primary_cluster") or "").strip()
            primary_region = str(item.get("primary_region") or "").strip()
            dr_cluster = str(item.get("dr_cluster") or "").strip()
            dr_region = str(item.get("dr_region") or "").strip()
            project = str(item.get("project") or item.get("primary_project") or "").strip()
            dr_project = str(item.get("dr_project") or project).strip()
            if not (primary_cluster or primary_region) or not (dr_cluster or dr_region):
                continue
            pairs.append(
                {
                    "primary_cluster": primary_cluster,
                    "primary_region": primary_region,
                    "dr_cluster": dr_cluster,
                    "dr_region": dr_region,
                    "project": project,
                    "dr_project": dr_project,
                    "source": str(note_path),
                }
            )
    return pairs


def _dr_cluster_region(cluster: dict) -> str:
    return region_of(str(cluster.get("region") or cluster.get("location") or "")).strip()


def _dr_cluster_is_secondary(cluster: dict) -> bool:
    """Whether a cluster's DR role label marks it as a standby/DR target rather than a primary."""
    return _dr_meta_value(_dr_cluster_metadata(cluster), DR_ROLE_LABEL_KEYS).lower() in DR_SECONDARY_ROLE_VALUES


def _dr_cluster_match(cluster: dict, name: str, project: str = "") -> bool:
    if not name:
        return False
    cluster_name = str(cluster.get("name") or "")
    cluster_project = str(cluster.get("project") or "")
    qualified = target_name(cluster_project, str(cluster.get("location") or ""), cluster_name)
    if "/" in name:
        return name == qualified
    if project and cluster_project and cluster_project != project:
        return False
    return name == cluster_name


def resolve_dr_pairs(
    clusters: Sequence[dict],
    *,
    dr_region: str | None = None,
    primary_region: str | None = None,
    knowledge_pairs: Sequence[dict] = (),
) -> list[dict]:
    """Resolve primary-cluster to DR-region evaluation pairs.

    Explicit cluster-to-cluster pairings are resolved before region-only rules
    so standby DR cluster node counts are never dropped by deduplication.
    Deduplicated by `(primary_project, primary_cluster, primary_location, dr_project, dr_region)`:
    1. Cluster-to-cluster metadata (`dr-cluster`, `primary-cluster`, `dr-role` + `dr-pair`)
       and `knowledge/` entries naming `dr_cluster`.
    2. Region-only rules: cluster metadata `dr-region`, `knowledge/` entries with `dr_region`,
       and CLI `--dr-region` (optionally filtered by `--primary-region`).
    """
    cluster_list = [c for c in clusters if isinstance(c, dict) and c.get("name")]
    resolved: list[dict] = []
    index_by_key: dict[tuple[str, str, str, str, str], int] = {}

    def add_pair(
        primary: dict,
        target_region: str,
        *,
        dr_cluster: dict | None = None,
        dr_project: str = "",
        source: str,
    ) -> None:
        if _dr_cluster_excluded(primary):
            return
        p_region = _dr_cluster_region(primary)
        t_region = region_of(target_region).strip()
        if not p_region or not t_region or p_region == t_region:
            return
        if primary_region and p_region != region_of(primary_region).strip():
            return
        p_project = str(primary.get("project") or "")
        p_location = str(primary.get("location") or p_region)
        t_project = (
            str(dr_cluster.get("project") or "")
            if dr_cluster is not None
            else (dr_project or p_project)
        )
        key = (p_project, str(primary.get("name") or ""), p_location, t_project, t_region)
        if key in index_by_key:
            existing = resolved[index_by_key[key]]
            if existing["dr_cluster"] is None and dr_cluster is not None:
                existing["dr_cluster"] = dr_cluster
            return
        index_by_key[key] = len(resolved)
        resolved.append(
            {
                "primary_cluster": primary,
                "primary_region": p_region,
                "dr_region": t_region,
                "dr_project": t_project,
                "dr_cluster": dr_cluster,
                "source": source,
            }
        )

    # 1. Explicit cluster-to-cluster metadata (`dr-cluster`, `primary-cluster`, `dr-role` + `dr-pair`).
    grouped_primaries: dict[tuple[str, str], list[dict]] = {}
    grouped_secondaries: dict[tuple[str, str], list[dict]] = {}
    region_only_clusters: list[tuple[dict, str]] = []
    for cluster in cluster_list:
        meta = _dr_cluster_metadata(cluster)
        cluster_project = str(cluster.get("project") or "")
        target_cluster_name = _dr_meta_value(meta, DR_TARGET_CLUSTER_LABEL_KEYS)
        if target_cluster_name:
            for candidate in cluster_list:
                if _dr_cluster_match(candidate, target_cluster_name, cluster_project):
                    add_pair(
                        cluster,
                        _dr_cluster_region(candidate),
                        dr_cluster=candidate,
                        source=DR_SOURCE_CLUSTER_METADATA,
                    )
        primary_cluster_name = _dr_meta_value(meta, DR_PRIMARY_CLUSTER_LABEL_KEYS)
        if primary_cluster_name:
            for candidate in cluster_list:
                if _dr_cluster_match(candidate, primary_cluster_name, cluster_project):
                    add_pair(
                        candidate,
                        _dr_cluster_region(cluster),
                        dr_cluster=cluster,
                        source=DR_SOURCE_CLUSTER_METADATA,
                    )
        pair_group = _dr_meta_value(meta, DR_PAIR_LABEL_KEYS)
        role = _dr_meta_value(meta, DR_ROLE_LABEL_KEYS).lower()
        if pair_group:
            pair_key = (cluster_project, pair_group)
            if role in DR_PRIMARY_ROLE_VALUES:
                grouped_primaries.setdefault(pair_key, []).append(cluster)
            elif role in DR_SECONDARY_ROLE_VALUES:
                grouped_secondaries.setdefault(pair_key, []).append(cluster)
        target_region = _dr_meta_value(meta, DR_TARGET_REGION_LABEL_KEYS)
        if target_region:
            region_only_clusters.append((cluster, target_region))
    for pair_key in sorted(grouped_primaries):
        _, pair_group = pair_key
        for primary in grouped_primaries[pair_key]:
            for secondary in grouped_secondaries.get(pair_key, []):
                add_pair(
                    primary,
                    _dr_cluster_region(secondary),
                    dr_cluster=secondary,
                    source=f"{DR_SOURCE_CLUSTER_PAIR_PREFIX}{pair_group}",
                )

    # 2. `knowledge/` declared-intent metadata (cluster-to-cluster entries before region-only).
    knowledge_region_only: list[tuple[dict, dict]] = []
    for decl in knowledge_pairs:
        primaries = [
            c
            for c in cluster_list
            if (
                (_dr_cluster_match(c, decl.get("primary_cluster", ""), decl.get("project", "")))
                if decl.get("primary_cluster")
                else (
                    _dr_cluster_region(c) == region_of(decl.get("primary_region", "")).strip()
                    and not _dr_cluster_is_secondary(c)
                    and (not decl.get("project") or str(c.get("project") or "") == decl.get("project"))
                )
            )
        ]
        for primary in primaries:
            decl_dr_project = decl.get("dr_project") or str(primary.get("project") or "")
            decl_dr_region = region_of(decl.get("dr_region", "")).strip() if decl.get("dr_region") else ""
            dr_matches = [
                c
                for c in cluster_list
                if decl.get("dr_cluster")
                and _dr_cluster_match(c, decl["dr_cluster"], decl_dr_project)
                and (not decl_dr_region or _dr_cluster_region(c) == decl_dr_region)
            ]
            if dr_matches:
                for secondary in dr_matches:
                    add_pair(
                        primary,
                        decl_dr_region or _dr_cluster_region(secondary),
                        dr_cluster=secondary,
                        dr_project=decl.get("dr_project") or str(secondary.get("project") or ""),
                        source=f"{DR_SOURCE_KNOWLEDGE_PREFIX}{decl.get('source', '')}",
                    )
            elif decl.get("dr_region"):
                knowledge_region_only.append((primary, decl))

    # 3. Region-only cluster metadata, `knowledge/` region declarations, and CLI `--dr-region`.
    for cluster, target_region in region_only_clusters:
        add_pair(cluster, target_region, source=DR_SOURCE_CLUSTER_METADATA)

    for primary, decl in knowledge_region_only:
        add_pair(
            primary,
            decl["dr_region"],
            dr_project=decl.get("dr_project") or str(primary.get("project") or ""),
            source=f"{DR_SOURCE_KNOWLEDGE_PREFIX}{decl.get('source', '')}",
        )

    if dr_region:
        target_dr = region_of(dr_region).strip()
        for cluster in cluster_list:
            if _dr_cluster_region(cluster) == target_dr or _dr_cluster_is_secondary(cluster):
                continue
            add_pair(
                cluster,
                target_dr,
                dr_cluster=None,
                source=DR_SOURCE_CLI,
            )

    return resolved


def _dr_pool_excluded(pool: dict) -> bool:
    """Whether a node pool is non-production or carries the S4 opt-out label."""
    pool_name = str(pool.get("name") or "")
    config = pool.get("config") or {}
    pool_labels = {**(config.get("resourceLabels") or {}), **(config.get("labels") or {})}
    return pool_labels.get(OPT_OUT_LABEL) == OPT_OUT_VALUE or is_non_production(pool_name, pool_labels)


def _dr_pool_shape_key(pool: dict) -> tuple[str, tuple[tuple[str, int], ...], bool]:
    """Key a node pool by `(machine_type, sorted_accelerators, preemptible)` so
    CPU-only or Spot/preemptible standby nodes cannot cancel out attached-GPU
    or on-demand failover demand."""
    config = pool.get("config") or {}
    machine_type = str(config.get("machineType") or "").strip().lower()
    preemptible = bool(config.get("spot")) or bool(config.get("preemptible"))
    return machine_type, tuple(sorted(_dr_pool_accelerators(pool))), preemptible


def _dr_existing_shape_nodes(
    dr_cluster: dict | None,
    dr_live_node_counts: dict[str, int] | None = None,
) -> dict[tuple[str, tuple[tuple[str, int], ...], bool], int]:
    """Existing production DR node counts keyed by `(machine_type, sorted_accelerators, preemptible)`."""
    counts: dict[tuple[str, tuple[tuple[str, int], ...], bool], int] = {}
    if not isinstance(dr_cluster, dict):
        return counts
    for pool in dr_cluster.get("node_pools") or dr_cluster.get("nodePools") or []:
        if not isinstance(pool, dict) or _dr_pool_excluded(pool):
            continue
        shape_key = _dr_pool_shape_key(pool)
        if not shape_key[0]:
            continue
        counts[shape_key] = counts.get(shape_key, 0) + _dr_pool_node_count(pool, dr_live_node_counts)
    return counts


def _dr_format_number(value: float) -> str:
    return format_quota_number(value)


def check_dr_region_capacity_gap(
    primary_cluster: dict,
    dr_region: str,
    dr_machine_types: Sequence[dict],
    dr_quotas: Sequence[dict],
    *,
    dr_cluster: dict | None = None,
    live_node_counts: dict[str, int] | None = None,
    dr_live_node_counts: dict[str, int] | None = None,
    machine_types_readable: bool = True,
    quotas_readable: bool = True,
    unevaluated_out: list[dict] | None = None,
    notes_out: list[str] | None = None,
) -> list[dict]:
    """Compare a primary cluster's production node pools against a DR region.

    Flags any production pool whose machine family, shape, or accelerator
    cannot be supplied in `dr_region` at the primary's current node count,
    attributing the cause (`capacity`, `quota`, or `capacity,quota`). When an
    alternative machine family is suggested, attaches all five compatibility
    checks and staging-test guidance. Matching regions or regions that cover
    availability and regional quota headroom produce zero findings.

    When `unevaluated_out` is provided, attached accelerators whose regional
    GPU quota metric is absent from `dr_quotas` (on an offered shape) are
    recorded there instead of silently passing. When `notes_out` is provided,
    a pool on an offered shape whose family's CPU limit is a Service Usage
    per-family bucket `dr_quotas` lists no metric for
    (`collector_run.cpu_family_quota_unmeasured`) is named there, so the
    region does not read as matching on a quota nobody measured.
    """
    if _dr_cluster_excluded(primary_cluster):
        return []
    primary_region = _dr_cluster_region(primary_cluster)
    target_region = region_of(dr_region).strip()
    if not target_region or primary_region == target_region:
        return []

    primary_name = str(primary_cluster.get("name") or "")
    primary_project = str(primary_cluster.get("project") or "")
    dr_cluster_name = str(dr_cluster.get("name") or "") if isinstance(dr_cluster, dict) else ""
    pools = primary_cluster.get("node_pools") or primary_cluster.get("nodePools") or []
    if not pools:
        return []

    offered_types, offered_families, guest_cpus_by_type = (
        _dr_offered_shapes(dr_machine_types, target_region)
        if machine_types_readable
        else (set(), set(), {})
    )
    quotas = _dr_quota_index(dr_quotas) if quotas_readable else {}
    quota_limits = {metric: (vals[0], vals[1]) for metric, vals in quotas.items()}
    dr_existing_by_type = _dr_existing_shape_nodes(dr_cluster, dr_live_node_counts)
    # Track consumed existing DR nodes so multiple primary pools sharing one
    # machine type do not double-count the same standby DR nodes.
    dr_remaining_by_type = dict(dr_existing_by_type)

    findings: list[dict] = []
    # Aggregate regional quota demand across all production pools of the primary
    # cluster so multiple pools that each fit alone (or partially breach) still
    # surface their combined failover demand against regional headroom.
    aggregate_demand: dict[str, float] = {}
    aggregate_pools: dict[str, list[str]] = {}
    flagged_metrics_by_pool: set[str] = set()

    ordered_pools = sorted(
        (p for p in pools if isinstance(p, dict)),
        key=lambda p: (
            str(p.get("name") or ""),
            str((p.get("config") or {}).get("machineType") or ""),
        ),
    )

    for pool in ordered_pools:
        if _dr_pool_excluded(pool):
            continue
        pool_name = str(pool.get("name") or "")
        config = pool.get("config") or {}
        machine_type = str(config.get("machineType") or "").strip().lower()
        if not machine_type:
            continue
        primary_nodes = _dr_pool_node_count(pool, live_node_counts)
        if primary_nodes <= 0:
            continue

        family = _pool_family(machine_type)
        vcpus_per_node = _dr_machine_type_vcpus(machine_type)
        if vcpus_per_node is None:
            vcpus_per_node = guest_cpus_by_type.get(machine_type)
        accelerators = _dr_pool_accelerators(pool)
        shape_key = _dr_pool_shape_key(pool)
        dr_existing = min(primary_nodes, dr_remaining_by_type.get(shape_key, 0))
        dr_remaining_by_type[shape_key] = max(0, dr_remaining_by_type.get(shape_key, 0) - dr_existing)
        additional_nodes = max(0, primary_nodes - dr_existing)
        vcpus_needed = additional_nodes * vcpus_per_node if vcpus_per_node is not None else None
        accelerators_needed = {
            accel_type: additional_nodes * count for accel_type, count in accelerators if additional_nodes * count > 0
        }

        capacity_reasons: list[str] = []
        if machine_types_readable:
            if _dr_is_custom_machine_type(machine_type):
                if family not in offered_families:
                    capacity_reasons.append(
                        f"machine family {family} (for {machine_type}) is not offered in {target_region}"
                    )
            elif machine_type not in offered_types:
                if family not in offered_families:
                    capacity_reasons.append(
                        f"machine family {family} ({machine_type}) is not offered in {target_region}"
                    )
                else:
                    capacity_reasons.append(
                        f"machine type {machine_type} is not offered in {target_region}"
                    )

        quota_shortfalls: list[dict] = []
        preemptible = bool(config.get("spot")) or bool(config.get("preemptible"))
        if quotas_readable and additional_nodes > 0:
            if vcpus_needed is not None and vcpus_needed > 0:
                cpu_metric = select_cpu_quota_metric(
                    family, quota_limits, preemptible=preemptible
                )
                if cpu_metric and cpu_metric in quotas:
                    aggregate_demand[cpu_metric] = aggregate_demand.get(cpu_metric, 0.0) + vcpus_needed
                    aggregate_pools.setdefault(cpu_metric, []).append(pool_name)
                    limit, usage, headroom = quotas[cpu_metric]
                    if headroom < vcpus_needed:
                        quota_shortfalls.append(
                            {
                                "metric": cpu_metric,
                                "limit": limit,
                                "usage": usage,
                                "headroom": headroom,
                                "needed": float(vcpus_needed),
                            }
                        )
                        flagged_metrics_by_pool.add(cpu_metric)
                elif (
                    notes_out is not None
                    and not capacity_reasons
                    and cpu_family_quota_unmeasured(family, quota_limits, preemptible=preemptible)
                ):
                    notes_out.append(
                        DR_FAMILY_QUOTA_UNMEASURED_NOTE.format(
                            pool=pool_name,
                            machine_type=machine_type,
                            region=target_region,
                            metrics=f"{family.upper()}{FAMILY_CPU_QUOTA_SUFFIX}",
                        )
                    )
            for accel_type, gpu_needed in sorted(accelerators_needed.items()):
                base_gpu_metric = DR_ACCELERATOR_QUOTA_METRICS.get(accel_type)
                gpu_metric = (
                    select_quota_metric(
                        base_gpu_metric, quota_limits, preemptible=preemptible
                    )
                    if base_gpu_metric
                    else None
                )
                if gpu_metric and gpu_metric in quotas:
                    aggregate_demand[gpu_metric] = aggregate_demand.get(gpu_metric, 0.0) + gpu_needed
                    aggregate_pools.setdefault(gpu_metric, []).append(pool_name)
                    limit, usage, headroom = quotas[gpu_metric]
                    if headroom < gpu_needed:
                        quota_shortfalls.append(
                            {
                                "metric": gpu_metric,
                                "limit": limit,
                                "usage": usage,
                                "headroom": headroom,
                                "needed": float(gpu_needed),
                            }
                        )
                        flagged_metrics_by_pool.add(gpu_metric)
                elif unevaluated_out is not None and not capacity_reasons:
                    reason = (
                        f"NodePool/{pool_name} ({machine_type}) requests accelerator {accel_type} "
                        f"({gpu_needed} needed), and regional quota metric {base_gpu_metric or 'unknown'} "
                        f"was not present in {target_region} quotas; attachable accelerator "
                        f"availability and quota headroom could not be verified"
                    )
                    unevaluated_out.append(
                        {
                            "primary_cluster": primary_name,
                            "dr_region": target_region,
                            "node_pool": pool_name,
                            "reason": reason,
                        }
                    )

        if not capacity_reasons and not quota_shortfalls:
            continue

        if capacity_reasons and quota_shortfalls:
            cause = DR_CAUSE_CAPACITY_AND_QUOTA
        elif capacity_reasons:
            cause = DR_CAUSE_CAPACITY
        else:
            cause = DR_CAUSE_QUOTA

        zero_headroom = any(s["headroom"] <= 0 or s["limit"] <= 0 for s in quota_shortfalls)
        severity = DR_SEVERITY_CRITICAL if (capacity_reasons or zero_headroom) else DR_SEVERITY_MAJOR
        alternatives = _dr_select_alternatives(
            family, offered_families, machine_types_readable=machine_types_readable
        )
        staging_advice = (
            DR_STAGING_TEST_ADVICE
            if (alternatives or capacity_reasons)
            else DR_QUOTA_STAGING_ADVICE
        )

        detail_parts: list[str] = list(capacity_reasons)
        for sf in quota_shortfalls:
            detail_parts.append(
                f"{sf['metric']} headroom {_dr_format_number(sf['headroom'])} "
                f"(usage {_dr_format_number(sf['usage'])}/{_dr_format_number(sf['limit'])}) "
                f"< needed {_dr_format_number(sf['needed'])}"
            )
        next_steps: list[str] = []
        if quota_shortfalls:
            metrics = ", ".join(sf["metric"] for sf in quota_shortfalls)
            next_steps.append(
                f"Request a regional quota increase in {target_region} for {metrics} before any DR failover scale-up."
            )
        if alternatives:
            alt_text = ", ".join(alternatives)
            next_steps.append(
                f"Evaluate alternative ComputeClass fallback families ({alt_text}) in {target_region} "
                f"only after verifying all five workload compatibility checks and completing a staging test."
            )
        next_steps.append(staging_advice)

        findings.append(
            {
                "check": DR_PARITY_CHECK_NAME,
                "object": f"NodePool/{pool_name}",
                "severity": severity,
                "cause": cause,
                "primary_cluster": primary_name,
                "primary_project": primary_project,
                "primary_region": primary_region,
                "dr_region": target_region,
                "dr_cluster": dr_cluster_name,
                "node_pool": pool_name,
                "machine_type": machine_type,
                "machine_family": family,
                "primary_node_count": primary_nodes,
                "dr_existing_node_count": dr_existing,
                "additional_nodes_needed": additional_nodes,
                "vcpus_needed": vcpus_needed,
                "accelerators_needed": accelerators_needed,
                "quota_shortfalls": quota_shortfalls,
                "recommended_alternatives": alternatives,
                "compatibility_checks": list(DR_COMPATIBILITY_CHECKS),
                "staging_test": staging_advice,
                "excerpt": (
                    f"{primary_name} ({primary_region}) -> {target_region}: "
                    f"NodePool/{pool_name} ({machine_type}, {primary_nodes} nodes, "
                    f"+{additional_nodes} needed in DR) failed DR parity [{cause}]: "
                    f"{'; '.join(detail_parts)}"
                ),
                "next_steps": next_steps,
            }
        )

    # Aggregate regional quota check across multiple production pools when their
    # combined failover demand exceeds DR headroom.
    if quotas_readable:
        for metric in sorted(aggregate_demand):
            if metric not in quotas:
                continue
            pools_list = sorted(aggregate_pools.get(metric, []))
            needed = aggregate_demand[metric]
            limit, usage, headroom = quotas[metric]
            if headroom >= needed:
                continue
            if len(pools_list) <= 1 and metric in flagged_metrics_by_pool:
                continue
            severity = DR_SEVERITY_CRITICAL if (headroom <= 0 or limit <= 0) else DR_SEVERITY_MAJOR
            findings.append(
                {
                    "check": DR_PARITY_CHECK_NAME,
                    "object": f"Quota/{target_region}:{metric}",
                    "severity": severity,
                    "cause": DR_CAUSE_QUOTA,
                    "primary_cluster": primary_name,
                    "primary_project": primary_project,
                    "primary_region": primary_region,
                    "dr_region": target_region,
                    "dr_cluster": dr_cluster_name,
                    "node_pool": ", ".join(pools_list),
                    "machine_type": "",
                    "machine_family": "",
                    "primary_node_count": 0,
                    "dr_existing_node_count": 0,
                    "additional_nodes_needed": 0,
                    "vcpus_needed": int(needed) if metric.endswith(DR_CPUS_QUOTA_METRIC) else None,
                    "accelerators_needed": {metric: int(needed)} if metric.endswith(DR_GPUS_QUOTA_SUFFIX) else {},
                    "quota_shortfalls": [
                        {
                            "metric": metric,
                            "limit": limit,
                            "usage": usage,
                            "headroom": headroom,
                            "needed": float(needed),
                        }
                    ],
                    "recommended_alternatives": [],
                    "compatibility_checks": list(DR_COMPATIBILITY_CHECKS),
                    "staging_test": DR_QUOTA_STAGING_ADVICE,
                    "excerpt": (
                        f"{primary_name} ({primary_region}) -> {target_region}: "
                        f"combined primary pools ({', '.join(pools_list)}) failed DR parity [{DR_CAUSE_QUOTA}]: "
                        f"{metric} headroom {_dr_format_number(headroom)} "
                        f"(usage {_dr_format_number(usage)}/{_dr_format_number(limit)}) "
                        f"< combined needed {_dr_format_number(needed)}"
                    ),
                    "next_steps": [
                        f"Request a regional quota increase in {target_region} for {metric} to cover combined failover demand.",
                        DR_QUOTA_STAGING_ADVICE,
                    ],
                }
            )

    return findings


def _dr_machine_types_argv(project: str, dr_region: str) -> list[str]:
    return [
        *DR_MACHINE_TYPES_ARGV,
        "--project",
        project,
        "--filter",
        DR_MACHINE_TYPE_ZONE_FILTER_FMT.format(region=dr_region),
        "--format",
        DR_MACHINE_TYPES_FORMAT,
    ]


def _dr_regions_describe_argv(project: str, dr_region: str) -> list[str]:
    return region_quotas_argv(project, dr_region)


def collect_dr_region_parity(
    *,
    clusters: Sequence[dict] = (),
    dr_region: str | None = None,
    primary_region: str | None = None,
    knowledge_dir: Path | str | None = None,
    knowledge_pairs: Sequence[dict] | None = None,
    fixture_file: Path | str | None = None,
    run: RunFn = default_run,
    deadline: float | None = None,
    swept_projects: frozenset[str] | None = None,
) -> dict:
    """Evaluate DR regional machine-family availability and quota parity.

    Supports both offline deterministic fixtures (`fixture_file`, zero live
    gcloud calls) and live read-only evaluation via `gcloud compute
    machine-types list` and `gcloud compute regions describe`. Read failures
    and deadline expirations record an unevaluated limitation rather than
    emitting a false positive. A pool whose family's quota the region read
    cannot show is named in `notes`, not `limitations`.
    """
    findings: list[dict] = []
    unevaluated: list[dict] = []
    limitations: list[str] = []
    notes: list[str] = []
    pairs_evaluated: list[dict] = []
    commands_run: list[str] = []

    if fixture_file is not None:
        raw = json.loads(Path(fixture_file).read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("DR parity fixture must contain a JSON object")
        raw_pairs = raw.get("pairs")
        if not isinstance(raw_pairs, list):
            raw_pairs = [raw]
        for pair in raw_pairs:
            if not isinstance(pair, dict):
                continue
            primary = pair.get("primary_cluster") or {}
            secondary = pair.get("dr_cluster")
            target_region = str(
                pair.get("dr_region")
                or (_dr_cluster_region(secondary) if isinstance(secondary, dict) else "")
                or dr_region
                or ""
            ).strip()
            if not isinstance(primary, dict) or not target_region:
                continue
            if primary_region and _dr_cluster_region(primary) != region_of(primary_region).strip():
                continue
            mt_list = pair.get("dr_machine_types")
            q_list = pair.get("dr_quotas")
            if isinstance(q_list, dict):
                q_list = q_list.get(QUOTAS_FIELD)
            mt_ok = isinstance(mt_list, list)
            q_ok = isinstance(q_list, list)
            if not mt_ok:
                reason = f"DR machine-type availability for {target_region} was omitted from fixture {fixture_file}"
                unevaluated.append({"primary_cluster": str(primary.get("name") or ""), "dr_region": target_region, "reason": reason})
                limitations.append(reason)
            if not q_ok:
                reason = f"DR regional quota for {target_region} was omitted from fixture {fixture_file}"
                unevaluated.append({"primary_cluster": str(primary.get("name") or ""), "dr_region": target_region, "reason": reason})
                limitations.append(reason)
            pair_unevaluated: list[dict] = []
            pair_findings = check_dr_region_capacity_gap(
                primary,
                target_region,
                mt_list if mt_ok else [],
                q_list if q_ok else [],
                dr_cluster=secondary if isinstance(secondary, dict) else None,
                live_node_counts=pair.get("live_node_counts"),
                dr_live_node_counts=pair.get("dr_live_node_counts"),
                machine_types_readable=mt_ok,
                quotas_readable=q_ok,
                unevaluated_out=pair_unevaluated,
                notes_out=notes,
            )
            unevaluated.extend(pair_unevaluated)
            limitations.extend(entry["reason"] for entry in pair_unevaluated)
            findings.extend(pair_findings)
            pairs_evaluated.append(
                {
                    "primary_cluster": str(primary.get("name") or ""),
                    "primary_region": _dr_cluster_region(primary),
                    "dr_region": target_region,
                    "dr_cluster": str(secondary.get("name") or "") if isinstance(secondary, dict) else "",
                    "source": f"{DR_SOURCE_FIXTURE_PREFIX}{fixture_file}",
                    "findings_count": len(pair_findings),
                }
            )
        return {
            "check": DR_PARITY_CHECK_NAME,
            "note": DR_QUOTA_CAPACITY_SEPARATION_NOTE,
            "pairs_evaluated": pairs_evaluated,
            "findings": findings,
            "unevaluated": unevaluated,
            "limitations": limitations,
            NOTES_KEY: notes,
            "commands": commands_run,
        }

    resolved_knowledge = (
        list(knowledge_pairs) if knowledge_pairs is not None else parse_knowledge_dr_pairs(knowledge_dir)
    )
    pairs = resolve_dr_pairs(
        clusters,
        dr_region=dr_region,
        primary_region=primary_region,
        knowledge_pairs=resolved_knowledge,
    )
    mt_cache: dict[tuple[str, str], tuple[bool, list[dict], str]] = {}
    quota_cache: dict[tuple[str, str], tuple[bool, list[dict], str]] = {}

    for pair in pairs:
        primary = pair["primary_cluster"]
        secondary = pair.get("dr_cluster")
        target_region = pair["dr_region"]
        dr_project = pair["dr_project"] or str(primary.get("project") or "")
        primary_name = str(primary.get("name") or "")
        cache_key = (dr_project, target_region)

        primary_pools = primary.get("node_pools") or primary.get("nodePools") or []
        primary_outcome = str(primary.get("outcome") or "")
        if primary.get("autopilot") and not primary_pools:
            reason = (
                f"DR regional parity for Autopilot primary cluster {primary_name} -> {target_region} "
                f"could not be evaluated: Autopilot clusters expose no user node pools to compare"
            )
            unevaluated.append({"primary_cluster": primary_name, "dr_region": target_region, "reason": reason})
            limitations.append(reason)
            continue
        if not primary.get("autopilot") and (
            primary.get("pools_readable") is False
            or (primary_outcome and primary_outcome != COLLECTED_OUTCOME)
        ):
            detail = str(primary.get("error") or primary_outcome or "node pools were not read")
            reason = (
                f"DR regional parity for primary cluster {primary_name} -> {target_region} "
                f"could not be evaluated: primary node pools were unreadable ({detail})"
            )
            unevaluated.append({"primary_cluster": primary_name, "dr_region": target_region, "reason": reason})
            limitations.append(reason)
            continue

        scope_error = declared_scope.override_error(dr_project) if dr_project else None
        if scope_error or (swept_projects is not None and dr_project and dr_project not in swept_projects):
            detail = scope_error or f"DR project {dr_project!r} is outside this run's project scope"
            reason = (
                f"DR regional parity for {primary_name} -> {target_region} (project {dr_project}) "
                f"was not evaluated: {detail}"
            )
            unevaluated.append({"primary_cluster": primary_name, "dr_region": target_region, "reason": reason})
            limitations.append(reason)
            continue

        if isinstance(secondary, dict):
            sec_outcome = str(secondary.get("outcome") or "")
            if secondary.get("pools_readable") is False or (sec_outcome and sec_outcome != COLLECTED_OUTCOME):
                sec_name = str(secondary.get("name") or "")
                detail = str(secondary.get("error") or sec_outcome or "node pools were not read")
                limitations.append(
                    f"DR standby cluster {sec_name} ({target_region}) was unreadable ({detail}); "
                    f"existing standby nodes were not credited against {primary_name}'s failover demand"
                )
                secondary = None

        if deadline is not None and not _before(deadline) and (cache_key not in mt_cache or cache_key not in quota_cache):
            reason = (
                f"DR regional parity for {primary_name} -> {target_region} (project {dr_project}) "
                f"was skipped because the collector deadline expired before reading DR metadata"
            )
            unevaluated.append({"primary_cluster": primary_name, "dr_region": target_region, "reason": reason})
            limitations.append(reason)
            continue

        if cache_key not in mt_cache:
            mt_argv = _dr_machine_types_argv(dr_project, target_region)
            mt_cmd = shlex.join(mt_argv)
            commands_run.append(mt_cmd)
            parsed_mt, mt_res = run_and_gate(mt_argv, run=run)
            if (
                mt_res.rc == 0
                and isinstance(parsed_mt, list)
                and parsed_mt
                and all(isinstance(x, dict) for x in parsed_mt)
            ):
                mt_cache[cache_key] = (True, parsed_mt, "")
            elif mt_res.rc == 0 and isinstance(parsed_mt, list) and not parsed_mt:
                stderr_excerpt = mt_res.stderr.strip()[:STDERR_EXCERPT_CHARS]
                if not stderr_excerpt or stderr_excerpt == DR_EMPTY_LIST_STDERR:
                    detail = "no machine types returned"
                else:
                    detail = f"no machine types returned ({stderr_excerpt})"
                mt_cache[cache_key] = (False, [], f"`{mt_cmd}` failed (rc={mt_res.rc}): {detail}")
            else:
                detail = mt_res.stderr.strip()[:STDERR_EXCERPT_CHARS] or "unparseable machine-types list"
                mt_cache[cache_key] = (False, [], f"`{mt_cmd}` failed (rc={mt_res.rc}): {detail}")

        if cache_key not in quota_cache:
            if deadline is not None and not _before(deadline):
                reason = (
                    f"DR regional quota for {target_region} (project {dr_project}) "
                    f"was skipped because the collector deadline expired"
                )
                quota_cache[cache_key] = (False, [], reason)
            else:
                q_argv = _dr_regions_describe_argv(dr_project, target_region)
                q_cmd = shlex.join(q_argv)
                commands_run.append(q_cmd)
                parsed_q, q_res = run_and_gate(q_argv, run=run)
                if q_res.rc == 0 and isinstance(parsed_q, dict) and isinstance(parsed_q.get(QUOTAS_FIELD), list):
                    quota_cache[cache_key] = (True, parsed_q[QUOTAS_FIELD], "")
                else:
                    detail = q_res.stderr.strip()[:STDERR_EXCERPT_CHARS] or f"returned no {QUOTAS_FIELD} list"
                    quota_cache[cache_key] = (False, [], f"`{q_cmd}` failed (rc={q_res.rc}): {detail}")

        mt_ok, mt_list, mt_err = mt_cache[cache_key]
        q_ok, q_list, q_err = quota_cache[cache_key]
        if not mt_ok:
            reason = f"DR machine-type availability for {target_region} (project {dr_project}) could not be evaluated: {mt_err}"
            unevaluated.append({"primary_cluster": primary_name, "dr_region": target_region, "reason": reason})
            limitations.append(reason)
        if not q_ok:
            reason = f"DR regional quota for {target_region} (project {dr_project}) could not be evaluated: {q_err}"
            unevaluated.append({"primary_cluster": primary_name, "dr_region": target_region, "reason": reason})
            limitations.append(reason)

        pair_unevaluated = []
        pair_findings = check_dr_region_capacity_gap(
            primary,
            target_region,
            mt_list,
            q_list,
            dr_cluster=secondary,
            live_node_counts=primary.get("live_node_counts"),
            dr_live_node_counts=secondary.get("live_node_counts") if isinstance(secondary, dict) else None,
            machine_types_readable=mt_ok,
            quotas_readable=q_ok,
            unevaluated_out=pair_unevaluated,
            notes_out=notes,
        )
        unevaluated.extend(pair_unevaluated)
        limitations.extend(entry["reason"] for entry in pair_unevaluated)
        findings.extend(pair_findings)
        pairs_evaluated.append(
            {
                "primary_cluster": primary_name,
                "primary_region": pair["primary_region"],
                "dr_region": target_region,
                "dr_cluster": str(secondary.get("name") or "") if isinstance(secondary, dict) else "",
                "source": pair["source"],
                "findings_count": len(pair_findings),
            }
        )

    return {
        "check": DR_PARITY_CHECK_NAME,
        "note": DR_QUOTA_CAPACITY_SEPARATION_NOTE,
        "pairs_evaluated": pairs_evaluated,
        "findings": findings,
        "unevaluated": unevaluated,
        "limitations": limitations,
        NOTES_KEY: notes,
        "commands": commands_run,
    }


# --------------------------------------------------------------------------- #
# §3.8 Spot capacity advice, §3.11 autoscaler visibility
# --------------------------------------------------------------------------- #


def autoscaler_message_ids(entries: object) -> dict[str, dict]:
    """§3.11's stockout message ids out of a `cluster-autoscaler-visibility` read.

    Both schemas, keyed by id, each carrying how many entries named it, the
    window it spanned, and whatever `parameters` the autoscaler attached — for
    `scale.up.error.out.of.resources` that is the instance group it could not
    grow, which is the one thing a reader needs to act on.
    """
    found: dict[str, dict] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        payload = entry.get("jsonPayload") or {}
        errors = [
            result.get("errorMsg") or {}
            for result in ((payload.get("resultInfo") or {}).get("results") or [])
            if isinstance(result, dict)
        ]
        no_scale_up = (payload.get("noDecisionStatus") or {}).get("noScaleUp") or {}
        for group in no_scale_up.get("unhandledPodGroups") or []:
            if isinstance(group, dict):
                errors += [
                    reason
                    for reason in (group.get("napFailureReasons") or [])
                    if isinstance(reason, dict)
                ]
        stamp = str(entry.get("timestamp") or "")
        for err in errors:
            message_id = err.get("messageId")
            if message_id not in AUTOSCALER_STOCKOUT_MESSAGE_IDS:
                continue
            slot = found.setdefault(
                message_id, {"count": 0, "parameters": [], "first_seen": "", "last_seen": ""}
            )
            slot["count"] += 1
            for param in err.get("parameters") or []:
                if str(param) not in slot["parameters"]:
                    slot["parameters"].append(str(param))
            if stamp:
                slot["first_seen"] = min(slot["first_seen"] or stamp, stamp)
                slot["last_seen"] = max(slot["last_seen"], stamp)
    return found


def check_autoscaler_out_of_resources(
    message_ids: dict[str, dict], class_backed_groups: frozenset[str] = frozenset()
) -> list[dict]:
    """One finding per distinct message id, not per log entry, and the id is
    the object: §3.11's remediation branches on it, and two ids on one cluster
    under one `Cluster/<name>` object shared a finding id.

    A cluster wedged against a regional stockout emits the same id every
    autoscaler tick, and the SOP's remediation branches on the id rather than
    on the occurrence — three hundred findings saying `out.of.resources` are
    one problem written three hundred times.

    `class_backed_groups` names the instance groups of node pools labelled
    with a ComputeClass the cluster has. An `out.of.resources` finding is
    marked `NEW_COMPUTE_CLASS_TRIAGE` unless every group it names is one of
    them: the fix is then a new class, not an edit to one, and a finding
    naming no group, or one this cannot place, is marked too, since the
    create case is the one the sweep must not open unattended.

    A `reservation.not.found` finding carries its own impact sentence and is
    marked `RESERVED_POOL_TRIAGE`, class-backed or not. Its excerpt names each
    instance group and not only the first: the id can cover two node pools,
    and §3.10(d) can file one of them and leave this finding for the other.
    """
    hits = []
    for message_id in sorted(message_ids):
        seen = message_ids[message_id]
        where = (
            seen["parameters"][0].rsplit("/", 1)[-1]
            if seen["parameters"]
            else "no instance group named"
        )
        # The window comes from the entries themselves rather than from
        # `AUTOSCALER_FRESHNESS`: this function does not issue the read and
        # cannot know what window it asked for, and a hardcoded "over the last
        # 24h" beside timestamps that say otherwise is worse than no claim.
        window = (
            f", {seen['first_seen'][:TIMESTAMP_TO_SECONDS_CHARS]} .. {seen['last_seen'][:TIMESTAMP_TO_SECONDS_CHARS]}"
            if seen["first_seen"]
            else ""
        )
        also = ""
        if message_id == AUTOSCALER_RESERVATION_NOT_FOUND:
            more = sorted({param.rsplit("/", 1)[-1] for param in seen["parameters"][1:]} - {where})
            shown = more[:RESERVATION_SIGN_MORE_GROUPS_SHOWN]
            if shown:
                rest = len(more) - len(shown)
                also = f"; also affected: {', '.join(shown)}{f' and {rest} more' if rest else ''}"
        hit = {
            "object": f"{SCALE_UP_ERROR_KIND}/{message_id}",
            "excerpt": (
                f"{message_id}, {seen['count']} occurrence"
                f"{'' if seen['count'] == 1 else 's'} in the autoscaler "
                f"visibility log{window}; first affected: {where}{also}"
            ),
        }
        class_backed = bool(seen["parameters"]) and all(
            param.rsplit("/", 1)[-1] in class_backed_groups for param in seen["parameters"]
        )
        if message_id == AUTOSCALER_OUT_OF_RESOURCES and not class_backed:
            hit["needs_triage"] = NEW_COMPUTE_CLASS_TRIAGE
        if message_id == AUTOSCALER_RESERVATION_NOT_FOUND:
            # As §3.10(d): each fix creates billed capacity or replaces the
            # node pool, so the sweep opens no pull request for it.
            hit["impact"] = RESERVATION_NOT_FOUND_IMPACT
            hit["needs_triage"] = RESERVED_POOL_TRIAGE
        hits.append(hit)
    return hits


# A Compute Engine machine type name (e2-standard-4, n2-custom-4-8192,
# a3-highgpu-8g): lowercase letters, digits and hyphens, a letter first.
MACHINE_TYPE_RE = re.compile(r"[a-z][a-z0-9-]{0,62}")


def spot_shapes(compute_classes: list[dict], node_pools: list[dict]) -> dict[str, dict]:
    """The concrete Spot machine types this cluster asks for, and who asks.

    `capacity-history` takes one `--machine-type` and nothing coarser, so a
    priority naming only `machineFamily` has no shape to query — those are
    counted here and reported as unmeasured rather than dropped.

    `families` is what §3.8's "without alternative family fallbacks" tests,
    kept per owner: a single-family node pool is not excused because some
    other ComputeClass asking for the same shape spans two families. A node
    pool has no fallback chain at all, so it carries 1 by construction: when
    its shape runs out, nothing else is tried.

    Owners §2 calls non-production are left out, since §3.8 does not flag
    them.
    """
    shapes: dict[str, dict] = {}

    def add(machine_type: str, owner: str, families: int) -> None:
        slot = shapes.setdefault(machine_type, {"owners": [], "families": {}})
        if owner not in slot["owners"]:
            slot["owners"].append(owner)
        slot["families"][owner] = max(slot["families"].get(owner, 0), families)

    for cc in compute_classes:
        meta = cc.get("metadata") or {}
        if is_non_production(meta.get("name", ""), meta.get("labels")):
            continue
        priorities = (cc.get("spec") or {}).get("priorities") or []
        families = len({_priority_family(p) for p in priorities if _priority_family(p)})
        owner = f"ComputeClass/{meta.get('name', '')}"
        for priority in priorities:
            if _priority_is_spot(priority) and priority.get("machineType"):
                add(str(priority["machineType"]), owner, families)
    for pool in node_pools:
        config = pool.get("config") or {}
        if is_non_production(pool.get("name", ""), {**(config.get("resourceLabels") or {}), **(config.get("labels") or {})}):
            continue
        if config.get("spot") and config.get("machineType"):
            add(str(config["machineType"]), f"NodePool/{pool.get('name', '')}", 1)
    return shapes


def spot_without_a_shape(
    compute_classes: list[dict], node_pools: list[dict], *, brokered: bool
) -> tuple[list[str], list[str], list[str]]:
    """Spot requests `capacity-history` cannot be asked about, split by why.

    `(unqueryable, unpinned, inert)`, and the split is the whole point. A
    priority naming a machine family but no machine type is a real gap: the
    shape exists, the API takes one `--machine-type` and has no way to be asked
    about a family. A priority pinning *neither* has no shape to be scarce,
    because every family is available to it; §3.8's "without alternative family
    fallbacks" cannot be true of it by construction.

    `brokered` is whether GKE places this cluster's capacity — Autopilot, or
    Standard with node auto-provisioning on — and so whether a shape-free Spot
    priority stands behind every scheduling decision or merely sits there
    unselected. It exists because the third bucket was for a long time folded
    into the second, on the belief that a pod-family Spot priority meant
    `autopilot-spot` and that `autopilot-spot` meant an Autopilot cluster. GKE
    pre-installs those classes on Standard clusters too, so on 2026-09-05 ten of
    this fleet's sixteen clusters published "Every Spot request on this cluster
    leaves the machine shape entirely to GKE" — about clusters that make no Spot
    request at all and hold no Spot node pool. The honest sentence, that nothing
    here asks for Spot, was the branch it displaced.

    It is not whether a node could be created: a ComputeClass carrying its own
    `nodePoolAutoCreation.enabled: true` provisions independently of the
    cluster-level flag, and the first attempt at this fix asserted otherwise in
    published prose. See the `inert` branch below for what the fleet did to
    disprove it.

    `unqueryable` belongs in `limitations` and the other two in
    `checks_not_applicable`, saying different things; reporting all three as
    "this cluster does not use Spot" was wrong about each.

    Owners §2 calls non-production are left out, as `spot_shapes` leaves them
    out: §3.8 does not flag them, so a gap in measuring them is no gap.
    """
    unqueryable, unpinned, inert = [], [], []
    for cc in compute_classes:
        meta = cc.get("metadata") or {}
        if is_non_production(meta.get("name", ""), meta.get("labels")):
            continue
        name = meta.get("name", "")
        for priority in (cc.get("spec") or {}).get("priorities") or []:
            if not _priority_is_spot(priority) or priority.get("machineType"):
                continue
            family = _priority_family(priority)
            if family:
                bucket, label = unqueryable, f"{name}:{family}"
            else:
                bucket = unpinned if brokered else inert
                label = f"ComputeClass/{name}"
            if label not in bucket:
                bucket.append(label)
    for pool in node_pools:
        config = pool.get("config") or {}
        if is_non_production(pool.get("name", ""), {**(config.get("resourceLabels") or {}), **(config.get("labels") or {})}):
            continue
        if config.get("spot") and not config.get("machineType"):
            unqueryable.append(f"NodePool/{pool.get('name', '')}")
    return unqueryable, unpinned, inert


def mean_preemption_rate(advice: object) -> tuple[float | None, int]:
    """The mean daily preemption rate and how many intervals it averages.

    The mean rather than the maximum, deliberately. §3.8 is about a shape being
    a bad bet, and one 60% afternoon inside a month of 5% is a zonal incident
    that already resolved — flagging on the peak turns every shape in the fleet
    critical after any bad day.
    """
    history = (advice or {}).get("preemptionHistory") or [] if isinstance(advice, dict) else []
    rates = [
        float(entry["preemptionRate"])
        for entry in history
        if isinstance(entry, dict) and isinstance(entry.get("preemptionRate"), (int, float))
    ]
    if not rates:
        return None, 0
    return sum(rates) / len(rates), len(rates)


def spot_list_price(advice: object) -> str:
    """The most recent list price, as a display string, or `""`.

    `units` is absent below one currency unit and `nanos` is absent above a
    whole one, so both halves are read. Context for the excerpt only — no
    check branches on it.
    """
    history = (advice or {}).get("priceHistory") or [] if isinstance(advice, dict) else []
    prices = [entry for entry in history if isinstance(entry, dict) and entry.get("listPrice")]
    if not prices:
        return ""
    price = prices[-1]["listPrice"]
    amount = float(price.get("units") or 0) + float(price.get("nanos") or 0) / NANOS_PER_UNIT
    return f"{amount:.4f} {price.get('currencyCode') or ''}".strip()


def check_spot_scarcity(
    machine_type: str, shape: dict, region: str, advice: object
) -> tuple[dict | None, str | None]:
    """§3.8 for one shape: `(finding, limitation)`, at most one of them set.

    The SOP's two halves are both required — a preemption rate above the
    ceiling *and* no alternative family to fall back to. A chain that already
    spans two families survives its worst shape being preempted, which is
    exactly what "Do NOT flag: comprehensive multi-family fallbacks" means.
    """
    rate, intervals = mean_preemption_rate(advice)
    owners = ", ".join(shape["owners"])
    # Sorted, so the finding's object (the first) is the same owner every run.
    exposed = sorted(o for o in shape["owners"] if shape["families"][o] < MIN_FALLBACK_FAMILIES)
    if rate is None:
        return None, (
            f"spot-scarcity-risk could not be measured for {machine_type} in "
            f"{region}: capacity-history returned no preemptionHistory "
            f"(requested by {owners})"
        )
    if intervals < SPOT_MIN_INTERVALS:
        return None, (
            f"spot-scarcity-risk for {machine_type} in {region} rests on "
            f"{intervals} daily interval(s), under the {SPOT_MIN_INTERVALS} this "
            f"check needs to mean anything (requested by {owners})"
        )
    if rate <= SPOT_PREEMPTION_CEILING or not exposed:
        return None, None
    price = spot_list_price(advice)
    families = shape["families"][exposed[0]]
    return {
        "object": exposed[0],
        "excerpt": (
            f"Spot {machine_type} in {region} preempted at a mean "
            f"{rate * 100:.1f}% per day over {intervals} days (ceiling "
            f"{SPOT_PREEMPTION_CEILING * 100:.0f}%), and {', '.join(exposed)} "
            f"name{'s' if len(exposed) == 1 else ''} {families} machine famil"
            f"{'y' if families == 1 else 'ies'} — no alternative to fall "
            f"back to" + (f"; list price {price}/h" if price else "")
        ),
    }, None


def _is_resource_type_absent(stderr: str) -> bool:
    """Whether kubectl stderr reports an unserved CRD rather than a read error."""
    lower = (stderr or "").lower()
    return any(marker in lower for marker in RESOURCE_TYPE_ABSENT_MARKERS)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_rfc3339(value: object) -> datetime | None:
    """Parse an RFC 3339 Kubernetes timestamp to UTC, tolerating nanosecond precision."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith(RFC3339_UTC_SUFFIX):
        raw = raw[: -len(RFC3339_UTC_SUFFIX)] + RFC3339_UTC_OFFSET
    raw = RFC3339_FRACTIONAL_RE.sub(r"\1", raw)
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _format_capacity_buffer_condition(condition: dict) -> str:
    """Format one CapacityBuffer status condition with its message preserved verbatim."""
    cond_type = str(condition.get("type") or "")
    status = str(condition.get("status") or "")
    reason = str(condition.get("reason") or "").strip()
    message = " ".join(str(condition.get("message") or "").split())[:CAPACITY_BUFFER_MESSAGE_MAX_CHARS]
    head = f"{cond_type}={status}" + (f" ({reason})" if reason else "")
    return f"{head}: {message}" if message else head


def _capacity_buffer_context(cb: dict) -> str:
    """Optional strategy and template context from a CapacityBuffer for remediation routing."""
    spec = cb.get("spec") or {}
    status = cb.get("status") or {}
    parts: list[str] = []
    strategy = status.get("provisioningStrategy") or spec.get("provisioningStrategy")
    if strategy:
        parts.append(f"provisioningStrategy={strategy}")
    pod_template_name = (spec.get("podTemplateRef") or {}).get("name")
    if pod_template_name:
        parts.append(f"podTemplateRef={pod_template_name}")
    scalable_ref = spec.get("scalableRef") or {}
    if scalable_ref.get("name"):
        ref_kind = scalable_ref.get("kind") or ""
        parts.append(f"scalableRef={f'{ref_kind}/' if ref_kind else ''}{scalable_ref['name']}")
    return f" [{', '.join(parts)}]" if parts else ""


def _int_field(mapping: dict, key: str) -> int | None:
    """Return an integer field value, rejecting booleans and non-integers."""
    value = mapping.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def check_capacity_buffer_not_ready(cb: dict, *, now: datetime | None = None) -> dict | None:
    """§3.14: flag a CapacityBuffer that failed provisioning or is quota-limited.

    Upstream `autoscaling.x-k8s.io/v1beta1` emits `ReadyForProvisioning`,
    `LimitedByQuotas`, and `Provisioning`; healthy steady-state buffers remain
    `Provisioning=True` (`reason: FakePodsInjected`) with no `Ready` condition,
    so `Provisioning=True` alone is not a failure. Precedence:
    1. `Ready=False` (defensive fallback) -> `critical`, quoting `condition.message`.
    2. `ReadyForProvisioning=False` -> `major`, quoting `condition.message`.
    3. `LimitedByQuotas=True` -> `critical` when `status.replicas == 0`, else
       `major`, quoting `condition.message`.
    4. `Provisioning=False` -> `major`, quoting `condition.message`, excluding
       benign `reason == "BufferIsEmpty"` when `spec.replicas == 0` or a dynamic
       `scalableRef` buffer with `LimitedByQuotas != True` and `status.replicas == 0`.
    5. Optional `status.readyReplicas` shortfall (integer `readyReplicas < status.replicas`
       with `status.replicas > 0`) while `Provisioning=True` persists strictly past
       `CAPACITY_BUFFER_PROVISIONING_GRACE_S` (900s) -> `critical` with a stable
       `since {ts} (past 15m grace)` excerpt.
    """
    meta = cb.get("metadata") or {}
    namespace = meta.get("namespace") or ""
    name = meta.get("name") or ""
    if not name:
        return None
    spec = cb.get("spec") or {}
    status = cb.get("status") or {}
    conditions = [c for c in (status.get("conditions") or []) if isinstance(c, dict)]
    if not conditions:
        return None
    by_type = {str(c.get("type")): c for c in conditions if c.get("type")}
    ready = by_type.get(CAPACITY_BUFFER_READY)
    ready_for_prov = by_type.get(CAPACITY_BUFFER_READY_FOR_PROVISIONING)
    limited_by_quotas = by_type.get(CAPACITY_BUFFER_LIMITED_BY_QUOTAS)
    provisioning = by_type.get(CAPACITY_BUFFER_PROVISIONING)
    status_replicas = _int_field(status, "replicas")
    ready_replicas = _int_field(status, "readyReplicas")
    spec_replicas = _int_field(spec, "replicas")
    context = _capacity_buffer_context(cb)

    if ready is not None and ready.get("status") == CONDITION_FALSE:
        parts = [_format_capacity_buffer_condition(ready)]
        if ready_for_prov is not None and ready_for_prov.get("status") == CONDITION_FALSE:
            parts.append(_format_capacity_buffer_condition(ready_for_prov))
        if limited_by_quotas is not None and limited_by_quotas.get("status") == CONDITION_TRUE:
            parts.append(_format_capacity_buffer_condition(limited_by_quotas))
        return {
            "namespace": namespace,
            "object": f"{CAPACITY_BUFFER_KIND}/{name}",
            "severity": CAPACITY_BUFFER_SEVERITY_CRITICAL,
            "excerpt": f"{CCC_CONDITION_JOINER.join(parts)}{context}",
        }

    if ready_for_prov is not None and ready_for_prov.get("status") == CONDITION_FALSE:
        return {
            "namespace": namespace,
            "object": f"{CAPACITY_BUFFER_KIND}/{name}",
            "severity": CAPACITY_BUFFER_SEVERITY_MAJOR,
            "excerpt": f"{_format_capacity_buffer_condition(ready_for_prov)}{context}",
        }

    if limited_by_quotas is not None and limited_by_quotas.get("status") == CONDITION_TRUE:
        severity = (
            CAPACITY_BUFFER_SEVERITY_CRITICAL
            if status_replicas == 0
            else CAPACITY_BUFFER_SEVERITY_MAJOR
        )
        replicas_note = f" (status.replicas={status_replicas})" if status_replicas is not None else ""
        return {
            "namespace": namespace,
            "object": f"{CAPACITY_BUFFER_KIND}/{name}",
            "severity": severity,
            "excerpt": f"{_format_capacity_buffer_condition(limited_by_quotas)}{replicas_note}{context}",
        }

    if provisioning is not None and provisioning.get("status") == CONDITION_FALSE:
        reason = str(provisioning.get("reason") or "").strip()
        has_scalable_ref = bool((spec.get("scalableRef") or {}).get("name"))
        quota_limited = (
            limited_by_quotas is not None and limited_by_quotas.get("status") == CONDITION_TRUE
        )
        benign_empty = reason == CAPACITY_BUFFER_EMPTY_REASON and (
            spec_replicas == 0
            or (has_scalable_ref and not quota_limited and status_replicas == 0)
        )
        if not benign_empty:
            return {
                "namespace": namespace,
                "object": f"{CAPACITY_BUFFER_KIND}/{name}",
                "severity": CAPACITY_BUFFER_SEVERITY_MAJOR,
                "excerpt": f"{_format_capacity_buffer_condition(provisioning)}{context}",
            }

    if (
        (ready is None or ready.get("status") != CONDITION_TRUE)
        and ready_replicas is not None
        and status_replicas is not None
        and status_replicas > 0
        and ready_replicas < status_replicas
        and provisioning is not None
        and provisioning.get("status") == CONDITION_TRUE
    ):
        transition = _parse_rfc3339(provisioning.get("lastTransitionTime"))
        if transition is None:
            return None
        current = now if now is not None else _utcnow()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        else:
            current = current.astimezone(timezone.utc)
        elapsed_s = (current - transition).total_seconds()
        if elapsed_s > CAPACITY_BUFFER_PROVISIONING_GRACE_S:
            ts = str(provisioning.get("lastTransitionTime") or "").strip()
            detail = _format_capacity_buffer_condition(provisioning)
            grace_m = CAPACITY_BUFFER_PROVISIONING_GRACE_S // SECONDS_PER_MINUTE
            return {
                "namespace": namespace,
                "object": f"{CAPACITY_BUFFER_KIND}/{name}",
                "severity": CAPACITY_BUFFER_SEVERITY_CRITICAL,
                "excerpt": (
                    f"{detail} since {ts} (past {grace_m}m grace)"
                    f" with readyReplicas={ready_replicas}/{status_replicas}{context}"
                ),
            }

    return None


# --------------------------------------------------------------------------- #
# Assembly
# --------------------------------------------------------------------------- #


def _emit(slug: str, hit: dict) -> dict:
    emitted = {
        "check": slug,
        "namespace": hit.get("namespace", ""),
        "object": hit["object"],
        "severity": hit.get("severity") or SEVERITY[slug],
        "excerpt": hit["excerpt"],
        # A check with two arms can supply the arm's own sentence, the way it
        # already supplies its own `severity`. `IMPACT[slug]` stays the default
        # for the checks that mean one thing.
        "impact": hit.get("impact") or IMPACT[slug],
        "needs_triage": hit.get("needs_triage"),
    }
    if hit.get("impact"):
        # Which arm fired is an observation the model cannot infer from the
        # excerpt reliably enough to bet a published sentence on it. See
        # `adopt_arm_impact` in audit_report.py.
        emitted["impact_authoritative"] = True
    if hit.get("command"):
        # The command that produced *this* candidate, for a check that issues
        # one per sub-target rather than one per cluster. The entry's
        # `commands` map holds a single record per slug, so §3.8's per-shape
        # `capacity-history` calls and 3.10's per-region `regions describe`
        # calls overwrite each other there and every finding inherits the last
        # one. `adopt_collector_evidence` prefers this field when it is set.
        emitted["command"] = hit["command"]
    return emitted


def crashed_entry(cluster: dict, exc: BaseException) -> dict:
    """A `clusters[]` entry for a worker that raised something unmodelled.

    `future.result()` re-raises, so one unhandled exception on one cluster
    aborts `collect_fleet` — and the SOP invokes this collector as
    `fleet_stockout.py … > manifest_stockout-prevention.json`, so by then the
    shell has already truncated the file. The run loses the whole fleet to one
    bad object instead of one cluster. `gate-failed` is the shape the document
    already carries for "enumerated, could not be read".
    """
    print(
        f"[fleet_stockout] {cluster.get('project', '?')}/{cluster.get('name', '?')}: "
        f"collector raised {type(exc).__name__}: {exc}",
        file=sys.stderr,
    )
    return {
        "name": target_name(cluster.get("project", ""), cluster.get("location", ""), cluster.get("name", "?")),
        "project": cluster.get("project", "?"),
        "location": cluster.get("location", "?"),
        "autopilot": bool(cluster.get("autopilot")),
        "has_nap": bool(cluster.get("has_nap")),
        "outcome": GATE_FAILED_OUTCOME,
        "error": f"collector raised {type(exc).__name__}: {exc}"[:ERROR_EXCERPT_CHARS],
    }


def crashed_project_error(project: str, exc: BaseException) -> str:
    """`crashed_entry`'s account for a project read, as the error its
    `gate-failed` `project/<p>` target carries: one bad answer there must not
    abort the fleet either."""
    print(f"[fleet_stockout] project {project}: collector raised {type(exc).__name__}: {exc}", file=sys.stderr)
    return f"collector raised {type(exc).__name__}: {exc}"[:ERROR_EXCERPT_CHARS]


def collect_cluster(cluster: dict, *, run: RunFn, include_dr_snapshot: bool = False, region_reads: bool = True) -> dict:
    """One cluster's manifest entry. `region_reads` False is a cluster child's
    read (`--cluster-record`): §3.8's `capacity-history --region` read is not
    made, and a cluster with a Spot shape records spot-scarcity-risk as
    unevaluated (`REGION_READ_UNDECIDED_REASON`)."""
    name, project, location = cluster["name"], cluster["project"], cluster["location"]
    # `name` stays bare for the gcloud and logging reads; `target` is what the
    # manifest publishes.
    target = target_name(project, location, name)
    # Both are cluster properties `enumerate_clusters` already resolved, and
    # both ride on every shape below: neither stops being true because this
    # run failed to read inside the cluster.
    mode = {"autopilot": bool(cluster.get("autopilot")), "has_nap": bool(cluster.get("has_nap"))}
    kubeconfig, cred_run = fetch_credentials(project, name, location, run=run)
    if cred_run.rc != 0:
        return {"name": target, "project": project, "location": location, **mode, "outcome": UNREACHABLE_OUTCOME, "error": f"get-credentials rc={cred_run.rc}: {cred_run.stderr.strip()[:ERROR_EXCERPT_CHARS]}"}

    env = {**os.environ, "KUBECONFIG": str(kubeconfig)}
    cc_argv = ["kubectl", "get", COMPUTECLASS_KIND, "-A", "-o", "json"]
    cc_parsed, cc_result = run_and_gate(cc_argv, run=run, env=env)
    if cc_parsed is None:
        return {"name": target, "project": project, "location": location, **mode, "outcome": GATE_FAILED_OUTCOME, "error": f"object dump gate failed (rc={cc_result.rc}): {cc_result.stderr.strip()[:ERROR_EXCERPT_CHARS]}"}
    if not isinstance(cc_parsed, dict) or not isinstance(cc_parsed.get("items"), list):
        # Parsed but not a List: read as `items: []` it would be a cluster with
        # nothing on it, audited clean.
        return {"name": target, "project": project, "location": location, **mode, "outcome": GATE_FAILED_OUTCOME, "error": "object dump gate failed: the answer has no `items` list"}
    parsed, result = paged_dump(PAGED_DUMP_KINDS, run=run, env=env)
    if parsed is None:
        return {"name": target, "project": project, "location": location, **mode, "outcome": GATE_FAILED_OUTCOME, "error": f"object dump gate failed (rc={result.rc}): {result.stderr.strip()[:ERROR_EXCERPT_CHARS]}"}
    # One record for the five kinds, as the one dump was: the two reads' command
    # lines, and a digest over both outputs.
    class_read_command = f"KUBECONFIG={kubeconfig} {shlex.join(cc_argv)}"
    dump_record = _record(
        f"{class_read_command}; {paged_command_text(PAGED_DUMP_KINDS, kubeconfig=kubeconfig)}",
        Run(result.argv, 0, cc_result.stdout + "\n" + result.stdout, "", cc_result.duration_s + result.duration_s),
    )

    items = cc_parsed.get("items", []) + parsed.get("items", [])
    all_compute_classes = [i for i in items if i.get("kind") == "ComputeClass"]
    # §2's standard exclusions, applied before any check reads an object. An
    # excluded workload also stops counting as a ComputeClass's inference or
    # stateful referrer. `compute_classes_by_name` keeps every class, because
    # whether a referenced class *exists* (3.12(a)) does not depend on it.
    compute_classes = [cc for cc in all_compute_classes if not standard_excluded(cc)]
    deployments = [i for i in items if i.get("kind") == "Deployment" and not standard_excluded(i)]
    statefulsets = [i for i in items if i.get("kind") == "StatefulSet" and not standard_excluded(i)]
    storage_classes = {i["metadata"]["name"]: i for i in items if i.get("kind") == "StorageClass"}
    workloads = deployments + statefulsets
    compute_classes_by_name = {cc["metadata"]["name"]: cc for cc in all_compute_classes}

    # §3.9's ">= 90% of maxNodeCount" test needs the pool's *live* node
    # count, which the GKE `NodePool` resource itself never exposes --
    # `initialNodeCount` is creation-time and the autoscaler never updates
    # it. Count live `Node` objects by the same nodepool label
    # `fleet_waste.py`'s idle-nodepool check already groups by.
    live_node_count_by_pool: dict[str, int] = {}
    for node in (i for i in items if i.get("kind") == "Node"):
        pool = (node.get("metadata", {}).get("labels") or {}).get(NODEPOOL_LABEL, "")
        live_node_count_by_pool[pool] = live_node_count_by_pool.get(pool, 0) + 1

    autopilot = bool(cluster.get("autopilot"))
    # Not attempted on Autopilot: `node-pools list` answers HTTP 400 there
    # ("Autopilot node pools cannot be accessed or modified"), so the record
    # would be a guaranteed failure for a read that has nothing to say there:
    # §3.9's single-zone-nodepool and the node pool labels below need a user
    # node pool, and §3.13 does not apply because GKE creates the nodes for
    # every class.
    #
    # `pools_readable` rather than testing `node_pools` for emptiness. A read
    # that failed and a Standard cluster that genuinely holds no pools both
    # produced `[]`, and the check downstream was skipped for either -- so a
    # denied read silently dropped `single-zone-nodepool` from the manifest
    # with nothing to say it had been attempted, which §6 reads as a check
    # nobody ran and cannot explain. They are different facts and they now
    # take different paths.
    node_pools: list[dict] = []
    pools_result = None
    pools_record: dict | None = None
    pools_readable = False
    if not autopilot:
        # Taken from the discovery listing when it carried the pools, and
        # recorded against that listing's command, the read that returned them.
        pools_result, unlisted = listed_node_pools(cluster)
        if pools_result is not None:
            parsed_pools = json.loads(pools_result.stdout)
            pools_command = shlex.join(pools_result.argv)
        else:
            log(f"{project}/{location}/{name}: {unlisted}; reading node-pools list")
            node_pools_argv = ["gcloud", "container", "node-pools", "list", "--cluster", name, "--location", location, "--project", project, "--format", "json"]
            parsed_pools, pools_result = run_and_gate(node_pools_argv, run=run)
            pools_command = shlex.join(node_pools_argv)
        # Empty output at exit 0 is a cluster with no pools; output that does
        # not parse to a list of objects (the shim's cut, an error object, a
        # stray string) is a failed read, filed below as unevaluated rather
        # than crashing the cluster or dropping a pool unseen.
        pools_listed = isinstance(parsed_pools, list) and all(isinstance(p, dict) for p in parsed_pools)
        pools_unreadable = pools_result.rc == 0 and bool(pools_result.stdout.strip()) and not pools_listed
        pools_readable = pools_result.rc == 0 and not pools_unreadable
        node_pools = parsed_pools if pools_listed else []
        pools_record = _record(pools_command, pools_result)
    pools_failure = ""
    if not autopilot and not pools_readable:
        pools_failure = (
            "`gcloud container node-pools list` returned output that is not a JSON list of node pools (rc=0) — "
            if pools_result.rc == 0
            else f"`gcloud container node-pools list` failed (rc={pools_result.rc}) — "
        ) + (pools_result.stderr.strip()[:STDERR_EXCERPT_CHARS] or "no stderr")
    has_nap = bool(cluster.get("has_nap"))
    # ComputeClass-managed pools carry the class name as this label, not as
    # their own pool name -- matching against pool names would test the
    # wrong field and never actually find the reference.
    node_pool_labels = (
        {v for p in node_pools for v in [((p.get("config") or {}).get("labels") or {}).get(COMPUTE_CLASS_LABEL)] if v}
        if pools_readable
        else None
    )

    candidates: list[dict] = []
    # §3.10(b): the class rules that the fleet step compares with reservations.
    reserved_classes: list[dict] = []
    commands: dict[str, dict] = {}

    # A claim that names no class gets the cluster's default, and most charts
    # name none -- reading only an explicit `storageClassName` missed them.
    default_class = next(
        (n for n, sc in storage_classes.items() if ((sc.get("metadata") or {}).get("annotations") or {}).get(DEFAULT_STORAGE_CLASS_ANNOTATION) == "true"),
        None,
    )

    def claim_class(vct: dict) -> str | None:
        sc_name = (vct.get("spec") or {}).get("storageClassName")
        return default_class if sc_name is None else sc_name

    version = GKE_VERSION_RE.match(cluster.get("version") or "")
    dynamic_rwo_applies = bool(version) and tuple(int(g) for g in version.groups()) >= DYNAMIC_RWO_MIN_VERSION
    stateful_names_using_hyperdisk = set()
    for sts in statefulsets:
        for vct in sts.get("spec", {}).get("volumeClaimTemplates", []) or []:
            sc_name = claim_class(vct)
            provisioner = (storage_classes.get(sc_name) or {}).get("provisioner", "")
            params = (storage_classes.get(sc_name) or {}).get("parameters", {}) or {}
            if params.get("type") in HYPERDISK_TYPES or "hyperdisk" in provisioner.lower():
                stateful_names_using_hyperdisk.add((sts["metadata"].get("namespace", ""), sts["metadata"]["name"]))

    cc_referenced_by_stateful = set()
    cc_referenced_by_hyperdisk = set()
    for sts in statefulsets:
        cc_ref = ((sts.get("spec", {}).get("template", {}).get("spec", {}) or {}).get("nodeSelector") or {}).get(COMPUTE_CLASS_LABEL)
        if not cc_ref:
            continue
        # §3.5 flags "a stateful workload *using PersistentVolumes*" -- a
        # StatefulSet with no `volumeClaimTemplates` has nothing that can
        # deadlock on a machine-family mismatch, so it does not count here
        # even though it references the ComputeClass.
        # Nor does one whose every claim is on `dynamic-rwo` where the control
        # plane is new enough to honour it: §3.5's Do-NOT-flag.
        vcts = sts.get("spec", {}).get("volumeClaimTemplates") or []
        if vcts and not (dynamic_rwo_applies and all(claim_class(v) == DYNAMIC_RWO_CLASS for v in vcts)):
            cc_referenced_by_stateful.add(cc_ref)
        if (sts["metadata"].get("namespace", ""), sts["metadata"]["name"]) in stateful_names_using_hyperdisk:
            cc_referenced_by_hyperdisk.add(cc_ref)

    # ai-security-audit's inference discriminators, per §3.2: a serving image
    # or an accelerator request. Not `_is_ai_workload` whole -- it also counts
    # an AI-provider credential, which marks an app that *calls* a model, and a
    # web app calling one is not a Spot-preemption SLA breach.
    from collect import _is_inference_workload as _is_inference

    # A non-production workload does not escalate §3.2 either: its
    # Do-NOT-flag names non-production, and §2 tests the workload's name, its
    # namespace and its environment labels, not only the class's.
    cc_referenced_by_inference = set()
    for workload in workloads:
        spec = workload.get("spec") or {}
        meta = workload.get("metadata") or {}
        template_spec = ((spec.get("template") or {}).get("spec")) or spec
        cc_ref = (template_spec.get("nodeSelector") or {}).get(COMPUTE_CLASS_LABEL)
        if is_non_production(meta.get("name", ""), meta.get("labels"), meta.get("namespace", "")):
            continue
        if cc_ref and _is_inference(template_spec):
            cc_referenced_by_inference.add(cc_ref)

    # Recorded whether or not the dump held a ComputeClass or a StatefulSet.
    # The dump read both kinds, so "there are none" is this check's answer
    # rather than a check nobody ran -- the reasoning single-zone-nodepool
    # gives below for a cluster with no pools. Recording them only when the
    # inputs existed left every cluster without a ComputeClass partially
    # audited on every run, which keeps its findings from ever resolving.
    for cc_slug in (
        "ccc-missing-fallbacks", "ccc-no-ondemand-floor", "ccc-large-vm-scarcity", "ccc-priority-starvation",
        "ccc-mixed-disk-generations", "ccc-hyperdisk-incompatible", "reservation-mismatch-risk",
    ):
        commands[cc_slug] = dump_record
    cluster_zones = cluster_zone_span(cluster, node_pools, pools_readable)
    span_decides: list[str] = []
    machine_unnamed: list[str] = []
    size_unknown: list[str] = []
    manual_fallback_unread: list[str] = []
    for cc in compute_classes:
        cc_meta = cc.get("metadata") or {}
        # §3.2 and §3.10 do not flag non-production.
        non_production = is_non_production(cc_meta.get("name", ""), cc_meta.get("labels"))
        for hit in [check_ccc_missing_fallbacks(cc, cluster_zones)]:
            if hit and hit.get("unevaluated"):
                unread = {CCC_SPAN_UNREAD: span_decides, CCC_MACHINE_UNNAMED: machine_unnamed, CCC_SIZE_UNKNOWN: size_unknown}
                for reason in hit["unevaluated"]:
                    unread[reason].append(hit["object"])
            elif hit:
                # Stamped, as spot-scarcity-risk's are: an unread span on
                # another class pops this slug's `commands` record below, and
                # `adopt_collector_evidence` skips a candidate with no command.
                candidates.append(_emit("ccc-missing-fallbacks", {**hit, "command": dump_record["command"]}))
        if not non_production:
            for hit in [check_ccc_no_ondemand_floor(cc, cc_meta["name"] in cc_referenced_by_inference)]:
                if hit:
                    candidates.append(_emit("ccc-no-ondemand-floor", hit))
        candidates += [_emit("ccc-large-vm-scarcity", hit) for hit in check_ccc_large_vm_scarcity(cc)]
        for hit in [check_ccc_priority_starvation(cc)]:
            if hit:
                candidates.append(_emit("ccc-priority-starvation", hit))
        for hit in [check_ccc_mixed_disk_generations(cc, cc_meta["name"] in cc_referenced_by_stateful)]:
            if hit:
                # §3.5's fix differs on either side of DYNAMIC_RWO_MIN_VERSION.
                side = "at or past" if dynamic_rwo_applies else "before"
                plane = f"control plane {cluster['version']}, {side} {DYNAMIC_RWO_MIN_LABEL}" if version else "control plane version unknown"
                hit = {**hit, "excerpt": f"{hit['excerpt']} ({plane})"}
                candidates.append(_emit("ccc-mixed-disk-generations", hit))
        for hit in [check_ccc_hyperdisk_incompatible(cc, cc_meta["name"] in cc_referenced_by_hyperdisk)]:
            if hit:
                candidates.append(_emit("ccc-hyperdisk-incompatible", hit))
        if pools_readable:
            for hit in [check_ccc_unbacked_manual_fallback(cc, node_pools)]:
                if hit:
                    # The two reads the verdict rests on: the classes and the pool list.
                    candidates.append(_emit(UNBACKED_MANUAL_FALLBACK, {**hit, "command": f"{class_read_command}; {pools_record['command']}"}))
        elif not autopilot and _manual_fallback_class(cc) and not _cluster_default_class(cc):
            manual_fallback_unread.append(f"ComputeClass/{cc_meta['name']}")
        # §3.10(a), and §3.10(b) from the class's own status; §3.10 does not
        # flag non-production. One candidate for a class that has the two.
        reservation_hit = None if non_production else check_class_reservation_status(cc)
        for hit in [None if non_production else class_reservation_hit(check_reservation_affinity(cc), reservation_hit)]:
            if hit:
                # Stamped: an unread pool list or an unread owner project
                # drops this slug's record (§3.10(d)).
                candidates.append(_emit(RESERVATION_MISMATCH_RISK, {**hit, "command": dump_record["command"]}))
        if not non_production and not reservation_hit:
            # GKE did not name a reservation: the fleet step compares the rules
            # with the reservations of their owner projects. A rule that names
            # no zone gets the zones in which the cluster makes nodes for the
            # class. These are the node locations, the auto-provisioning
            # locations, and the locations of the node pools that carry the
            # class label. A pool can be in a zone outside the first two. This
            # is the widest set, as `cluster_zone_span` takes it, so a
            # reservation that the class can use is not filed `critical`.
            # Where the pool list was not read, the pools' zones are not
            # known, and each zone counts.
            node_zones = (
                []
                if not autopilot and not pools_readable
                else sorted(
                    {
                        *(cluster.get("locations") or []),
                        *(cluster.get("autoprovisioning_locations") or []),
                        *(zone for pool in _class_pools(cc_meta["name"], node_pools) for zone in (pool.get("locations") or [])),
                    }
                )
            )
            reserved_classes += [{**rule, "command": dump_record["command"]} for rule in reserved_class_rules(cc, project, node_zones)]
        for hit in [check_compute_class_status(cc, reservation_filed=bool(reservation_hit))]:
            if hit:
                # Stamped, as the workload arms below are: a failed pool list pops
                # this slug's record, and the class's own status does not need the pools.
                candidates.append(_emit("dangling-compute-class", {**hit, "command": dump_record["command"]}))

    commands["dangling-compute-class"] = dump_record
    for workload in workloads:
        for hit in [check_dangling_compute_class(workload, compute_classes_by_name, node_pool_labels, autopilot=autopilot)]:
            if hit:
                # Stamped for the same reason: a failed pool list pops this
                # slug's record after the missing-class arm has filed.
                candidates.append(_emit("dangling-compute-class", {**hit, "command": dump_record["command"]}))

    not_applicable: list[dict] = []
    limitations: list[str] = []
    # Checks whose read failed: neither run nor inapplicable. `finish` refuses
    # a document that claims one as either, which is the enforcement a
    # `limitations` sentence alone cannot give.
    unevaluated: dict[str, str] = {}
    # §3.16 depends only on cluster mode (Standard + NAP) and the workload dump,
    # never on `node-pools list`, so it evaluates even if the pool read failed.
    if autopilot:
        not_applicable.append(
            {
                "check": NAP_MULTIFAMILY_NODE_AFFINITY,
                "reason": NAP_MULTIFAMILY_AUTOPILOT_REASON,
            }
        )
    elif not has_nap:
        not_applicable.append(
            {
                "check": NAP_MULTIFAMILY_NODE_AFFINITY,
                "reason": NAP_MULTIFAMILY_NO_NAP_REASON,
            }
        )
    else:
        commands[NAP_MULTIFAMILY_NODE_AFFINITY] = dump_record
        for workload in workloads:
            hit = check_nap_multifamily_node_affinity(workload)
            if hit:
                candidates.append(_emit(NAP_MULTIFAMILY_NODE_AFFINITY, hit))
    if autopilot:
        # Declared by the collector rather than left to the model, for the
        # reason cross_check_manifest's note on `checks_not_applicable` gives:
        # until every collector says which checks it skipped and why, nothing
        # can adjudicate the field, and whether a run tells the truth about it
        # comes down to how well the model happens to know GKE. It is the same
        # disposition on every run, and `autopilot` is a fact already in hand.
        not_applicable.append(
            {
                "check": "single-zone-nodepool",
                "reason": (
                    "GKE Autopilot: Google places the nodes and exposes no user "
                    "node pool whose locations could be a single zone."
                ),
            }
        )
        not_applicable.append(
            {
                "check": UNBACKED_MANUAL_FALLBACK,
                "reason": (
                    "GKE Autopilot: GKE creates the nodes for every ComputeClass, "
                    "so no machine option waits on a node pool."
                ),
            }
        )
        not_applicable.append(
            {
                "check": GPU_POOL_MISSING_TAINT,
                "reason": GPU_POOL_AUTOPILOT_REASON,
            }
        )
        not_applicable.append(
            {
                "check": TPU_NAP_LIMIT_UNSET,
                "reason": TPU_NAP_AUTOPILOT_REASON,
            }
        )
    elif pools_readable:
        # Recorded even when the cluster holds no pools. Zero pools is a real
        # answer to "is any pool single-zone" -- no -- and dropping the check
        # for it makes an empty Standard cluster indistinguishable from one
        # whose pools nobody looked at.
        commands["single-zone-nodepool"] = pools_record
        commands[UNBACKED_MANUAL_FALLBACK] = dump_record
        # The live backlog, read only where the check runs: one more
        # server-filtered read per cluster, Pending pods only.
        unschedulable_pods, backlog_failure = read_unschedulable_pods(run=run, env=env)
        if backlog_failure:
            limitations.append(
                f"single-zone-nodepool's backlog count could not be measured on this cluster: "
                f"the Pending pods read failed ({backlog_failure}), so its findings name no "
                f"Unschedulable pods"
            )
        pods_command_text = paged_command_text((PODS_KIND,), query=PENDING_PODS_QUERY, kubeconfig=kubeconfig)
        # Each pod resolves to one pool at most, once, so two pools never
        # share a backlog.
        label_index = pool_label_index(node_pools, [i for i in items if i.get("kind") == "Node"])
        taint_records = pool_taint_records(node_pools)
        pinned_by_pool: dict[str, list[dict]] = {}
        for pending_pod in unschedulable_pods:
            pinned_to = pinned_pool(pending_pod, node_pools, label_index, taint_records)
            if pinned_to is not None:
                pinned_by_pool.setdefault(pinned_to, []).append(pending_pod)
        # A tainted multi-zone pool is no fallback: the zonal pool's pods do
        # not tolerate its taints, so a stockout leaves them nowhere to go.
        multi_zone_machine_types = frozenset(
            (pool.get("config") or {}).get("machineType") or ""
            for pool in node_pools
            if len(pool.get("locations") or []) > 1 and not (pool.get("config") or {}).get("taints")
        ) - {""}
        for pool in node_pools:
            live_count = live_node_count_by_pool.get(pool.get("name", ""), 0)
            pinned = pinned_by_pool.get(pool.get("name", ""), [])
            for hit in [check_single_zone_nodepool(pool, has_nap, live_count, multi_zone_machine_types=multi_zone_machine_types, unschedulable_pods=pinned)]:
                if hit:
                    if pinned:
                        # The excerpt now carries a count the pools list alone
                        # cannot reproduce, so the evidence command names both
                        # reads.
                        hit["command"] = f"{pools_record['command']}; {pods_command_text}"
                    candidates.append(_emit("single-zone-nodepool", hit))
        # §3.15. Zero pools is an answer here too. The pod read is issued only
        # for a pool the settings already name, and only for nodes it has.
        commands[GPU_POOL_MISSING_TAINT] = pools_record
        taints_of = {name: record.get("taints", []) for name, record in taint_records.items()}
        # The pools a pod with no toleration and no GPU request can run on
        # instead: no accelerators and no blocking taint of their own.
        plain_pools = sorted(
            str(pool.get("name", ""))
            for pool in node_pools
            if not has_accelerators(pool) and not blocks_untolerating_pods(taints_of.get(str(pool.get("name", "")), []))
        )
        # A set: a node is one node however many times a dump lists it.
        node_names_by_pool: dict[str, set[str]] = {}
        for item in items:
            if item.get("kind") == "Node":
                meta = item.get("metadata") or {}
                node_names_by_pool.setdefault((meta.get("labels") or {}).get(NODEPOOL_LABEL, ""), set()).add(str(meta.get("name", "")))
        pods_unread = False
        for pool in node_pools:
            pool_name = str(pool.get("name", ""))
            pool_taints = taints_of.get(pool_name, [])
            # The settings decide first: no pod is read for a pool they clear.
            if not gpu_pool_unprotected(pool, pool_taints, plain_pools):
                continue
            pool_nodes = sorted(node_names_by_pool.get(pool_name, set()))
            nodes_to_read = pool_nodes[:GPU_POOL_NODES_READ_MAX]
            stray_pods: list[dict] | None = []
            if nodes_to_read:
                pods_on_nodes, pods_failure = read_pods_on_nodes(nodes_to_read, run=run, env=env)
                if pods_on_nodes is None:
                    stray_pods = None
                    pods_unread = True
                    log(f"{project}/{location}/{name}: {GPU_POOL_MISSING_TAINT}: the pods read for node pool {pool_name} failed ({pods_failure})")
                else:
                    stray_pods = pods_without_gpu(pods_on_nodes, nodes_to_read)
            hit = check_gpu_pool_missing_taint(pool, pool_taints, plain_pools, len(pool_nodes), stray_pods, len(nodes_to_read))
            if hit:
                if stray_pods:
                    # The excerpt counts pods that the pools list cannot
                    # reproduce, so the command names the pods read too, once,
                    # with a stand-in for the node's name. Only then, which is
                    # §3.9's condition for its backlog count. Here the count
                    # also sets the grade, so the command changes together
                    # with the grade, and not each time the pool gains or
                    # loses its last node, which alone would move the run's
                    # digest.
                    pods_read = paged_command_text((PODS_KIND,), query=pods_on_node_query(NODE_NAME_PLACEHOLDER), kubeconfig=kubeconfig)
                    hit["command"] = f"{pools_record['command']}{CHAIN_SEPARATOR}{pods_read.replace(NODE_NAME_PLACEHOLDER, NODE_NAME_SHOWN)}"
                candidates.append(_emit(GPU_POOL_MISSING_TAINT, hit))
        if pods_unread:
            # One sentence for the cluster, whatever the number of pools.
            limitations.append(GPU_POOL_PODS_UNREAD_LIMITATION)
    else:
        unevaluated["single-zone-nodepool"] = pools_failure
        # §3.15 starts from the node pools, so it did not run either.
        unevaluated[GPU_POOL_MISSING_TAINT] = pools_failure
        if any(_reads_pool_labels(w, compute_classes_by_name) for w in workloads):
            # The nodePoolAutoCreation arm needs the pool labels this read
            # would have given, and a workload here selects a class it applies
            # to, so recording the check as run claimed an arm nobody ran. As
            # with the Spot shapes below: unevaluated, and the missing-class
            # arm's findings still file.
            unevaluated["dangling-compute-class"] = (
                f"a workload selects a ComputeClass with nodePoolAutoCreation "
                f"disabled, and the node pool labels that arm compares against "
                f"were not read: {pools_failure}"
            )
            commands.pop("dangling-compute-class", None)
        # §3.10(d) compares each pool with the reservation it names, so that
        # arm did not run either; the affinity arm's findings still file.
        unevaluated["reservation-mismatch-risk"] = (
            f"the node pools were not read, so no pool was compared with the reservation it names: {pools_failure}"
        )
        commands.pop("reservation-mismatch-risk", None)
        limitations.append(
            f"single-zone-nodepool could not be measured on this cluster: "
            f"{pools_failure}. The same failure left dangling-compute-class "
            f"without node pool labels, so its nodePoolAutoCreation arm did not "
            f"run either, spot-scarcity-risk read no Spot node pool, "
            f"reservation-mismatch-risk compared no node pool with the reservation it names, "
            f"{GPU_POOL_POOLS_UNREAD_CLAUSE}"
        )
        if manual_fallback_unread:
            # No class in scope is an answer the dump alone gives; a class in
            # scope needs the pools this read would have listed.
            unevaluated[UNBACKED_MANUAL_FALLBACK] = (
                f"{_and_list(manual_fallback_unread)} {LEAVE_AND_LIST[len(manual_fallback_unread) > 1]} machine options, "
                f"and the node pools those options need were not read: {pools_failure}"
            )
            limitations.append(
                f"{UNBACKED_MANUAL_FALLBACK} could not be judged for {OPTION_LIST_SEPARATOR.join(manual_fallback_unread)}: "
                f"the node pools were not read"
            )
        else:
            commands[UNBACKED_MANUAL_FALLBACK] = dump_record

    if not autopilot:
        if not has_nap:
            not_applicable.append({"check": TPU_NAP_LIMIT_UNSET, "reason": TPU_NAP_NO_NAP_REASON})
        else:
            nap_limits = _nap_resource_limits_map(cluster.get("nap_resource_limits"))
            listing_argv = cluster.get(LISTING_ARGV_KEY)
            cluster_limits_command = (
                shlex.join(listing_argv)
                if isinstance(listing_argv, list) and listing_argv
                else shlex.join(
                    ["gcloud", "container", "clusters", "list", "--project", project, "--format", CLUSTER_LIST_FORMAT]
                )
            )
            cc_tpu_command = f"{cluster_limits_command}{CHAIN_SEPARATOR}{class_read_command}"
            for cc in compute_classes:
                hit = check_tpu_nap_limit_unset_compute_class(cc, nap_limits)
                if hit:
                    candidates.append(_emit(TPU_NAP_LIMIT_UNSET, {**hit, "command": cc_tpu_command}))

            live_nodes = [item for item in items if item.get("kind") == "Node"]
            existing_tpu_pools = _existing_tpu_pools(
                node_pools if pools_readable else [], live_nodes, live_node_count_by_pool
            )
            tpu_cmd_parts = [cluster_limits_command, dump_record["command"]]
            if pools_readable and pools_record is not None and pools_record["command"] != cluster_limits_command:
                tpu_cmd_parts.append(pools_record["command"])
            tpu_limits_command = CHAIN_SEPARATOR.join(tpu_cmd_parts)
            tpu_arm1_unread: list[str] = []
            for workload in workloads:
                hit = check_tpu_nap_limit_unset_workload(
                    workload, nap_limits, existing_tpu_pools=existing_tpu_pools
                )
                if not hit:
                    continue
                if pools_readable:
                    candidates.append(_emit(TPU_NAP_LIMIT_UNSET, {**hit, "command": tpu_limits_command}))
                else:
                    label = f"{hit['namespace']}/{hit['object']}" if hit.get("namespace") else hit["object"]
                    tpu_arm1_unread.append(label)
            if tpu_arm1_unread:
                unread_text = OPTION_LIST_SEPARATOR.join(tpu_arm1_unread)
                unevaluated[TPU_NAP_LIMIT_UNSET] = TPU_NAP_POOLS_UNREAD_REASON.format(
                    workloads=unread_text, failure=pools_failure
                )
                limitations.append(TPU_NAP_POOLS_UNREAD_LIMITATION.format(workloads=unread_text))
            else:
                limits_json = json.dumps(cluster.get("nap_resource_limits") or [], sort_keys=True)
                pools_digest = pools_record["output_sha256"] if (pools_readable and pools_record is not None) else ""
                digest_payload = f"{limits_json}\n{dump_record['output_sha256']}\n{pools_digest}"
                commands[TPU_NAP_LIMIT_UNSET] = _record(
                    tpu_limits_command,
                    Run(result.argv, 0, digest_payload, "", dump_record["duration_s"]),
                )

    if span_decides:
        # §3.1 with the zone span unread: these classes vary too few
        # dimensions and name no zone, so they may pass if the cluster spans
        # several zones and fail if it spans one. Filed like single-zone-nodepool on the
        # same failed read -- unevaluated, the other classes' findings still
        # filing -- because a `critical` `manifest` candidate is what the
        # automatic sweep opens a pull request for, and a caveat in its
        # excerpt stops nothing.
        span_gap = pools_failure or "the node pools list names no zone"
        span_gap = f"the cluster lists no node locations, and {span_gap}"
        unevaluated["ccc-missing-fallbacks"] = (
            f"{', '.join(span_decides)} vary fewer than two dimensions and name no zone, so the "
            f"verdict turns on the cluster's zone span, which was not read: {span_gap}"
        )
        commands.pop("ccc-missing-fallbacks", None)
        limitations.append(
            f"ccc-missing-fallbacks could not be judged for {', '.join(span_decides)}: "
            f"the node locations and node pools that give the cluster's zone span were not read ({span_gap})"
        )
    if machine_unnamed:
        # The same filing for a priority whose machine was never read: a
        # `nodepools` rule's pools, or the VM GKE picks for an accelerator
        # or shape-free rule, could be the family or size the chain lacks.
        reason = (
            f"{', '.join(machine_unnamed)} vary fewer than two dimensions across the priorities "
            f"that name a machine, and a priority names node pools, a pod family, an accelerator "
            f"or nothing in place of a machine family"
        )
        prior = unevaluated.get("ccc-missing-fallbacks")
        unevaluated["ccc-missing-fallbacks"] = f"{prior}; {reason}" if prior else reason
        commands.pop("ccc-missing-fallbacks", None)
        limitations.append(
            f"ccc-missing-fallbacks could not be judged for {', '.join(machine_unnamed)}: "
            f"a priority names node pools, a pod family, an accelerator or nothing in place of a "
            f"machine family, and the collector does not read the machines those resolve to"
        )
    if size_unknown:
        # A size the parser cannot read could be the dimension the chain is
        # one short of, so its verdict is not established either way.
        reason = (
            f"{', '.join(size_unknown)} vary fewer than two dimensions, and a priority's "
            f"machineType has a vCPU count the collector does not parse, so its size is unknown"
        )
        prior = unevaluated.get("ccc-missing-fallbacks")
        unevaluated["ccc-missing-fallbacks"] = f"{prior}; {reason}" if prior else reason
        commands.pop("ccc-missing-fallbacks", None)
        limitations.append(
            f"ccc-missing-fallbacks could not be judged for {', '.join(size_unknown)}: "
            f"a priority's machine type has a vCPU count the collector does not parse"
        )

    # §3.11. One read per cluster, and it is recorded whether or not it found
    # anything: "the autoscaler logged no stockout in 24h" is the answer this
    # check exists to give, and a clean cluster that never records the read is
    # indistinguishable from one nobody looked at.
    logging_filter = (
        f'log_id("{AUTOSCALER_LOG_ID}") AND resource.labels.cluster_name="{name}" '
        f'AND resource.labels.location="{location}" '
        f"AND (jsonPayload.noDecisionStatus.noScaleUp:* OR jsonPayload.resultInfo.results.errorMsg:*)"
    )
    logging_filter = with_time_bound(logging_filter, timedelta(hours=AUTOSCALER_FRESHNESS_HOURS))
    logging_argv = [
        "gcloud", "logging", "read", logging_filter,
        "--project", project, "--freshness", AUTOSCALER_FRESHNESS,
        "--limit", str(AUTOSCALER_LOG_LIMIT), "--format", "json",
    ]
    entries, logging_result = run_and_gate(
        logging_argv,
        run=functools.partial(
            run_logging_read, run=run, project=project, filter_text=logging_filter,
            freshness=timedelta(hours=AUTOSCALER_FRESHNESS_HOURS), limit=AUTOSCALER_LOG_LIMIT,
        ),
    )
    # `entries` is None for an empty result set as well as for unparseable
    # output. gcloud prints nothing at all when nothing matched, so empty stdout
    # at rc 0 is a clean window (the relay's empty answer is `[]`, an empty list). Output that is there but does not parse is not:
    # the sandbox's `gcloud` shim cuts stdout at the broker's cap, says so on
    # stderr and keeps the child's exit code, and the busiest cluster's window
    # is the one that reaches the cap.
    logs_unreadable = logging_result.rc == 0 and bool(logging_result.stdout.strip()) and object_list(entries) is None
    # The instance groups of the `reservation.not.found` entries; None when the
    # read has no such entry.
    reservation_sign_groups: list[str] | None = None
    if logging_result.rc == 0 and not logs_unreadable:
        commands["autoscaler-out-of-resources"] = _record(shlex.join(logging_argv), logging_result)
        # The instance groups of pools a ComputeClass the cluster has put
        # there: a stockout in one is fixed by editing that class. Empty when
        # the pool list failed, which marks every out-of-resources finding.
        class_backed_groups = frozenset(
            url.rsplit("/", 1)[-1]
            for pool in node_pools
            if ((pool.get("config") or {}).get("labels") or {}).get(COMPUTE_CLASS_LABEL) in compute_classes_by_name
            for url in pool.get("instanceGroupUrls") or []
        )
        message_ids = autoscaler_message_ids(entries)
        if AUTOSCALER_RESERVATION_NOT_FOUND in message_ids:
            reservation_sign_groups = [param.rsplit("/", 1)[-1] for param in message_ids[AUTOSCALER_RESERVATION_NOT_FOUND]["parameters"]]
        # Stamped: a full page pops this slug's record below.
        for hit in check_autoscaler_out_of_resources(message_ids, class_backed_groups):
            candidates.append(_emit("autoscaler-out-of-resources", {**hit, "command": shlex.join(logging_argv)}))
        if isinstance(entries, list) and len(entries) >= AUTOSCALER_LOG_LIMIT:
            # gcloud returns newest first, so a full page drops the oldest
            # entries of the window, and a stockout among them is unseen. As
            # with the Spot shapes past their ceiling: unevaluated, and what
            # the page did show still files. `finish` carries `limitations`
            # only for a check listed unevaluated, so a check recorded as run
            # published the cut window complete -- and resolved any stockout
            # the previous run saw in the part this one did not read.
            unevaluated["autoscaler-out-of-resources"] = (
                f"the read returned a full page of {AUTOSCALER_LOG_LIMIT} entries, so the "
                f"oldest of the {AUTOSCALER_FRESHNESS} window were not read"
            )
            commands.pop("autoscaler-out-of-resources", None)
            limitations.append(
                f"autoscaler-out-of-resources read the newest {AUTOSCALER_LOG_LIMIT} "
                f"visibility-log entries, the read's limit; older entries in the "
                f"{AUTOSCALER_FRESHNESS} window were not read"
            )
    else:
        logging_failure = (
            f"`gcloud logging read` returned output that is not a JSON list of entries (rc=0) — "
            if logs_unreadable
            else f"`gcloud logging read` failed (rc={logging_result.rc}) — "
        ) + (logging_result.stderr.strip()[:STDERR_EXCERPT_CHARS] or "no stderr")
        unevaluated["autoscaler-out-of-resources"] = logging_failure
        limitations.append(f"autoscaler-out-of-resources could not be measured on this cluster: {logging_failure}")

    # §3.8. `capacity-history` takes one machine type per call, so the cost is
    # one read per distinct Spot shape rather than one per cluster. Ordered so
    # the ceiling, when it bites, drops the same shapes on every run instead of
    # whichever ones a dict happened to yield first.
    shapes = spot_shapes(compute_classes, node_pools if pools_readable else [])
    region = region_of(location)
    spot_hits: dict[str, dict] = {}
    failed_shapes: list[str] = []
    unmeasured_shapes: list[str] = []
    answered_shapes: list[str] = []
    # The machine type comes from a ComputeClass or a node pool and goes to
    # gcloud as an argument: one that isn't a machine type name is not asked
    # about, takes no slot under the ceiling, and is reported by its owners,
    # never by its value.
    valid_shapes = sorted(mt for mt in shapes if MACHINE_TYPE_RE.fullmatch(mt))
    invalid_shape_owners: list[str] = []
    for machine_type in sorted(shapes):
        if machine_type not in valid_shapes:
            invalid_shape_owners += [o for o in shapes[machine_type]["owners"] if o not in invalid_shape_owners]
    # A cluster child does not read the region (#10272): its Spot shapes are
    # recorded as not asked about, below, and nothing else changes.
    region_withheld = bool(shapes) and not region_reads
    for machine_type in [] if region_withheld else valid_shapes[:SPOT_MAX_SHAPES]:
        advice_argv = [
            *CAPACITY_HISTORY_ARGV,
            "--region", region, "--machine-type", machine_type,
            "--provisioning-model", "SPOT", "--types", "PREEMPTION,PRICE",
            "--project", project, "--format", "json",
        ]
        advice, advice_result = run_and_gate(advice_argv, run=run)
        # As with the autoscaler read: exit 0 with output that does not parse
        # is a cut or garbled answer, not an empty history.
        advice_unreadable = advice_result.rc == 0 and bool(advice_result.stdout.strip()) and advice is None
        if advice_result.rc != 0 or advice_unreadable:
            failure = (
                "returned output that is not JSON (rc=0)"
                if advice_unreadable
                else f"failed (rc={advice_result.rc})"
            )
            limitations.append(
                f"spot-scarcity-risk could not be measured for {machine_type} in "
                f"{region}: `gcloud beta compute advice capacity-history` {failure} — "
                f"{advice_result.stderr.strip()[:STDERR_EXCERPT_CHARS] or 'no stderr'}"
            )
            failed_shapes.append(machine_type)
            continue
        commands["spot-scarcity-risk"] = _record(shlex.join(advice_argv), advice_result)
        # The live read returned a bare object (the module docstring's shape);
        # a list of one is unwrapped as well, here rather than in the helpers,
        # so they take the shape the API documents.
        first = advice[0] if isinstance(advice, list) and advice else advice
        # An empty answer, one with no preemptionHistory, or one too thin to
        # average read successfully and measured nothing: the shape is as
        # unchecked as one whose read failed.
        rate, intervals = mean_preemption_rate(first)
        if rate is None or intervals < SPOT_MIN_INTERVALS:
            unmeasured_shapes.append(machine_type)
        else:
            answered_shapes.append(machine_type)
        hit, limitation = check_spot_scarcity(machine_type, shapes[machine_type], region, first)
        if hit:
            hit["command"] = shlex.join(advice_argv)
            # One candidate per object: two hot shapes in one ComputeClass
            # would otherwise share a finding id. The first shape's command
            # stays as the evidence; the excerpt names both.
            if hit["object"] in spot_hits:
                spot_hits[hit["object"]]["excerpt"] += f"; {hit['excerpt']}"
            else:
                spot_hits[hit["object"]] = hit
        if limitation:
            limitations.append(limitation)
    candidates += [_emit("spot-scarcity-risk", hit) for hit in spot_hits.values()]
    unread_shapes = valid_shapes[SPOT_MAX_SHAPES:]
    unqueryable, unpinned, inert = spot_without_a_shape(
        compute_classes,
        node_pools if pools_readable else [],
        brokered=autopilot or bool(cluster.get("has_nap")),
    )
    gaps = []
    if region_withheld:
        unevaluated["spot-scarcity-risk"] = REGION_READ_UNDECIDED_REASON
    elif shapes:
        # Every Spot request the check did not measure is one nobody checked,
        # and `finish` carries `limitations` only for a check listed
        # unevaluated, so recording the check as run on the shapes that
        # answered published an all-clear for the rest. As with the regional
        # quota reads: the check is unevaluated, and the answered shapes'
        # findings still file. A failed pools read is the same gap one step
        # earlier: the shapes came from ComputeClasses alone, and every Spot
        # node pool's shape went unasked.
        if not autopilot and not pools_readable:
            gaps.append("the node pools could not be read, so no Spot node pool's shape was asked about")
        if failed_shapes:
            gaps.append(f"capacity-history reads failed: {', '.join(failed_shapes)}")
        if unmeasured_shapes:
            gaps.append(
                f"capacity-history returned under {SPOT_MIN_INTERVALS} days of preemption history: "
                f"{', '.join(unmeasured_shapes)}"
            )
        if unread_shapes:
            gaps.append(f"not read past the {SPOT_MAX_SHAPES}-shape ceiling: {', '.join(unread_shapes)}")
        if unqueryable:
            gaps.append(f"Spot requests naming no machine type, which capacity-history cannot query: {', '.join(unqueryable)}")
        if invalid_shape_owners:
            gaps.append(f"Spot requests whose machine type is not a valid machine type name, not asked about: {', '.join(invalid_shape_owners)}")
    if gaps:
        unevaluated["spot-scarcity-risk"] = f"{'; '.join(gaps)}; answered: {', '.join(answered_shapes) or 'none'}"
        commands.pop("spot-scarcity-risk", None)
    if unread_shapes and not region_withheld:
        limitations.append(
            f"spot-scarcity-risk read {SPOT_MAX_SHAPES} of this cluster's "
            f"{len(valid_shapes)} distinct Spot machine shapes; the rest were not "
            f"measured: {', '.join(unread_shapes)}"
        )
    if invalid_shape_owners and not region_withheld:
        limitations.append(
            f"spot-scarcity-risk was not measured for Spot requests whose "
            f"machine type is not a valid machine type name: {', '.join(invalid_shape_owners)}"
        )
    if unqueryable and not region_withheld:
        limitations.append(
            f"spot-scarcity-risk could not be measured for Spot requests that "
            f"name no machine type, which `capacity-history` has no way to "
            f"query: {', '.join(unqueryable)}"
        )
    if not shapes and not autopilot and not pools_readable:
        # The node pools were not read, so "nothing here requests Spot" is
        # not something this run knows -- whether or not a ComputeClass also
        # named a family-only Spot request, which says nothing about the pools.
        unevaluated["spot-scarcity-risk"] = (
            "no ComputeClass names a Spot machine type and the node pools could "
            "not be read, so whether a Spot node pool exists is unknown"
        )
    elif not shapes and unqueryable:
        # Spot is requested, by family only, so the check applies and was not
        # measured. Filed like the branch above, because the limitation alone
        # left the slug in no bucket `finish` checks, and a document declaring
        # it not applicable published complete.
        unevaluated["spot-scarcity-risk"] = (
            f"every Spot request on this cluster names a machine family but no "
            f"machine type, which `capacity-history` cannot query: {', '.join(unqueryable)}"
        )
    elif not shapes:
        # No command to record, so §6 would otherwise read the missing record as
        # a check nobody ran. Declared not-applicable for the same reason the
        # Autopilot branch above declares one: it is a fact already in hand.
        if unpinned:
            reason = (
                f"Every Spot request on this cluster leaves the machine shape "
                f"entirely to GKE ({', '.join(unpinned)}), so no shape can be "
                f"scarce for it — every family is available to it, which is "
                f"what this check tests for."
            )
        elif inert:
            # Says nothing about whether the class could provision, because it
            # can: a ComputeClass's own `nodePoolAutoCreation.enabled: true`
            # drives node creation independently of the cluster-level
            # auto-provisioning flag. An earlier version of this string
            # asserted the opposite -- "a Standard cluster with
            # auto-provisioning off, so no node can be created through it" --
            # and the fleet disproves it: `spot-capacity-test` has NAP off,
            # and on 2026-09-05 the GKE service agent still created
            # `nap-e2-standard-2-spot-rbu9q0zw` there to place a pod that
            # selected `autopilot-spot`. The check does not need the claim
            # either way; what makes it inapplicable is that no shape was
            # named, so keep the reason to what was actually read. That rules
            # out "nothing requests Spot" and "GKE's pre-installed" as well:
            # neither the workloads nor the class's origin were read, and a
            # hand-authored pod-family Spot class lands here too.
            reason = (
                f"The only Spot priority on this cluster is in {', '.join(inert)}, "
                f"which names no machine family or machine type, so there is no "
                f"shape to ask `capacity-history` about."
            )
        else:
            reason = (
                "No ComputeClass priority or node pool on this cluster requests "
                "Spot capacity, so there is no Spot machine shape to ask "
                "`capacity-history` about."
            )
        not_applicable.append({"check": "spot-scarcity-risk", "reason": reason})

    # §3.14: separate chunked CapacityBuffer read outside the main dump gate so
    # clusters earlier than GKE 1.35.2 without the CRD map cleanly to
    # `checks_not_applicable` instead of failing the cluster dump gate.
    cb_argv = ["kubectl", "get", CAPACITY_BUFFER_RESOURCE, "-A", KUBECTL_CHUNK_SIZE_ARG, "-o", "json"]
    cb_parsed, cb_result = run_and_gate(cb_argv, run=run, env=env)
    cb_command = f"KUBECONFIG={kubeconfig} {shlex.join(cb_argv)}"
    if isinstance(cb_parsed, dict) and isinstance(cb_parsed.get("items"), list):
        commands[CAPACITY_BUFFER_CHECK] = _record(cb_command, cb_result)
        now_utc = _utcnow()
        for item in cb_parsed["items"]:
            if not isinstance(item, dict) or item.get("kind") not in (None, CAPACITY_BUFFER_KIND):
                continue
            if standard_excluded(item):
                continue
            hit = check_capacity_buffer_not_ready(item, now=now_utc)
            if hit:
                candidates.append(_emit(CAPACITY_BUFFER_CHECK, {**hit, "command": cb_command}))
    elif cb_result.rc != TIMEOUT_RC and cb_result.rc != 0 and _is_resource_type_absent(cb_result.stderr):
        not_applicable.append(
            {
                "check": CAPACITY_BUFFER_CHECK,
                "reason": CAPACITY_BUFFER_NOT_APPLICABLE_REASON,
            }
        )
    else:
        cb_stderr = cb_result.stderr.strip()[:STDERR_EXCERPT_CHARS] or "no stderr"
        cb_failure = (
            f"`kubectl get {CAPACITY_BUFFER_RESOURCE} -A` returned output that is not a JSON list of {CAPACITY_BUFFER_KIND} objects (rc=0) — {cb_stderr}"
            if cb_result.rc == 0
            else f"`kubectl get {CAPACITY_BUFFER_RESOURCE} -A` failed (rc={cb_result.rc}) — {cb_stderr}"
        )
        unevaluated[CAPACITY_BUFFER_CHECK] = cb_failure
        limitations.append(f"{CAPACITY_BUFFER_CHECK} could not be measured on this cluster: {cb_failure}")

    entry = {
        "name": target, "project": project, "location": location, **mode,
        "outcome": COLLECTED_OUTCOME,
        "commands": [{"check": slug, **record} for slug, record in commands.items()],
        "candidates": candidates,
    }
    if cluster.get(kcc_health.ADDON_FIELD):
        # Read first by the Config Connector read after the sweep.
        entry[kcc_health.ADDON_FIELD] = True
    reserved_pools = [{**reserved, "command": pools_record["command"]} for pool in node_pools for reserved in [reserved_pool(pool, project)] if reserved]
    if reserved_pools:
        entry[RESERVED_POOLS_KEY] = reserved_pools
    if reserved_classes:
        entry[RESERVED_CLASSES_KEY] = reserved_classes
    if include_dr_snapshot:
        entry[DR_CLUSTER_SNAPSHOT_KEY] = {
            "node_pools": node_pools if pools_readable else [],
            "live_node_counts": live_node_count_by_pool,
            "pools_readable": pools_readable,
            "autopilot": autopilot,
        }
    if reservation_sign_groups is not None:
        entry[RESERVATION_SIGN_GROUPS_KEY] = reservation_sign_groups
    if not_applicable:
        entry["checks_not_applicable"] = not_applicable
    if unevaluated:
        entry["checks_unevaluated"] = [
            {"check": slug, "reason": reason} for slug, reason in sorted(unevaluated.items())
        ]
    if limitations:
        entry["limitations"] = "; ".join(limitations)
    return entry


def collect_project(
    project: str,
    cluster_regions: set[str],
    *,
    run: RunFn,
    scope_projects: frozenset[str] | None = None,
    scope_numbers: Callable[[frozenset[str]], ScopeNumbers] | None = None,
    pool_families: dict[str, set[str]] | None = None,
    quota_unread_reason: str | None = None,
) -> dict | None:
    """One project's own reads: its reservations and its regional quotas.
    `scope_projects` is the install's declared scope (`shared_reservation_scope`),
    which a shared reservation's consumers are split against, and
    `scope_numbers` the run's `ScopeNumberLookup` for consumers named by
    number. `pool_families` (`pool_families_by_region`) names the machine
    families each region's node pools run, so a family whose quota the
    region's read does not list is named in `notes`. `quota_unread_reason`
    is a merge's (`merge_records`): no regional quota is read, and
    quota-exhaustion-risk is unevaluated for that reason."""
    res_argv = reservations_argv(project)
    reservations, res_result = run_and_gate(res_argv, run=run)
    if not cluster_regions and reservations is None and _api_disabled(res_result) and refusal_names_project(project, res_result.stderr, run=run):
        # No Compute Engine and no cluster: no reservation or regional quota
        # can exist here, so there is no target. A row reporting the failed
        # read would make every such project a coverage gap.
        log(f"{project}: Compute Engine API is not enabled; no project-scoped check applies")
        return None

    quota_records: dict[str, dict] = {}
    quota_candidates: list[dict] = []
    failed_regions: list[str] = []
    unmeasured_families: list[str] = []
    # Sorted so the recorded command, and the order of any limitation, is the
    # same on every run.
    for region in sorted(cluster_regions) if quota_unread_reason is None else []:
        q_argv = region_quotas_argv(project, region)
        quotas, result, failure_detail = fetch_region_quotas(project, region, run=run)
        if quotas is None:
            failed_regions.append(f"{region} (rc={result.rc}: {failure_detail})")
            continue
        quota_records[region] = _record(shlex.join(q_argv), result)
        unmeasured = unmeasured_family_quotas(quotas, (pool_families or {}).get(region, set()))
        if unmeasured:
            unmeasured_families.append(
                FAMILY_QUOTA_UNMEASURED_NOTE.format(
                    families=FAMILY_LIST_SEPARATOR.join(unmeasured),
                    region=region,
                    metrics=FAMILY_LIST_SEPARATOR.join(f"{f}{FAMILY_CPU_QUOTA_SUFFIX}" for f in unmeasured),
                )
            )
        for quota in quotas:
            for hit in [check_quota(quota, region)]:
                if hit:
                    hit["command"] = shlex.join(q_argv)
                    quota_candidates.append(_emit("quota-exhaustion-risk", hit))

    name = f"{PROJECT_TARGET_PREFIX}{project}"
    unevaluated: dict[str, str] = {}
    limitations: list[str] = []
    # rc 0 with output that is not a list of objects -- an object, a string
    # element, or text that does not parse -- is a read that did not answer,
    # as the siblings in `collect_cluster` treat it: iterating nothing would
    # record the check as run and clean.
    reservations_read = object_list(reservations) is not None
    if not reservations_read:
        reservations_failure = (
            "`gcloud compute reservations list` returned output that is not a JSON list of reservations (rc=0) — "
            if res_result.rc == 0
            else f"`gcloud compute reservations list` failed (rc={res_result.rc}) — "
        ) + (res_result.stderr.strip()[:STDERR_EXCERPT_CHARS] or "no stderr")
        unevaluated["reservation-mismatch-risk"] = reservations_failure
        limitations.append(f"reservation-mismatch-risk's idle-capacity form could not be measured: {reservations_failure}")
    if failed_regions:
        # A region that failed is a region nobody checked. Recording the check
        # as run on the strength of the regions that answered published an
        # all-clear for it, because the document path carries `limitations`
        # only for a check the collector lists unevaluated. So one failed
        # region makes the check unevaluated; the answered regions' findings
        # are still filed.
        answered = f"; answered: {', '.join(quota_records)}" if quota_records else ""
        unevaluated["quota-exhaustion-risk"] = f"regional quota reads failed: {', '.join(failed_regions)}{answered}"
        limitations.append(f"quota-exhaustion-risk could not read these regions: {', '.join(failed_regions)}")
    if quota_unread_reason is not None and cluster_regions:
        unevaluated["quota-exhaustion-risk"] = quota_unread_reason

    commands = []
    candidates = []
    if reservations_read:
        commands.append({"check": "reservation-mismatch-risk", **_record(shlex.join(res_argv), res_result)})
        for reservation in reservations:
            # §3.10 does not flag non-production.
            if is_non_production(reservation.get("name", ""), reservation.get("resourceLabels")):
                continue
            for hit in [check_reservation(reservation, scope_projects, scope_numbers, owner=project)]:
                if hit:
                    if hit.pop(NUMBERS_READ_KEY, False):
                        hit["command"] = f"{shlex.join(res_argv)}{CHAIN_SEPARATOR}{PROJECT_NUMBER_READ_SHOWN}"
                    candidates.append(_emit("reservation-mismatch-risk", hit))
    if quota_records and not failed_regions:
        commands.append({"check": "quota-exhaustion-risk", **next(iter(quota_records.values()))})
    candidates.extend(quota_candidates)

    entry = {
        "name": name,
        "project": project,
        "location": "global",
        "outcome": COLLECTED_OUTCOME,
        "commands": commands,
        "candidates": candidates,
    }
    if reservations_read:
        entry[RESERVATION_ZONES_KEY] = reservation_zones(reservations)
    if not cluster_regions:
        # The quota reads are per cluster region, so with no cluster there
        # is none to make. Declared, because a check that neither ran nor
        # was declared counts as a coverage gap and pins every run partial.
        entry["checks_not_applicable"] = [
            {"check": "quota-exhaustion-risk", "reason": NO_CLUSTER_QUOTA_REASON.format(project=project)}
        ]
    if unevaluated:
        entry["checks_unevaluated"] = [
            {"check": slug, "reason": reason} for slug, reason in sorted(unevaluated.items())
        ]
    if limitations:
        entry["limitations"] = "; ".join(limitations)
    if unmeasured_families:
        # A note, not a limitation: `regions describe` will never list these
        # metrics, so as a limitation it would mark every such run partial
        # for good (`audit_report.coverage_gaps`). `finish` adopts the note.
        entry[NOTES_KEY] = "; ".join(unmeasured_families)
    return entry


def shared_reservation_scope(cli_project: str | None) -> frozenset[str] | None:
    """The projects a shared reservation's consumers count as inside the fleet
    against: the install's declared scope, the members it could read, the
    ones it could not (`--scope-unread`), and the declared Shared VPC hosts
    the sweep does not cover (`--scope-network-hosts`), which are all inside
    it.
    None, so the consumers are listed unsplit, when the sweep is not the
    declared scope as the fleet_scope tool handed it: no scope declared, the
    flags missing, a `--project` run, or the unresolved-scope row, under which
    the members are what is unknown (`DeclaredScope.sweep_is_declared`).

    Which reservations are read is another matter: a host's own are read only
    when `spec.scope.projects` lists it, since `spec.scope.sharedVpcHosts`
    sweeps the host's service projects and not the host."""
    if not declared_scope.sweep_is_declared(cli_project):
        return None
    return frozenset(declared_scope.projects or ()) | frozenset(p for p, _ in declared_scope.unread) | frozenset(declared_scope.network_hosts)


def _before(deadline: float) -> bool:
    return time.monotonic() < deadline


def _only_a_scope_note(entry: dict, project: str | None) -> bool:
    """Whether a target's error is the discovery entry's note on what a run
    skipped -- a `--project` scope, a filtered listing, or the declared
    projects the install could not read -- rather than a failure that explains
    why nothing was collected."""
    if entry.get("name") != UNENUMERATED_PROJECTS_TARGET:
        return False
    return bool(project) or entry["error"].startswith(FILTERED_LISTING_NOTE) or entry["error"].startswith(fleet_scope_args.DECLARED_SCOPE_NOTE_PREFIX)


def collect_fleet(
    project: str | None = None,
    *,
    run: RunFn = default_run,
    max_workers: int | None = None,
    project_budget_s: float = PROJECT_READ_DEADLINE_S,
    dr_region: str | None = None,
    primary_region: str | None = None,
    knowledge_dir: Path | str | None = None,
) -> dict:
    max_workers = max_workers or broker_admission.sweep_width()
    started_at = time.strftime(MANIFEST_TIMESTAMP_FORMAT, time.gmtime())
    # The clock starts before discovery, as `fleet_waste.py`'s does: a slow
    # `projects list` spends the same terminal timeout the reads do.
    deadline = time.monotonic() + project_budget_s
    run = _region_describing_once(_advising_once(_describing_once(run)))

    def failed(error: str) -> dict:
        # The manifest contract's top-level `error`: a run that enumerated
        # nothing says so rather than emitting an empty `clusters` array,
        # which reads as an empty fleet. `main` exits non-zero on it.
        return {
            "version": MANIFEST_VERSION,
            "checks_revision": CHECKS_REVISION,
            "audit": AUDIT_ID,
            "started_at": started_at,
            "finished_at": time.strftime(MANIFEST_TIMESTAMP_FORMAT, time.gmtime()),
            "error": error,
            "clusters": [],
        }

    try:
        projects, partial_discovery = get_target_projects(project, run=run)
    except NoProjectInScope as exc:
        return failed(str(exc))

    # One `clusters list` per project, in the pool: discovery names every
    # project the credential sees, which on an organisation-wide one is
    # hundreds, and one at a time that is minutes before a cluster is read.
    deadline_error = lambda p: PROJECT_DEADLINE_ERROR.format(budget=int(project_budget_s), project=p)

    def enumerate_or_error(p: str) -> tuple[list[dict], list[dict], str | None] | str:
        if not _before(deadline):
            return deadline_error(p)
        try:
            return (*enumerate_clusters(p, run=run), None)
        except IncompleteEnumeration as exc:
            # The clusters that arrived are audited; the project's own reads
            # are not, because a reservation a silent zone's cluster consumes
            # would read as unused.
            return exc.running, exc.not_running, str(exc)[:ERROR_EXCERPT_CHARS]
        except RuntimeError as exc:
            log(f"{p}: cluster enumeration failed, no clusters known from this project: {exc}")
            return str(exc)[:ERROR_EXCERPT_CHARS]
        except Exception as exc:  # noqa: BLE001 — see crashed_project_error
            return crashed_project_error(p, exc)

    enumerated: dict[str, tuple[list[dict], list[dict], str | None] | str] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(len(projects), max_workers))) as pool:
        # Started in a fresh order each run, so a deadline that cuts the list
        # short leaves a different tail unread each week rather than the same
        # projects forever.
        futures = {pool.submit(enumerate_or_error, p): p for p in random.sample(projects, len(projects))}
        for future in as_completed(futures):
            enumerated[futures[future]] = future.result()
    enumeration_failed = {p: r for p, r in enumerated.items() if isinstance(r, str)}
    discovery_entries = (
        [{"name": UNENUMERATED_PROJECTS_TARGET, "project": "", "location": "global", "outcome": GATE_FAILED_OUTCOME, "error": partial_discovery[:ERROR_EXCERPT_CHARS]}]
        if partial_discovery
        else []
    )
    if len(enumeration_failed) == len(projects):
        # Nothing was read anywhere, which is the same run a single failed
        # project used to be. One project quoted, the rest counted: a
        # credential that expired across two hundred projects would
        # otherwise produce an error nobody can read as a one-line summary.
        # A failed `projects list` is named too: it is why the run held only
        # the active project, as the nothing-collected path below says.
        first = projects[0]
        error = f"{len(projects)} project(s) could not be listed or were not reached; first, {first}: {enumeration_failed[first]}"
        explaining = [e for e in discovery_entries if not _only_a_scope_note(e, project)]
        if explaining:
            error += DISCOVERY_FAILED_SUFFIX.format(error=explaining[0]["error"])
        return failed(error)

    clusters: list[dict] = []
    not_running: list[dict] = []
    for p in projects:
        if p in enumeration_failed:
            continue
        clusters.extend(enumerated[p][0])
        not_running.extend(enumerated[p][1])
        if enumerated[p][2]:
            enumeration_failed[p] = enumerated[p][2]
    not_running_dr_clusters: list[dict] = []
    for entry in not_running:
        dr_meta = entry.pop(DR_NOT_RUNNING_CLUSTER_KEY, None)
        if isinstance(dr_meta, dict) and dr_meta.get("name"):
            not_running_dr_clusters.append(dr_meta)
    readable = [p for p in projects if p not in enumeration_failed]

    consumer_scope = shared_reservation_scope(project)
    consumer_numbers = (
        ScopeNumberLookup(consumer_scope, frozenset(p for p, _ in declared_scope.unread), run, deadline) if consumer_scope is not None else None
    )

    # A quota or a reservation belongs to a project rather than to a cluster,
    # and a project with no cluster can still hold a reservation nobody uses
    # (§3.10), so every readable project gets its project-scoped reads. They
    # need nothing the cluster reads produce, so they share the cluster pool
    # and are submitted first, while the deadline still admits them.
    def project_or_skip(p: str) -> tuple[dict | None] | str | None:
        if not _before(deadline):
            return None
        # Both halves: a DEGRADED or PROVISIONING cluster is not audited, but
        # it still sits in a region whose quota it draws on, and a project
        # whose only cluster is not running does not hold "no cluster".
        regions = {region_of(c["location"]) for c in (*enumerated[p][0], *enumerated[p][1]) if c.get("location")}
        try:
            return (
                collect_project(
                    p,
                    regions,
                    run=run,
                    scope_projects=consumer_scope,
                    scope_numbers=consumer_numbers,
                    pool_families=pool_families_by_region(enumerated[p][0]),
                ),
            )
        except Exception as exc:  # noqa: BLE001 — see crashed_project_error
            return crashed_project_error(p, exc)

    # The shared kubeconfig directory, made usable once before the pool opens
    # (`collect.usable_kubeconfig_dir`, the one rule): the first wave's threads
    # would otherwise race one another's move-aside and log it as a refusal.
    if clusters:
        from collect import usable_kubeconfig_dir  # noqa: PLC0415 -- the one rule for the shared directory, in collect.py

        shared_note = usable_kubeconfig_dir(KUBECONFIG_DIR)
        if shared_note:
            log(f"{KUBECONFIG_DIR}: {shared_note}")

    dr_parity_requested = bool(
        (dr_region and dr_region.strip())
        or (knowledge_dir is not None and str(knowledge_dir).strip())
    )
    knowledge_pairs = parse_knowledge_dr_pairs(knowledge_dir) if dr_parity_requested else []
    dr_parity_active = bool(
        dr_parity_requested
        and resolve_dr_pairs(
            [*clusters, *not_running_dr_clusters],
            dr_region=dr_region,
            primary_region=primary_region,
            knowledge_pairs=knowledge_pairs,
        )
    )

    cluster_entries = [None] * len(clusters)
    project_reads: dict[str, tuple[dict | None] | str | None] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        project_futures = {pool.submit(project_or_skip, p): p for p in random.sample(readable, len(readable))}
        futures = {
            pool.submit(collect_cluster, c, run=run, include_dr_snapshot=dr_parity_active): i
            for i, c in enumerate(clusters)
        }
        for future in as_completed(project_futures):
            project_reads[project_futures[future]] = future.result()
        for future in as_completed(futures):
            index = futures[future]
            try:
                cluster_entries[index] = future.result()
            except Exception as exc:  # noqa: BLE001 — see crashed_entry
                cluster_entries[index] = crashed_entry(clusters[index], exc)

    project_entries: list[dict] = []
    for p in readable:
        read = project_reads.get(p)
        if read is None:
            enumeration_failed[p] = deadline_error(p)
        elif isinstance(read, str):
            enumeration_failed[p] = read
        elif read[0]:
            if not enumerated[p][0] and not enumerated[p][1]:
                read[0][CLUSTERS_LISTED_KEY] = 0
            project_entries.append(read[0])

    failed_entries = [
        {"name": f"{PROJECT_TARGET_PREFIX}{p}", "project": p, "location": "global", "outcome": GATE_FAILED_OUTCOME, "error": enumeration_failed[p]}
        for p in projects
        if p in enumeration_failed
    ]

    returned_clusters = [e for e in cluster_entries if e]
    dr_snapshots_by_target: dict[str, dict] = {}
    for cluster_entry in returned_clusters:
        snapshot = cluster_entry.pop(DR_CLUSTER_SNAPSHOT_KEY, None)
        if isinstance(snapshot, dict):
            dr_snapshots_by_target[str(cluster_entry.get("name") or "")] = snapshot
    zones_by_project = {e["project"]: e.pop(RESERVATION_ZONES_KEY) for e in project_entries if RESERVATION_ZONES_KEY in e}
    for cluster_entry in returned_clusters:
        file_reserved_pools(cluster_entry, zones_by_project, frozenset(projects))
        file_reserved_classes(cluster_entry, zones_by_project, frozenset(projects))
    entries = returned_clusters + project_entries + failed_entries + not_running + discovery_entries
    # An unreachable cluster evaluated no check, so it leaves `scope.clusters`
    # as empty as no cluster at all; a gate-failed one stays eligible, since
    # §3's manual retry can still bring it into scope.
    read_clusters = [e for e in returned_clusters if e.get("outcome") != UNREACHABLE_OUTCOME]
    if not read_clusters and not project_entries:
        # Every target left is one §2 sends straight to `scope.skipped` -- an
        # unlisted or unreached project, a cluster not running -- and `finish`
        # rejects an empty `scope.clusters`, so this is the top-level `error`
        # rather than a manifest nothing can be built from.
        # The `--project` note and a filtered listing's note are errors only in
        # form: each says what this run did not look at, never why what it did
        # look at yielded nothing. A `projects list` that failed is a real
        # failure, so it stays eligible.
        first = next(
            (e for e in entries if e.get("error") and not _only_a_scope_note(e, project)),
            None,
        )
        return failed(NOTHING_COLLECTED_ERROR.format(count=len(projects), first=f"{first['name']}: {first['error']}" if first else NO_TARGET_REASON))

    manifest = {
        "version": MANIFEST_VERSION,
        "checks_revision": CHECKS_REVISION,
        "audit": AUDIT_ID,
        "started_at": started_at,
        "finished_at": time.strftime(MANIFEST_TIMESTAMP_FORMAT, time.gmtime()),
        "clusters": entries,
    }
    if dr_parity_active:
        cluster_entries_by_target = {str(e.get("name") or ""): e for e in returned_clusters}
        enriched_clusters: list[dict] = []
        for cluster in clusters:
            target = target_name(cluster["project"], cluster["location"], cluster["name"])
            snap = dr_snapshots_by_target.get(target) or {}
            c_entry = cluster_entries_by_target.get(target) or {}
            collected_ok = c_entry.get("outcome") == COLLECTED_OUTCOME
            node_pools = snap.get("node_pools") if collected_ok else []
            pools_readable_flag = bool(collected_ok and snap.get("pools_readable"))
            enriched_clusters.append(
                {
                    **cluster,
                    "node_pools": node_pools or [],
                    "live_node_counts": snap.get("live_node_counts") if collected_ok else None,
                    "pools_readable": pools_readable_flag,
                    "autopilot": bool(snap.get("autopilot", cluster.get("autopilot"))),
                    "outcome": c_entry.get("outcome", ""),
                    "error": c_entry.get("error", ""),
                }
            )
        enriched_clusters.extend(not_running_dr_clusters)
        manifest[DR_PARITY_REPORT_KEY] = collect_dr_region_parity(
            clusters=enriched_clusters,
            dr_region=dr_region,
            primary_region=primary_region,
            knowledge_pairs=knowledge_pairs,
            run=run,
            deadline=deadline,
            swept_projects=frozenset(projects),
        )
    return manifest


def swept_kubeconfig(entry: dict) -> Path:
    """The kubeconfig `fetch_credentials` wrote for a `collected` entry, so
    the Config Connector read (`kcc_health`) does not fetch it again."""
    return kubeconfig_path(str(entry.get("project") or ""), str(entry.get("name") or "").rpartition("/")[2], str(entry.get("location") or ""))


# --------------------------------------------------------------------------- #
# Profile work: a cluster child's record and the parent's merge (#10268)
# --------------------------------------------------------------------------- #
#
# On the fleet-audit profile no task reads the whole fleet. Each `cluster`
# child reads its own cluster with `collect_cluster` and prints one sealed
# record (`--cluster-record`): the manifest entry the sweep would hold for it,
# with the Config Connector read the sweep makes after it. One child per
# project also carries the project's own `reservations list`
# (`--project-reads`), the one project read the broker admits under a
# cluster target. The parent (`--merge-records`) reads nothing: it runs the
# project half on those reads, files §3.10(b)/(d) over every cluster as the
# sweep does after its sweep, and prints the sweep's manifest shape, so
# `audit_report.py precheck` and `finish --manifest-file` read it unchanged.
# fleet_drift.py's split is the pattern; its comment says why a record is
# sealed with its own digest.
#
# The region-level reads, spot-scarcity-risk's `capacity-history --region`
# and quota-exhaustion-risk's `regions describe`, are not made under a cluster
# target until #10272 settles where they go: both checks are recorded as
# unevaluated, never as clean. The shared-reservation consumers' project
# numbers (`ScopeNumberLookup`, a `projects describe` of other projects) are
# not read either, so a shared reservation's excerpt names them unresolved.

CLUSTER_RECORD_KIND = "fleet-stockout-cluster-record"
CLUSTER_RECORD_VERSION = 1
# The line a record is printed on starts with this, so a parent finds it in a
# child's result whatever prose surrounds it.
CLUSTER_RECORD_PREFIX = "FLEET_STOCKOUT_RECORD "
# The longest record line a child prints and a parent reads. The gateway cuts
# a child's whole result at 64 KiB, and the record shares that result with the
# child's own prose and the worker's framing, so the line is held to 60 KiB to
# leave room for them. A child whose line would be longer prints a record that
# says so.
RECORD_MAX_CHARS = 60 * 1024
RECORD_TOO_LARGE_ERROR = "record too large"
# `<project>/<location>/<cluster>`, each segment a DNS-1123 label, as
# fleet_drift.RECORD_TARGET holds it.
_RECORD_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
RECORD_TARGET = re.compile(rf"\A(?:[a-z0-9.-]+:)?{_RECORD_LABEL}/{_RECORD_LABEL}/{_RECORD_LABEL}\Z")
# The keys a record holds, besides its digest.
RECORD_KEYS = frozenset({
    "kind", "version", "checks_revision", "target", "project", "error", "entry",
    "config_connector_read", "project_reads", "project_reads_dropped", "listing_error",
})
# A command a record carries once: the object dump is the record of most
# checks, and a later check's entry names the earlier one under this key
# rather than repeating ~1 KB of command.
RECORD_SAME_AS_KEY = "same_as"
RECORD_COMMAND_KEYS = frozenset({"check", "command", "rc", "duration_s", "output_sha256"})
RECORD_CANDIDATE_KEYS = frozenset({
    "check", "namespace", "object", "severity", "excerpt", "impact", "needs_triage", "impact_authoritative", "command",
})
RECORD_KCC_FIELDS = (kcc_health.UNREADY_FIELD, kcc_health.UNREAD_FIELD, kcc_health.KINDS_READ_FIELD)
RECORD_ENTRY_KEYS = frozenset({
    "name", "project", "location", "autopilot", "has_nap", "outcome", "commands", "candidates",
    "limitations", "checks_not_applicable", "checks_unevaluated", kcc_health.ADDON_FIELD,
    RESERVED_POOLS_KEY, RESERVED_CLASSES_KEY, RESERVATION_SIGN_GROUPS_KEY, *RECORD_KCC_FIELDS,
})
RECORD_NOT_COLLECTED_ENTRY_KEYS = frozenset({
    "name", "project", "location", "autopilot", "has_nap", "outcome", "error", kcc_health.CLUSTER_STATUS_FIELD,
})
RECORD_OUTCOMES = frozenset({COLLECTED_OUTCOME, UNREACHABLE_OUTCOME, GATE_FAILED_OUTCOME})
RECORD_RESERVED_POOL_KEYS = frozenset({"pool", "zones", "reservations", RESERVED_POOL_GROUPS_KEY, "command"})
RECORD_RESERVED_CLASS_KEYS = frozenset({"class", "rule", "reservations", "command"})
RECORD_PROJECT_READS_KEYS = frozenset({"reservations"})
# A child whose project reads would not fit under RECORD_MAX_CHARS sets
# `project_reads_dropped` and carries `project_reads` null; the merge reports
# the project's gap with this reason (fleet_waste's record has the same key).
PROJECT_READS_TOO_LARGE = "the project's reservations read was too large for the record"
RECORD_READ_KEYS = frozenset({"argv", "rc", "stdout", "stderr", "duration_s", "output_sha256"})
RECORD_KCC_REASONS = (kcc_health.READ_BY_FLAG, kcc_health.READ_IN_FLIGHT)
# Why the region-level checks are unevaluated on profile work (#10272).
REGION_READ_UNDECIDED_REASON = "region-level read under a cluster target is undecided (#10272)"
# The project half a merge evaluates from a --project-reads child.
PROJECT_RESERVATION_CHECK = "reservation-mismatch-risk"
# The checks a cluster's entry answers for. quota-exhaustion-risk is read
# per project (`collect_project`), so only a project's entry holds it; every
# other check `collect_cluster` records, on every path, as a command or in
# `checks_not_applicable` or `checks_unevaluated`. The merge files any of
# these a record's collected entry leaves out as unevaluated, so a cluster
# whose record says nothing of a check never reads as clean for it.
PROJECT_ONLY_CHECKS = frozenset({"quota-exhaustion-risk"})
CLUSTER_CHECKS = frozenset(IMPACT) - PROJECT_ONLY_CHECKS
UNACCOUNTED_CHECK_REASON = "the cluster's record doesn't account for this check"
NO_PROJECT_READS_REASON = (
    "no cluster child of project {project} carried the project's reads (--project-reads), so its "
    "reservations were not read"
)
SEVERAL_PROJECT_READS_REASON = (
    "{count} cluster children of project {project} carried the project's reads (--project-reads), "
    "where exactly one must, so none was used"
)
# A declared project no cluster child was delegated for: nothing reads its
# reservations under a cluster target (#6667).
REFUSED_PROJECT_READS_REASON = "the project reads record from {target} was refused: {reason}"
INCOMPLETE_LISTING_REASON = (
    "the clusters list of the child that carried the project's reads ({target}) was incomplete, so a "
    "reservation a silent zone's cluster consumes would read as unused: {error}"
)
# Without --scope-projects the merge does not know the run's projects: a
# project with no cluster, which the sweep reads for its reservations, has no
# child, and a reservation it owns is compared with nothing.
NO_DECLARED_SCOPE_REASON = (
    "the merge was given no declared scope (--scope-projects), so the reservations of a project with "
    "no cluster were not read, and an idle one there or a pool's reservation it owns went unchecked"
)
# Without --scope-projects the merge read only the projects its records name,
# as a sweep run with --project does: the run's own row says so.
NO_DECLARED_SCOPE_ERROR = (
    "no declared scope (--scope-projects): the merge read only the projects its cluster records name, "
    "so a project with no delegated cluster was not enumerated"
)
# The merge sees only the clusters it delegated: nothing tells it they are
# all of the project's, so a reservation a cluster it was not given consumes
# would read as unused. Until the parent hands it the project's cluster list
# (--cluster-set, #10284), the project's reservation comparison is
# unevaluated rather than filed over a set that may be short, and its idle
# reservation candidates are withheld.
CLUSTER_SET_UNCONFIRMED_REASON = (
    "the merge cannot confirm its records cover every cluster of project {project} (no cluster list "
    "is given to it yet, #10284), so a reservation a cluster outside them consumes would read as unused"
)
NO_CLUSTER_TARGET_REASON = (
    "project {project} has no cluster, so no cluster child read its reservations; a project with no "
    "cluster has no target on profile work (#6667)"
)


def _canonical(value: object) -> str:
    # allow_nan=False: NaN and Infinity aren't JSON, and a record holding one
    # is refused (`_refuse_constant`), never sealed.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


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
        "config_connector_read": False,
        "project_reads": None,
        "project_reads_dropped": False,
        "listing_error": None,
    }


def _record_entry(entry: dict) -> dict:
    """The manifest entry as a record carries it: a candidate's `impact` left
    off when it is `IMPACT[check]`, which the merge writes back, and each
    repeated command named once (RECORD_SAME_AS_KEY). `_restored_entry` undoes
    both."""
    out = dict(entry)
    if isinstance(out.get("candidates"), list):
        out["candidates"] = [
            {k: v for k, v in c.items() if k != "impact"}
            if c.get("impact") == IMPACT.get(c.get("check")) and not c.get("impact_authoritative")
            else c
            for c in out["candidates"]
        ]
    if isinstance(out.get("commands"), list):
        first: dict[str, str] = {}
        commands = []
        for command in out["commands"]:
            key = _canonical({k: v for k, v in command.items() if k != "check"})
            if key in first:
                commands.append({"check": command["check"], RECORD_SAME_AS_KEY: first[key]})
            else:
                first[key] = command["check"]
                commands.append(command)
        out["commands"] = commands
    return out


def _restored_entry(entry: dict) -> dict:
    """A record's entry as the sweep holds it: each command named by
    RECORD_SAME_AS_KEY written out, and each candidate's `impact` back where
    `_emit` puts it."""
    if entry.get("outcome") != COLLECTED_OUTCOME:
        return entry
    by_check: dict[str, dict] = {}
    commands = []
    for command in entry["commands"]:
        if RECORD_SAME_AS_KEY in command:
            command = {"check": command["check"], **{k: v for k, v in by_check[command[RECORD_SAME_AS_KEY]].items() if k != "check"}}
        else:
            by_check[command["check"]] = command
        commands.append(command)
    entry["commands"] = commands
    candidates = []
    for candidate in entry["candidates"]:
        if "impact" in candidate:
            candidates.append(candidate)
            continue
        restored = {}
        for key, value in candidate.items():
            restored[key] = value
            if key == "excerpt":
                restored["impact"] = IMPACT[candidate["check"]]
        candidates.append(restored)
    entry["candidates"] = candidates
    return entry


def _read_for_record(argv: list[str], result: Run) -> dict:
    """One read as a record carries it, under the argv it was asked with.
    JSON output is re-encoded compactly (gcloud indents it), with the digest
    of the output as printed, which is what the sweep's `commands` record."""
    stdout = result.stdout
    if stdout.strip():
        try:
            stdout = json.dumps(json.loads(stdout), separators=(",", ":"))
        except ValueError:
            stdout = result.stdout
    return {
        "argv": list(argv),
        "rc": result.rc,
        "stdout": stdout,
        "stderr": result.stderr,
        "duration_s": round(result.duration_s, 2),
        "output_sha256": output_digest(result.stdout),
    }


def _run_from_record(read: dict) -> Run:
    return Run(list(read["argv"]), read["rc"], read["stdout"], read["stderr"], float(read["duration_s"]))


def cluster_record(
    project: str,
    location: str,
    cluster: str,
    *,
    run: RunFn = default_run,
    project_reads: bool = False,
    config_connector: str | bool = False,
    started: float | None = None,
) -> dict:
    """One cluster's record, for the parent's merge (unsealed: `seal_record`).

    A `cluster` child's broker holds `clusters list` to the child's own
    cluster; the record keeps only the named one either way. A cluster the
    listing returns as not running is recorded as the sweep records it.
    `config_connector` is `kcc_health.read_reason`'s answer: when set, the
    Config Connector read the sweep makes after its sweep is made here, on
    this cluster, inside the budget that starts at `started`."""
    run = _describing_once(run)
    target = target_name(project, location, cluster)
    body = _empty_record(project, target)
    listing_error: str | None = None
    running: list[dict] = []
    not_running: list[dict] = []
    try:
        running, not_running = enumerate_clusters(project, run=run)
    except IncompleteEnumeration as exc:
        # A zone that did not answer is another cluster's loss, not this one's.
        running, not_running, listing_error = exc.running, exc.not_running, str(exc)
    except RuntimeError as exc:
        listing_error = str(exc)
    mine = [c for c in running if c.get("name") == cluster and (c.get("location") or "") == location]
    stopped = [e for e in not_running if e.get("name") == target]
    entry: dict | None = None
    if mine:
        try:
            entry = collect_cluster(mine[0], run=run, region_reads=False)
        except Exception as exc:  # noqa: BLE001 -- see crashed_entry
            entry = crashed_entry(mine[0], exc)
    elif stopped:
        entry = {k: v for k, v in stopped[0].items() if k != DR_NOT_RUNNING_CLUSTER_KEY}
    else:
        body["error"] = (listing_error or f"`clusters list --project {project}` did not return {location}/{cluster}")[:ERROR_EXCERPT_CHARS]
    body["config_connector_read"] = config_connector
    if listing_error:
        body["listing_error"] = listing_error[:ERROR_EXCERPT_CHARS]
    if entry is not None:
        if config_connector:
            kcc_health.annotate_manifest(
                {"clusters": [entry]},
                deadline=kcc_health.run_deadline(time.monotonic() if started is None else started),
                mapper=map,
                kubeconfig_for=swept_kubeconfig,
                kinds=kcc_health.CONTAINER_KINDS,
            )
        body["entry"] = _record_entry(entry)
    if project_reads:
        argv = reservations_argv(project)
        _, result = run_and_gate(argv, run=run)
        body["project_reads"] = {"reservations": _read_for_record(argv, result)}
    return body


def _strs(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(s, str) for s in value)


def _dicts(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(d, dict) for d in value)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _refuse_constant(name: str) -> object:
    """`json.loads`'s parse_constant for a record: NaN, Infinity and
    -Infinity aren't JSON, so a record holding one is refused."""
    raise ValueError(f"the record holds {name}, which is not JSON")


# The type of each Config Connector field a record's entry carries.
_RECORD_KCC_VALUES = {
    kcc_health.UNREADY_FIELD: _dicts,
    kcc_health.UNREAD_FIELD: lambda v: isinstance(v, str),
    kcc_health.KINDS_READ_FIELD: _strs,
}


def parse_record(text: str) -> tuple[dict | None, str, str]:
    """A record line's body, the target it claims, and why it was refused.

    The body is None when the record is refused; the claimed target is "" when
    even that can't be read. Nothing in a refused record is merged."""
    if len(text) > RECORD_MAX_CHARS:
        return None, "", "the record is longer than a child's result can carry"
    try:
        body = json.loads(text, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        return None, "", "the record is not JSON"
    if not isinstance(body, dict):
        return None, "", "the record is not a JSON object"
    target = body.get("target")
    claimed = target if isinstance(target, str) and RECORD_TARGET.match(target) else ""
    # `type(...) is int`: true and 1.0 both equal 1, and neither is version 1.
    if body.get("kind") != CLUSTER_RECORD_KIND or type(body.get("version")) is not int or body["version"] != CLUSTER_RECORD_VERSION:
        return None, claimed, "the record is not a version-1 fleet-stockout cluster record"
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


def _reserved_pools_problem(pools: object) -> str:
    if not _dicts(pools):
        return "the record's reserved node pools are not a list of objects"
    for pool in pools:
        if set(pool) != RECORD_RESERVED_POOL_KEYS:
            return "the record's reserved node pool is not the collector's shape"
        if not (isinstance(pool["pool"], str) and isinstance(pool["command"], str) and _strs(pool["zones"]) and _strs(pool[RESERVED_POOL_GROUPS_KEY])):
            return "the record's reserved node pool has a value of the wrong type"
        if not isinstance(pool["reservations"], list) or not all(_strs(r) and len(r) == 2 for r in pool["reservations"]):
            return "the record's reserved node pool names its reservations in another shape"
    return ""


def _reserved_classes_problem(rules: object) -> str:
    if not _dicts(rules):
        return "the record's reserved ComputeClass rules are not a list of objects"
    for rule in rules:
        if set(rule) != RECORD_RESERVED_CLASS_KEYS:
            return "the record's reserved ComputeClass rule is not the collector's shape"
        if not (isinstance(rule["class"], str) and _is_int(rule["rule"]) and isinstance(rule["command"], str) and isinstance(rule["reservations"], list)):
            return "the record's reserved ComputeClass rule has a value of the wrong type"
        for r in rule["reservations"]:
            if not (isinstance(r, list) and len(r) == 4 and isinstance(r[0], str) and isinstance(r[1], str) and _strs(r[2]) and isinstance(r[3], str)):
                return "the record's reserved ComputeClass rule names its reservations in another shape"
    return ""


def _entry_problem(entry: object, claimed: str, project: str, location: str) -> str:
    if not isinstance(entry, dict):
        return "the record's entry is not an object"
    if (entry.get("name"), entry.get("project"), entry.get("location")) != (claimed, project, location):
        return "the record's entry is not its target"
    for key in ("autopilot", "has_nap", kcc_health.ADDON_FIELD):
        if key in entry and not isinstance(entry[key], bool):
            return f"the record's entry has a {key} that is not true or false"
    outcome = entry.get("outcome")
    # isinstance first: a list or object isn't hashable, and `in` a set would raise.
    if not (isinstance(outcome, str) and outcome in RECORD_OUTCOMES):
        return "the record's entry has an outcome the collector doesn't give"
    if outcome != COLLECTED_OUTCOME:
        if set(entry) - RECORD_NOT_COLLECTED_ENTRY_KEYS or not isinstance(entry.get("error"), str):
            return "the record's uncollected entry is not the shape the collector gives one"
        if kcc_health.CLUSTER_STATUS_FIELD in entry and not isinstance(entry[kcc_health.CLUSTER_STATUS_FIELD], str):
            return "the record's uncollected entry has a cluster status that is not text"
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
        if any(k in c and not isinstance(c[k], str) for k in ("impact", "command")):
            return "the record's entry has a candidate whose fields are not text"
        if c.get("needs_triage") is not None and not isinstance(c["needs_triage"], str):
            return "the record's entry has a candidate whose triage is not text"
        if "impact_authoritative" in c and not isinstance(c["impact_authoritative"], bool):
            return "the record's entry has a candidate whose impact mark is not true or false"
    written: set[str] = set()
    for cmd in commands:
        if RECORD_SAME_AS_KEY in cmd:
            same_as = cmd[RECORD_SAME_AS_KEY]
            if set(cmd) != {"check", RECORD_SAME_AS_KEY} or not isinstance(cmd["check"], str) or not (isinstance(same_as, str) and same_as in written):
                return "the record's entry names a command it does not hold"
            continue
        if set(cmd) != RECORD_COMMAND_KEYS:
            return "the record's entry has a command that is not the collector's shape"
        if not (isinstance(cmd["check"], str) and isinstance(cmd["command"], str) and _is_int(cmd["rc"])
                and _is_number(cmd["duration_s"]) and isinstance(cmd["output_sha256"], str)):
            return "the record's entry has a command with a value of the wrong type"
        written.add(cmd["check"])
    if "limitations" in entry and not isinstance(entry["limitations"], str):
        return "the record's entry has limitations that are not text"
    for key in ("checks_not_applicable", "checks_unevaluated"):
        if key in entry and not (_dicts(entry[key]) and all(set(d) == {"check", "reason"} and isinstance(d["check"], str) and isinstance(d["reason"], str) for d in entry[key])):
            return f"the record's entry has a {key} that is not a list of checks with reasons"
    if RESERVED_POOLS_KEY in entry and (problem := _reserved_pools_problem(entry[RESERVED_POOLS_KEY])):
        return problem
    if RESERVED_CLASSES_KEY in entry and (problem := _reserved_classes_problem(entry[RESERVED_CLASSES_KEY])):
        return problem
    if RESERVATION_SIGN_GROUPS_KEY in entry and not _strs(entry[RESERVATION_SIGN_GROUPS_KEY]):
        return "the record's autoscaler instance groups are not a list of names"
    if not all(_RECORD_KCC_VALUES[k](entry[k]) for k in RECORD_KCC_FIELDS if k in entry):
        return "the record's Config Connector read holds a value of the wrong type"
    return ""


def _project_reads_problem(reads: object, project: str) -> str:
    if reads is None:
        return ""
    if not isinstance(reads, dict) or set(reads) != RECORD_PROJECT_READS_KEYS:
        return "the record's project reads are not the collector's shape"
    read = reads["reservations"]
    if not isinstance(read, dict) or set(read) != RECORD_READ_KEYS:
        return "the record's reservations read is not the collector's shape"
    if read["argv"] != reservations_argv(project):
        return "the record's reservations read is not its project's `reservations list`"
    if not (_is_int(read["rc"]) and isinstance(read["stdout"], str) and isinstance(read["stderr"], str)
            and _is_number(read["duration_s"]) and isinstance(read["output_sha256"], str)):
        return "the record's reservations read has a value of the wrong type"
    return ""


def _record_shape_problem(body: dict, claimed: str) -> str:
    """Why a record whose digest holds can't be merged, or "".

    A digest proves only that the record arrived as some writer sealed it;
    these hold what a record may say about its cluster."""
    if not claimed:
        return "the record names no cluster"
    project, location, _name = claimed.split(QUALIFIED_TARGET_SEPARATOR)
    if body["project"] != project:
        return "the record's project is not its target's"
    if body["error"] is not None and not isinstance(body["error"], str):
        return "the record's error is not text"
    entry = body["entry"]
    if entry is None:
        if not body["error"]:
            return "the record holds no cluster and says no reason"
    elif problem := _entry_problem(entry, claimed, project, location):
        return problem
    if body["listing_error"] is not None and not isinstance(body["listing_error"], str):
        return "the record's listing error is not text"
    read = body["config_connector_read"]
    if not (read is False or (isinstance(read, str) and read in RECORD_KCC_REASONS)):
        return "the record's Config Connector read reason is not one the collector gives"
    dropped = body["project_reads_dropped"]
    if not isinstance(dropped, bool):
        return "the record's project-reads-dropped marker is not true or false"
    if dropped and body["project_reads"] is not None:
        return "the record says its project reads were dropped but still carries them"
    return _project_reads_problem(body["project_reads"], project)


def _gate_failed_cluster(target: str, error: str) -> dict:
    project, location, _ = target.split(QUALIFIED_TARGET_SEPARATOR)
    return {"name": target, "project": project, "location": location, "outcome": GATE_FAILED_OUTCOME, "error": error[:ERROR_EXCERPT_CHARS]}


def _gate_failed_project(project: str, error: str) -> dict:
    return {"name": f"{PROJECT_TARGET_PREFIX}{project}", "project": project, "location": "global", "outcome": GATE_FAILED_OUTCOME, "error": error[:ERROR_EXCERPT_CHARS]}


def _target_sort_key(target: str) -> tuple[str, ...]:
    return tuple(target.split(QUALIFIED_TARGET_SEPARATOR))


def _merged_project_entry(project: str, regions: set[str], reads: dict) -> dict | None:
    """`collect_project` over the --project-reads child's `reservations list`,
    reading nothing live: no regional quota (`REGION_READ_UNDECIDED_REASON`)
    and no consumer project numbers."""
    read = reads["reservations"]
    recorded = _run_from_record(read)

    def replay(argv: list[str], **kwargs) -> Run:
        if argv == read["argv"]:
            return recorded
        raise RuntimeError(f"the merge reads nothing, and was asked to run {shlex.join(argv)}")

    entry = collect_project(
        project, regions, run=replay, scope_projects=shared_reservation_scope(None), scope_numbers=None,
        quota_unread_reason=REGION_READ_UNDECIDED_REASON,
    )
    if entry and entry.get("outcome") == COLLECTED_OUTCOME:
        # The digest of the output as gcloud printed it, as the sweep records it.
        printed = shlex.join(read["argv"])
        for command in entry["commands"]:
            if command["command"] == printed:
                command["output_sha256"] = read["output_sha256"]
    return entry


def _unevaluated_project_entry(project: str, reason: str, *, quota: dict) -> dict:
    """A project whose reservations no child read: reservation-mismatch-risk
    unevaluated, never silently clean, and quota-exhaustion-risk as `quota`
    places it (`{"checks_unevaluated" | "checks_not_applicable": reason}`)."""
    entry: dict = {
        "name": f"{PROJECT_TARGET_PREFIX}{project}",
        "project": project,
        "location": "global",
        "outcome": COLLECTED_OUTCOME,
        "commands": [],
        "candidates": [],
        "limitations": f"{PROJECT_RESERVATION_CHECK}'s idle-capacity form could not be measured: {reason}",
    }
    unevaluated = [{"check": PROJECT_RESERVATION_CHECK, "reason": reason}]
    for bucket, why in quota.items():
        if bucket == "checks_unevaluated":
            unevaluated.append({"check": "quota-exhaustion-risk", "reason": why})
        else:
            entry[bucket] = [{"check": "quota-exhaustion-risk", "reason": why}]
    entry["checks_unevaluated"] = sorted(unevaluated, key=lambda e: e["check"])
    return entry


def _dr_parity_unevaluated(dr_region: str | None) -> dict:
    """`collect_dr_region_parity`'s report shape for a merge, which reads no
    region: the parity check asked for and not evaluated (#10272)."""
    return {
        "check": DR_PARITY_CHECK_NAME,
        "note": DR_QUOTA_CAPACITY_SEPARATION_NOTE,
        "pairs_evaluated": [],
        "findings": [],
        "unevaluated": [{"primary_cluster": "", "dr_region": dr_region or "", "reason": REGION_READ_UNDECIDED_REASON}],
        "limitations": [f"{DR_PARITY_CHECK_NAME} was not evaluated: {REGION_READ_UNDECIDED_REASON}"],
        NOTES_KEY: [],
        "commands": [],
    }


def _claims_project_reads(text: str) -> bool:
    """Whether a refused record's JSON, whatever else is wrong with it, says
    it carried its project's reads: so the project's gap names the refusal."""
    try:
        body = json.loads(text)
    except (ValueError, RecursionError):
        return False
    return isinstance(body, dict) and bool(body.get("project_reads") or body.get("project_reads_dropped") is True)


def _owners_named(bodies) -> frozenset[str]:
    """Every owner project a record's reserved pools and class rules name."""
    owners: set[str] = set()
    for body in bodies:
        entry = body["entry"] or {}
        for pool in entry.get(RESERVED_POOLS_KEY) or []:
            owners.update(r[0] for r in pool["reservations"])
        for rule in entry.get(RESERVED_CLASSES_KEY) or []:
            owners.update(r[0] for r in rule["reservations"])
    return frozenset(owners)


def _unevaluate_reservations(entry: dict, reason: str) -> None:
    """reservation-mismatch-risk unevaluated on a project entry, its record
    gone and its findings kept, as a failed read of a region is filed."""
    entry["commands"] = [c for c in entry["commands"] if c["check"] != PROJECT_RESERVATION_CHECK]
    unevaluated = [e for e in entry.get("checks_unevaluated", []) if e["check"] != PROJECT_RESERVATION_CHECK]
    earlier = next((e["reason"] for e in entry.get("checks_unevaluated", []) if e["check"] == PROJECT_RESERVATION_CHECK), None)
    unevaluated.append({"check": PROJECT_RESERVATION_CHECK, "reason": f"{earlier}; {reason}" if earlier else reason})
    entry["checks_unevaluated"] = sorted(unevaluated, key=lambda e: e["check"])
    entry["limitations"] = "; ".join([*filter(None, [entry.get("limitations")]), f"{PROJECT_RESERVATION_CHECK} could not be judged: {reason}"])


def _unevaluate_unaccounted(entry: dict) -> dict:
    """A record's collected entry with each of CLUSTER_CHECKS it neither ran
    (a command) nor declared (`checks_not_applicable`, `checks_unevaluated`)
    added to `checks_unevaluated`. A candidate alone doesn't count: a check
    with findings and no record of its read is not one a run can stand on."""
    if entry.get("outcome") != COLLECTED_OUTCOME:
        return entry
    accounted = {c["check"] for c in entry["commands"]}
    for bucket in ("checks_not_applicable", "checks_unevaluated"):
        accounted.update(e["check"] for e in entry.get(bucket, []))
    missing = sorted(CLUSTER_CHECKS - accounted)
    if missing:
        unevaluated = [*entry.get("checks_unevaluated", []), *({"check": slug, "reason": UNACCOUNTED_CHECK_REASON} for slug in missing)]
        entry["checks_unevaluated"] = sorted(unevaluated, key=lambda e: e["check"])
        entry["limitations"] = "; ".join([
            *filter(None, [entry.get("limitations")]),
            f"{UNACCOUNTED_CHECK_REASON}: {', '.join(missing)}",
        ])
    return entry


def merge_records(
    results: list[tuple[str, str]],
    *,
    dr_region: str | None = None,
    knowledge_dir: Path | str | None = None,
) -> dict:
    """The manifest a parent writes from its children's records.

    `results` pairs each cluster the parent delegated with that child's result
    text. It reads nothing itself. A child's result counts only when it holds
    exactly one record, readable and naming the cluster the child was
    delegated; anything else (no record, a refused or cut one, a record for
    another cluster, two records, one over the size a result carries) makes
    that cluster a `gate-failed` row and touches no other cluster.

    Each project's entry is built from the one record of the project that
    carries its reads (--project-reads); with none, or several, its
    reservation check is unevaluated, and so is a pool's or class's
    comparison with that project's reservations. quota-exhaustion-risk is
    unevaluated on every project (#10272), and so is DR parity when
    `dr_region` or `knowledge_dir` asks for it. The clusters are ordered by
    project, location and name, and nothing in the digested part names when
    the merge ran, so two merges of the same records digest the same in any
    order.

    A declared scope with no project to sweep (the flags missing on a
    sandbox that declares one, or only `--scope-unread`) is refused before
    anything is merged, with the error the sweep's `get_target_projects`
    raises: the manifest's top-level `error` and no clusters."""
    started_at = time.strftime(MANIFEST_TIMESTAMP_FORMAT, time.gmtime())
    if declared_scope.declared and not declared_scope.projects:
        return {
            "version": MANIFEST_VERSION,
            "checks_revision": CHECKS_REVISION,
            "audit": AUDIT_ID,
            "started_at": started_at,
            "finished_at": time.strftime(MANIFEST_TIMESTAMP_FORMAT, time.gmtime()),
            "error": declared_scope.empty_error(),
            "clusters": [],
        }
    good: dict[str, dict] = {}
    refused: dict[str, str] = {}
    # In the order the parent gave them; sorted below.
    seen: dict[str, None] = {}
    # The refused records that said they carried their project's reads.
    refused_readers: dict[str, str] = {}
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
        except (TypeError, ValueError) as exc:
            # A value of a type no check above expected: that cluster's gap,
            # never the whole merge's.
            body, claimed, reason = None, "", f"the record holds a value the merge can't read ({type(exc).__name__})"
        if body is None:
            refused[target] = reason
            if _claims_project_reads(lines[0]):
                refused_readers[target] = reason
        elif claimed != target:
            refused[target] = "the child's record names another cluster than the one it was delegated"
        else:
            good[target] = body
    for target in refused:
        good.pop(target, None)

    targets_by_project: dict[str, list[str]] = {}
    for target in seen:
        targets_by_project.setdefault(target.split(QUALIFIED_TARGET_SEPARATOR)[0], []).append(target)
    # The sweep's swept set is every project it listed. With a declared scope
    # that is the scope; without one the merge cannot know it, so every owner
    # project a record names counts as swept, and one whose reservations no
    # child read leaves its comparison unevaluated, never "outside the run".
    # Scoped is the sweep's own predicate: a declared, non-empty project list
    # (an empty one was refused above).
    scoped = bool(declared_scope.projects)
    swept = frozenset(targets_by_project) | frozenset(declared_scope.projects or ())
    if not scoped:
        swept |= _owners_named(good.values())
    # A declared project the install could not read (--scope-unread) is inside
    # the fleet, its reservations unread: a pool's or class's comparison with
    # one it owns is unevaluated, not "outside the run".
    swept |= frozenset(p for p, _ in declared_scope.unread if p != fleet_scope_args.UNRESOLVED_SCOPE_ROW)

    cluster_rows: list[tuple[str, dict]] = []
    project_entries: list[dict] = []
    for project in sorted(targets_by_project):
        targets = sorted(targets_by_project[project], key=_target_sort_key)
        for target in targets:
            body = good.get(target)
            if body is None:
                cluster_rows.append((target, _gate_failed_cluster(target, refused[target])))
            elif body["entry"] is None:
                cluster_rows.append((target, _gate_failed_cluster(target, body["error"])))
            else:
                cluster_rows.append((target, _unevaluate_unaccounted(_restored_entry(json.loads(_canonical(body["entry"]))))))
        readers = [t for t in targets if t in good and (good[t]["project_reads"] is not None or good[t]["project_reads_dropped"])]
        refused_reader = next((t for t in targets if t in refused_readers), None)
        reader = good[readers[0]] if len(readers) == 1 else None
        if len(readers) > 1:
            reason = SEVERAL_PROJECT_READS_REASON.format(count=len(readers), project=project)
        elif not readers and refused_reader:
            reason = REFUSED_PROJECT_READS_REASON.format(target=refused_reader, reason=refused_readers[refused_reader])
        elif not readers:
            reason = NO_PROJECT_READS_REASON.format(project=project)
        elif reader["project_reads_dropped"]:
            reason = PROJECT_READS_TOO_LARGE
        elif reader["listing_error"]:
            # The sweep holds back a project whose listing came back incomplete.
            reason = INCOMPLETE_LISTING_REASON.format(target=readers[0], error=reader["listing_error"])
        else:
            reason = ""
        if reason:
            project_entries.append(_unevaluated_project_entry(project, reason, quota={"checks_unevaluated": REGION_READ_UNDECIDED_REASON}))
            continue
        regions = {region_of(t.split(QUALIFIED_TARGET_SEPARATOR)[1]) for t in targets}
        try:
            entry = _merged_project_entry(project, regions, reader["project_reads"])
        except Exception as exc:  # noqa: BLE001 -- see crashed_project_error
            entry = _gate_failed_project(project, crashed_project_error(project, exc))
        if entry and entry.get("outcome") == COLLECTED_OUTCOME:
            if not scoped:
                _unevaluate_reservations(entry, NO_DECLARED_SCOPE_REASON)
            _unevaluate_reservations(entry, CLUSTER_SET_UNCONFIRMED_REASON.format(project=project))
            # A possible false "idle reservation" beside a note that says the
            # merge can't tell isn't honest: the project's own candidates wait
            # for the cluster set (#10284). Cluster entries' 3.10(b)/(d) stand.
            entry["candidates"] = [c for c in entry.get("candidates", []) if c["check"] != PROJECT_RESERVATION_CHECK]
        if entry:
            project_entries.append(entry)
    for project in sorted(frozenset(declared_scope.projects or ()) - frozenset(targets_by_project)):
        project_entries.append(
            _unevaluated_project_entry(
                project, NO_CLUSTER_TARGET_REASON.format(project=project),
                quota={"checks_not_applicable": NO_CLUSTER_QUOTA_REASON.format(project=project)},
            )
        )

    zones_by_project = {e["project"]: e.pop(RESERVATION_ZONES_KEY) for e in project_entries if RESERVATION_ZONES_KEY in e}
    cluster_entries: list[dict] = []
    for target, row in cluster_rows:
        try:
            file_reserved_pools(row, zones_by_project, swept)
            file_reserved_classes(row, zones_by_project, swept)
        except Exception as exc:  # noqa: BLE001 -- a child's values, not this code's state
            row = _gate_failed_cluster(target, f"the merge could not read the record's cluster ({type(exc).__name__})")
        cluster_entries.append(row)

    manifest: dict = {
        "version": MANIFEST_VERSION,
        "checks_revision": CHECKS_REVISION,
        "audit": AUDIT_ID,
        "started_at": started_at,
        "finished_at": time.strftime(MANIFEST_TIMESTAMP_FORMAT, time.gmtime()),
    }
    if not seen:
        manifest["error"] = "no child record to merge"
    elif not any(body["entry"] is not None for body in good.values()):
        # As the sweep fails when no project's cluster listing could be read:
        # no child held a cluster entry, so nothing was read anywhere. One
        # cluster quoted, the rest counted.
        first = sorted(seen, key=_target_sort_key)[0]
        manifest["error"] = (
            f"no cluster could be read: {len(seen)} delegated cluster(s) were refused, missing or held no "
            f"entry; first, {first}: {refused[first] if first in refused else good[first]['error']}"
        )
    # The run's own row, as the sweep's discovery row: without a declared
    # scope the merge read only its records' projects; with one, the declared
    # projects it could not read (`DeclaredScope.note`).
    discovery_error = NO_DECLARED_SCOPE_ERROR if not scoped else declared_scope.note()
    discovery_entries = (
        [{"name": UNENUMERATED_PROJECTS_TARGET, "project": "", "location": "global", "outcome": GATE_FAILED_OUTCOME, "error": discovery_error[:ERROR_EXCERPT_CHARS]}]
        if discovery_error
        else []
    )
    manifest["clusters"] = cluster_entries + project_entries + discovery_entries
    reasons = sorted({body["config_connector_read"] for body in good.values() if body["config_connector_read"]})
    manifest[kcc_health.READ_STAMP_FIELD] = reasons[0] if reasons else False
    if (dr_region and dr_region.strip()) or (knowledge_dir is not None and str(knowledge_dir).strip()):
        manifest[DR_PARITY_REPORT_KEY] = _dr_parity_unevaluated(dr_region)
    return manifest


def _fitted_record(body: dict) -> tuple[dict, str]:
    """A record over RECORD_MAX_CHARS cut to fit, and its line. The project's
    reads go first, replaced by a marker the merge reports as the project's
    gap (`project_reads_dropped`); then the cluster's entry, as RECORD_TOO_LARGE_ERROR, with the
    project's reads back when they fit without it."""
    reads = body["project_reads"]
    candidates = []
    if reads is not None:
        candidates.append({**body, "project_reads": None, "project_reads_dropped": True})
    cut = {**body, "entry": None, "error": RECORD_TOO_LARGE_ERROR}
    candidates.append(cut)
    if reads is not None:
        candidates.append({**cut, "project_reads": None, "project_reads_dropped": True})
    for candidate in candidates:
        line = seal_record(candidate)
        if len(line) <= RECORD_MAX_CHARS:
            return candidate, line
    return candidates[-1], seal_record(candidates[-1])


def _print_cluster_record(args: argparse.Namespace) -> int:
    """`--cluster-record`: one cluster's record, printed by the process that
    read it, so no file a model writes stands between the read and the line."""
    started = time.monotonic()
    from collect import usable_kubeconfig_dir  # noqa: PLC0415 -- the one rule for the shared directory, in collect.py

    shared_note = usable_kubeconfig_dir(KUBECONFIG_DIR)
    if shared_note:
        log(f"{KUBECONFIG_DIR}: {shared_note}")
    # default_run read here, not bound at definition, so a test's patch holds.
    body = cluster_record(
        args.project, args.location, args.cluster, run=default_run, project_reads=args.project_reads,
        config_connector=kcc_health.read_reason(args.config_connector, AUDIT_ID), started=started,
    )
    line = seal_record(body)
    if len(line) > RECORD_MAX_CHARS:
        log(
            f"WARNING: {body['target']}: the record is {len(line)} characters, over the {RECORD_MAX_CHARS} a "
            f"child's result carries; printing one that says so, which the merge reports as this cluster's gap"
        )
        body, line = _fitted_record(body)
    print(line)
    if body["error"]:
        log(f"WARNING: {body['error']}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", help="audit only this project (on an install with a declared scope, one the fleet_scope tool lists, passed with its collector_args); omit to sweep --scope-projects when given, else every project the credential can see")
    parser.add_argument("--dr-region", help="evaluate whether this target disaster-recovery region can supply primary clusters' node pool machine families, sizes, accelerators, and regional quota headroom before a scale-up")
    parser.add_argument("--primary-region", help="optional primary region filter when running DR regional parity checks with --dr-region or --fixture-file")
    parser.add_argument("--knowledge-dir", help="optional directory of knowledge/ Markdown notes carrying primary/DR cluster pair declarations (dr_pairs / primary_dr_pairs frontmatter)")
    parser.add_argument("--fixture-file", help="evaluate DR regional parity offline against a deterministic JSON fixture (no live cluster or gcloud reads)")
    fleet_scope_args.add_scope_arguments(parser)
    kcc_health.add_flag(parser)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cluster-record", action="store_true", help="profile work: read the one cluster --project, --location and --cluster name and print its record for the parent's merge, instead of a manifest")
    mode.add_argument("--merge-records", nargs="+", metavar="PROJECT/LOCATION/CLUSTER=FILE", help="profile work: read nothing; merge the children's results, each a cluster the parent delegated and the file holding that child's result, and print the manifest")
    parser.add_argument("--location", help="with --cluster-record: the cluster's location")
    parser.add_argument("--cluster", help="with --cluster-record: the cluster's name")
    parser.add_argument("--project-reads", action="store_true", help="with --cluster-record, on exactly one child per project: also read the project's own reservations (`gcloud compute reservations list`)")
    args = parser.parse_args(argv)
    if args.cluster_record and not (args.project and args.location and args.cluster):
        parser.error("--cluster-record needs --project, --location and --cluster")
    if (args.location or args.cluster or args.project_reads) and not args.cluster_record:
        parser.error("--location, --cluster and --project-reads go with --cluster-record")
    if (args.cluster_record or args.merge_records) and args.fixture_file:
        parser.error("--fixture-file goes with neither --cluster-record nor --merge-records")
    if args.cluster_record and (args.dr_region or args.primary_region or args.knowledge_dir):
        parser.error("--dr-region, --primary-region and --knowledge-dir go with the sweep or --merge-records")
    if args.merge_records and args.project:
        parser.error("--merge-records reads no project: its records name their clusters")
    if args.merge_records and args.primary_region:
        parser.error("--primary-region goes with the sweep: --merge-records evaluates no DR pair")
    if args.merge_records and args.config_connector:
        parser.error(f"{kcc_health.FLAG} goes with the sweep or --cluster-record: each child makes its own cluster's read")
    if args.fixture_file:
        try:
            report = collect_dr_region_parity(
                fixture_file=args.fixture_file,
                dr_region=args.dr_region,
                primary_region=args.primary_region,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"error": f"DR parity fixture failed: {exc}"}, indent=2))
            return 1
        print(json.dumps(report, indent=2))
        return 0
    declared_scope.set(args.scope_projects, args.scope_unread, args.scope_exclude_clusters, args.scope_network_hosts)
    if args.cluster_record:
        return _print_cluster_record(args)
    if args.merge_records:
        results = []
        for pair in args.merge_records:
            target, sep, path = pair.partition("=")
            if not sep or not path or not RECORD_TARGET.match(target):
                parser.error(f"--merge-records takes PROJECT/LOCATION/CLUSTER=FILE, not {pair!r}")
            try:
                text = Path(path).read_text(errors="replace")
            except OSError as exc:
                log(f"WARNING: {path}: {exc}")
                text = ""
            results.append((target, text))
        manifest = merge_records(results, dr_region=args.dr_region, knowledge_dir=args.knowledge_dir)
        print(json.dumps(manifest, indent=2))
        if manifest.get("error"):
            log(f"WARNING: {manifest['error']}")
            return 1
        return 0
    # The Config Connector reads below end inside a budget measured from here.
    started = time.monotonic()
    manifest = collect_fleet(
        args.project,
        dr_region=args.dr_region,
        primary_region=args.primary_region,
        knowledge_dir=args.knowledge_dir,
    )
    # With `--config-connector` (`kcc_health.FLAG`), which the SOP command
    # passes, or while an audit run of this stream is in flight, so the read
    # does not depend on the model copying the flag; a chat fleet question
    # with no run in flight does not read. The manifest says which
    # (`kcc_health.READ_STAMP_FIELD`).
    reason = kcc_health.read_reason(args.config_connector, AUDIT_ID)
    manifest[kcc_health.READ_STAMP_FIELD] = reason
    if reason:
        # After the sweep, in a new pool of the sweep's size: one Config Connector
        # read (discovery, then paged list requests per container kind,
        # `kcc_health.CONTAINER_KINDS`, `kcc_health.read_objects`) per collected
        # cluster, as `kcc_unready` or `kcc_unread` on its entry, with the
        # kubeconfig the sweep fetched for that cluster (`fetch_credentials`).
        # The reads end inside the collector's time budget
        # (`kcc_health.RUN_DEADLINE_S`), so the manifest always prints.
        with ThreadPoolExecutor(max_workers=broker_admission.sweep_width()) as pool:
            kcc_health.annotate_manifest(
                manifest,
                deadline=kcc_health.run_deadline(started),
                mapper=pool.map,
                kubeconfig_for=swept_kubeconfig,
                kinds=kcc_health.CONTAINER_KINDS,
            )
    print(json.dumps(manifest, indent=2))
    return 1 if manifest.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
