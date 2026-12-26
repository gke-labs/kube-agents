#!/usr/bin/env python3
"""Subprocess plumbing shared by the fleet-audit collectors.

One owner for the names every collector needs: `Run`, `default_run`,
`run_and_gate`, `paged_dump`, `Discovery`, `_text` and `TIMEOUT_RC`. A
collector binds them at import time (`Run = collector_run.Run`,
`default_run = functools.partial(collector_run.default_run, timeout=...)`), so
its tests and fakes keep addressing them through the collector's own name.
`default_run` has no default timeout here on purpose: the collectors do not
agree on one, and each binds its own.

`paged_dump` is how a collector reads a large kind. One `kubectl get a,b,c -A
-o json` dump of a few hundred nodes' worth of objects meets the credential
proxy's 8 MiB output cap, and the cut dump then fails the gate for the whole
cluster. A paged read asks the API server for one kind at a time, `PAGE_SIZE`
objects per page through `kubectl get --raw <collection>?limit=N&continue=T`,
decodes each page on its own and drops its `metadata.managedFields`, so no
single reply and no single decode holds more than one page. The merged result
has the `{"items": [...]}` shape the collectors already parse, each item
stamped with the `kind` and `apiVersion` a raw list omits, since the
collectors split a multi-kind dump by `kind`. The credential proxy's command
policy admits exactly these paths (`command_policy.KUBECTL_RAW_COLLECTIONS`);
`test_collector_run` holds `LIST_KINDS` inside that allowlist.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import time
import urllib.parse
from typing import Callable, Iterable, NamedTuple

#: The exit code a timed-out child is reported with, the one `timeout(1)` uses.
TIMEOUT_RC = 124
# Every collector's `gcloud` and `kubectl` is the credential-proxy shim, which retries a broker
# refusal on its own (credential_proxy_client, keeping a retry's admission wait, not its run,
# inside a deadline the caller may shorten through this variable). The caps the collectors bind
# (60 to 240 s) hold at most one admission wait and one run against the broker's 300 s bound on
# a `gcloud` it runs (its `--timeout-seconds` default), so a retry would carry past the cap,
# where TIMEOUT_RC stands in for the broker's reason. `default_run` therefore hands every child
# the cap less that run bound, under which no retry fits, unless the caller's environment
# already names one; a refused read then records the refusal's text at once, as
# cluster_preflight.sh's calls do. The variable's name is spelled here rather than imported from
# the shim (test_collector_run.py holds the two equal), as the audits and the scaffold do.
SHIM_RETRY_DEADLINE_ENV = "CREDENTIAL_PROXY_RETRY_DEADLINE_SECONDS"
BROKER_GCLOUD_RUN_S = 300
#: Objects per page of a paged collection read: the API server's `limit`, the
#: count kubectl itself asks for per chunk, and small enough that a page of the
#: largest ordinary kind stays well under the credential proxy's output cap.
PAGE_SIZE = 500
#: Kinds whose objects are large enough that a page of `PAGE_SIZE` could itself
#: meet the cap. A Node carries `status.images`, every image the kubelet holds,
#: and runs to tens of kilobytes; 100 of them is a few megabytes.
PAGE_SIZE_BY_RESOURCE: dict[str, int] = {"nodes": 100}
#: A ceiling on pages per kind, so a server that keeps answering with a
#: continue token cannot hold a collector forever: this many pages of
#: `PAGE_SIZE` is five million objects of one kind.
MAX_PAGES = 10000
KUBECTL_RAW_FLAG = "--raw"
LIMIT_KEY = "limit"
CONTINUE_KEY = "continue"
ITEMS_KEY = "items"
METADATA_KEY = "metadata"
MANAGED_FIELDS_KEY = "managedFields"
KIND_KEY = "kind"
API_VERSION_KEY = "apiVersion"
#: The envelope a merged paged read is returned in: kubectl's own `List`, the
#: shape every collector's gate and parser already reads.
LIST_KIND = "List"
LIST_API_VERSION = "v1"
#: The stderr a paged read fails with when a page exited 0 and still failed:
#: printed nothing, is not JSON, is not a list, or the server keeps handing
#: back the same continue token. Every such class names itself, so a caller
#: reports the reader's reason rather than guessing one from the `Run`'s shape.
PAGE_EMPTY_TEXT = "paged read: the page was empty"
PAGE_NOT_JSON_TEXT = "paged read: the page is not JSON"
PAGE_NOT_A_LIST_TEXT = "paged read: the page has no `items` list"
PAGE_LOOP_TEXT = "paged read: the server repeated a continue token"
PAGE_CEILING_FORMAT = "paged read: more than {pages} pages of one kind"
PAGE_CEILING_TEXT = PAGE_CEILING_FORMAT.format(pages=MAX_PAGES)
#: The query string's syntax in a page's `--raw` path.
QUERY_MARK = "?"
QUERY_PAIR_JOIN = "&"
QUERY_ASSIGN = "="
#: What stands in for a `continue` token's value when a failed page's command
#: is named in an error. The token is the server's cursor, base64 of a
#: resourceVersion and a start key: a hundred or more characters, so the
#: command alone would overrun a 160-character note, and bound to a list that
#: has moved on, so a reader could not re-run it.
CONTINUE_ELIDED = "…"
#: What a merged read records as its output: the counts and one digest over
#: every page as it arrived, so the manifest's `output_sha256` still changes
#: when the content does, without the merged text being kept to digest.
PAGED_SUMMARY_FORMAT = "{items} items in {pages} pages; sha256 {digest}"
#: How a recorded chain of first-page reads is joined, and the variable a
#: recorded read binds the cluster's kubeconfig to.
CHAIN_SEPARATOR = "; "
KUBECONFIG_VAR = "KUBECONFIG"
#: Path segment and DNS-label shape for a namespaced raw collection read
#: (`/api/v1/namespaces/<ns>/pods`), matching `command_policy._RAW_SEGMENT`.
NAMESPACES_PATH_SEGMENT = "namespaces"
PATH_SEPARATOR = "/"
NAMESPACE_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

#: Regional GCE quota reads shared by `fleet_stockout.py`, `patch_readiness.py`
#: and `fleet_upgrade_report.py`. One owner so every consumer sends the exact
#: same `gcloud compute regions describe` argv, validates the `quotas` list
#: fail-closed, and applies the same surge/blue-green headroom calculation.
REGION_QUOTAS_FIELD = "quotas"
REGION_QUOTA_METRIC_KEY = "metric"
REGION_QUOTA_LIMIT_KEY = "limit"
REGION_QUOTA_USAGE_KEY = "usage"
REGION_DESCRIBE_ARGV = ("gcloud", "compute", "regions", "describe")
REGION_QUOTAS_FORMAT = "json(quotas)"
PROJECT_FLAG = "--project"
FORMAT_FLAG = "--format"
MIG_LIST_ARGV = ("gcloud", "compute", "instance-groups", "managed", "list")
MIG_LIST_FORMAT = "json(name,zone,targetSize,selfLink)"
ZONE_SEGMENT_DELIMITER = "-"
ZONE_SUFFIX_CHARS = 1
ZONE_SPLIT_PARTS = 2
MIG_URL_MIN_PARTS = 4
QUOTA_STDERR_EXCERPT_CHARS = 200
QUOTA_NO_PARSEABLE_OUTPUT = "no parseable output"
QUOTA_NO_LIST_FORMAT = "returned no {field} list"

#: Node-pool upgrade strategy settings and surge-quota evaluation constants.
SURGE_STRATEGY_SURGE = "SURGE"
SURGE_STRATEGY_BLUE_GREEN = "BLUE_GREEN"
DEFAULT_SURGE_MAX_SURGE = 1
DEFAULT_SURGE_MAX_UNAVAILABLE = 0
UPGRADE_SETTINGS_KEY = "upgradeSettings"
BLUE_GREEN_SETTINGS_KEY = "blueGreenSettings"
AUTOSCALED_ROLLOUT_POLICY_KEY = "autoscaledRolloutPolicy"
STRATEGY_KEY = "strategy"
MAX_SURGE_KEY = "maxSurge"
MAX_UNAVAILABLE_KEY = "maxUnavailable"
NODEPOOL_LABEL_KEY = "cloud.google.com/gke-nodepool"
TOPOLOGY_ZONE_LABEL_KEY = "topology.kubernetes.io/zone"
GCE_PROVIDER_PREFIX = "gce://"
GCE_PROVIDER_MIN_PARTS = 3
MIG_URL_ZONES_SEGMENT = "zones"
MIG_URL_GROUP_SEGMENTS = frozenset({"instanceGroupManagers", "instanceGroups"})
PATH_SLASH = "/"

#: Machine-type parsing for surge vCPU and family-quota calculation.
N1_FAMILY = "n1"
E2_FAMILY = "e2"
GENERAL_CPU_QUOTA_FAMILIES = frozenset({N1_FAMILY, E2_FAMILY})
N1_TYPE_PREFIXES = frozenset({"custom", "f1", "g1"})
FAMILY_CPU_QUOTA_SUFFIX = "_CPUS"
MACHINE_TYPE_VCPU_RE = re.compile(
    r"^[a-z0-9]+-(?:standard|highmem|highcpu|megamem|ultramem|hypermem)-(\d+)(?:-\w+)?$"
)
CUSTOM_MACHINE_TYPE_VCPU_RE = re.compile(r"^(?:[a-z0-9]+-)?custom-(\d+)-\d+(?:-ext)?$")
# Fixed accelerator machine types whose trailing number counts GPUs, not vCPUs.
ACCELERATOR_MACHINE_VCPUS: dict[str, int] = {
    "a2-highgpu-1g": 12,
    "a2-highgpu-2g": 24,
    "a2-highgpu-4g": 48,
    "a2-highgpu-8g": 96,
    "a2-megagpu-16g": 96,
    "a2-ultragpu-1g": 12,
    "a2-ultragpu-2g": 24,
    "a2-ultragpu-4g": 48,
    "a2-ultragpu-8g": 96,
    "a3-highgpu-1g": 26,
    "a3-highgpu-2g": 52,
    "a3-highgpu-4g": 104,
    "a3-highgpu-8g": 208,
    "a3-megagpu-8g": 208,
    "a3-edgegpu-8g": 208,
    "a3-ultragpu-8g": 224,
    "a4-highgpu-8g": 224,
}
GPU_QUOTA_METRICS: dict[str, str] = {
    "nvidia-tesla-t4": "NVIDIA_T4_GPUS",
    "nvidia-tesla-v100": "NVIDIA_V100_GPUS",
    "nvidia-tesla-p100": "NVIDIA_P100_GPUS",
    "nvidia-tesla-p4": "NVIDIA_P4_GPUS",
    "nvidia-tesla-k80": "NVIDIA_K80_GPUS",
    "nvidia-tesla-a100": "NVIDIA_A100_GPUS",
    "nvidia-a100-80gb": "NVIDIA_A100_80GB_GPUS",
    "nvidia-l4": "NVIDIA_L4_GPUS",
    "nvidia-h100-80gb": "NVIDIA_H100_GPUS",
    "nvidia-h100-mega-80gb": "NVIDIA_H100_MEGA_GPUS",
    "nvidia-h200-141gb": "NVIDIA_H200_GPUS",
    "nvidia-b200": "NVIDIA_B200_GPUS",
}
DISK_QUOTA_METRICS: dict[str, str] = {
    "pd-ssd": "SSD_TOTAL_GB",
    "pd-balanced": "SSD_TOTAL_GB",
    "pd-standard": "DISKS_TOTAL_GB",
    "hyperdisk-balanced": "HDB_TOTAL_GB",
    "hyperdisk-throughput": "HDT_TOTAL_GB",
    "hyperdisk-extreme": "HDE_TOTAL_GB",
}
QUOTA_METRIC_CPUS = "CPUS"
QUOTA_METRIC_IN_USE_ADDRESSES = "IN_USE_ADDRESSES"
PREEMPTIBLE_QUOTA_PREFIX = "PREEMPTIBLE_"
DEFAULT_BOOT_DISK_SIZE_GB = 100
DEFAULT_BOOT_DISK_TYPE = "pd-balanced"
DEFAULT_ACCELERATOR_COUNT = 1
EXTERNAL_IPS_PER_NODE = 1
UNIT_VCPU = "vCPU"
UNIT_GPU = "GPU"
UNIT_GB = "GB"
UNIT_EXTERNAL_IP = "external IP"
UNKNOWN_MACHINE_TYPE_LABEL = "unknown machine type"
SURGE_NODE_NOUN = "surge"
GREEN_NODE_NOUN = "green"
SHORTFALL_JOIN = "; "
SHORTFALL_CLAUSE_FORMAT = "{needed} {unit} from {metric} in {region} (headroom {headroom}: usage {usage}/{limit})"
SHORTFALL_CLAUSE_NO_REGION_FORMAT = "{needed} {unit} from {metric} (headroom {headroom}: usage {usage}/{limit})"
SURGE_STRATEGY_DETAIL_FORMAT = "SURGE maxSurge {max_surge}"
SURGE_EXCERPT_FORMAT = (
    "pool {pool} ({machine_type}, {strategy_detail}, {live_nodes} live node(s) -> "
    "{surge_nodes} {node_noun} node(s)) needs {clauses}"
)
#: The `vm_family` buckets Service Usage's `cpus_per_vm_family` metric carries,
#: lower case as `machine_family` spells them: read live on two projects on
#: 2026-12-07 (`gcloud alpha services quota list --service=compute.googleapis.com
#: --consumer=projects/<project>
#: --filter=metric=compute.googleapis.com/cpus_per_vm_family`). `regions
#: describe` lists no `<FAMILY>_CPUS` metric for any of them, so a reader of
#: that read has nothing to compare their CPUs against. Only these are noted as
#: unmeasured: a family with no bucket there (Autopilot's `ek`, the GPU-bound
#: g2/a3/a4/g4, the TPU hosts) has no per-family CPU limit to measure. A family
#: Google adds later is missed until it is listed here, which errs towards
#: saying nothing rather than a false note. `fleet_stockout.py` reads this set.
PER_FAMILY_CPU_QUOTA_FAMILIES = frozenset(
    {
        "c3a", "c3d", "c4", "c4a", "c4d", "c4n", "e4", "e4a", "h3", "h4d", "m4", "n4", "n4a",
        "n4d", "n5d", "u4c", "u4p", "u4s", "x4", "x5", "z3", "z4d", "z4m",
    }
)
#: Why such a family's quota went unmeasured; every unmeasured-family note
#: ends with it. `{metrics}` is one or more `<FAMILY>_CPUS` names.
FAMILY_QUOTA_UNMEASURED_REASON = (
    "`gcloud compute regions describe` lists no {metrics} metric there, and the Service Usage "
    "read that holds those limits (`compute.googleapis.com/cpus_per_vm_family`) reports no usage"
)
#: §3.12's and the readiness report's one note per cluster for the pools whose
#: surge or green vCPUs went unchecked: a note, not a coverage gap, because the
#: metric will never appear in `regions describe`. One note naming every such
#: pool, with the reason once, so a cluster of many N4 pools does not crowd the
#: target's other notes past `audit_report.MAX_NOTE_CHARS`. It carries no node
#: or vCPU count: those move with the pool's live size, and a note in a
#: manifest entry is digested by `manifest_delta`, so a count would defeat its
#: precheck on a static fleet.
SURGE_FAMILY_QUOTA_UNMEASURED_NOTE = (
    "upgrade surge quota did not measure the per-family CPU quota of node pool(s) {pools} in {region}: "
    + FAMILY_QUOTA_UNMEASURED_REASON
)
UNMEASURED_POOL_FORMAT = "{pool} ({machine_type})"
UNMEASURED_LIST_SEPARATOR = ", "
UNKNOWN_REGION_LABEL = "its region"


class ListKind(NamedTuple):
    """One collection a paged read may page: its cluster-wide path, and the
    `apiVersion` and `kind` the raw list's items are stamped with."""

    path: str
    api_version: str
    kind: str


#: Every collection the collectors page, by canonical resource name. The paths
#: are the policy's allowlist (`command_policy.KUBECTL_RAW_COLLECTIONS`); a kind
#: added here is added there in the same change, and `secrets` goes in neither.
LIST_KINDS: dict[str, ListKind] = {
    "events": ListKind("/api/v1/events", "v1", "Event"),
    "limitranges": ListKind("/api/v1/limitranges", "v1", "LimitRange"),
    "namespaces": ListKind("/api/v1/namespaces", "v1", "Namespace"),
    "nodes": ListKind("/api/v1/nodes", "v1", "Node"),
    "persistentvolumeclaims": ListKind("/api/v1/persistentvolumeclaims", "v1", "PersistentVolumeClaim"),
    "persistentvolumes": ListKind("/api/v1/persistentvolumes", "v1", "PersistentVolume"),
    "pods": ListKind("/api/v1/pods", "v1", "Pod"),
    "resourcequotas": ListKind("/api/v1/resourcequotas", "v1", "ResourceQuota"),
    "serviceaccounts": ListKind("/api/v1/serviceaccounts", "v1", "ServiceAccount"),
    "services": ListKind("/api/v1/services", "v1", "Service"),
    "mutatingwebhookconfigurations": ListKind(
        "/apis/admissionregistration.k8s.io/v1/mutatingwebhookconfigurations",
        "admissionregistration.k8s.io/v1", "MutatingWebhookConfiguration",
    ),
    "validatingwebhookconfigurations": ListKind(
        "/apis/admissionregistration.k8s.io/v1/validatingwebhookconfigurations",
        "admissionregistration.k8s.io/v1", "ValidatingWebhookConfiguration",
    ),
    "daemonsets": ListKind("/apis/apps/v1/daemonsets", "apps/v1", "DaemonSet"),
    "deployments": ListKind("/apis/apps/v1/deployments", "apps/v1", "Deployment"),
    "replicasets": ListKind("/apis/apps/v1/replicasets", "apps/v1", "ReplicaSet"),
    "statefulsets": ListKind("/apis/apps/v1/statefulsets", "apps/v1", "StatefulSet"),
    "horizontalpodautoscalers": ListKind(
        "/apis/autoscaling/v2/horizontalpodautoscalers", "autoscaling/v2", "HorizontalPodAutoscaler"
    ),
    "cronjobs": ListKind("/apis/batch/v1/cronjobs", "batch/v1", "CronJob"),
    "jobs": ListKind("/apis/batch/v1/jobs", "batch/v1", "Job"),
    "endpointslices": ListKind("/apis/discovery.k8s.io/v1/endpointslices", "discovery.k8s.io/v1", "EndpointSlice"),
    # Admitted for the capacity-obtainability skill; `pods.metrics.k8s.io` is
    # also paged by `collect.py` for obtainability §3.33.
    "nodes.metrics.k8s.io": ListKind("/apis/metrics.k8s.io/v1beta1/nodes", "metrics.k8s.io/v1beta1", "NodeMetrics"),
    "pods.metrics.k8s.io": ListKind("/apis/metrics.k8s.io/v1beta1/pods", "metrics.k8s.io/v1beta1", "PodMetrics"),
    "ingresses": ListKind("/apis/networking.k8s.io/v1/ingresses", "networking.k8s.io/v1", "Ingress"),
    "networkpolicies": ListKind("/apis/networking.k8s.io/v1/networkpolicies", "networking.k8s.io/v1", "NetworkPolicy"),
    # Istio's ServiceEntries, each version by its own name: fleet-audit §2.19
    # reads `v1` and falls back to `v1beta1` on a cluster older than Istio 1.22.
    "serviceentries.v1.networking.istio.io": ListKind(
        "/apis/networking.istio.io/v1/serviceentries", "networking.istio.io/v1", "ServiceEntry"
    ),
    "serviceentries.v1beta1.networking.istio.io": ListKind(
        "/apis/networking.istio.io/v1beta1/serviceentries", "networking.istio.io/v1beta1", "ServiceEntry"
    ),
    "poddisruptionbudgets": ListKind("/apis/policy/v1/poddisruptionbudgets", "policy/v1", "PodDisruptionBudget"),
    "clusterrolebindings": ListKind(
        "/apis/rbac.authorization.k8s.io/v1/clusterrolebindings", "rbac.authorization.k8s.io/v1", "ClusterRoleBinding"
    ),
    "clusterroles": ListKind("/apis/rbac.authorization.k8s.io/v1/clusterroles", "rbac.authorization.k8s.io/v1", "ClusterRole"),
    "rolebindings": ListKind("/apis/rbac.authorization.k8s.io/v1/rolebindings", "rbac.authorization.k8s.io/v1", "RoleBinding"),
    "roles": ListKind("/apis/rbac.authorization.k8s.io/v1/roles", "rbac.authorization.k8s.io/v1", "Role"),
    "storageclasses": ListKind("/apis/storage.k8s.io/v1/storageclasses", "storage.k8s.io/v1", "StorageClass"),
}
#: Cluster-scoped kinds in `LIST_KINDS` that may be paged without `-A`/`--all-namespaces`.
CLUSTER_SCOPED_LIST_KINDS: frozenset[str] = frozenset(
    {
        "nodes",
        "namespaces",
        "persistentvolumes",
        "storageclasses",
        "clusterroles",
        "clusterrolebindings",
        "mutatingwebhookconfigurations",
        "validatingwebhookconfigurations",
    }
)
KUBECTL_GET_VERB = "get"
MIN_GET_ARGS = 2
ALL_NAMESPACES_FLAGS: frozenset[str] = frozenset({"-A", "--all-namespaces"})
KUBECTL_CHUNK_SIZE_FLAG = "--chunk-size"
KUBECTL_CHUNK_SIZE_ARG = f"{KUBECTL_CHUNK_SIZE_FLAG}={PAGE_SIZE}"
ERROR_KEY = "error"
KUBECTL_NO_OUTPUT_FORMAT = "kubectl exit {rc} with no output"
PAGED_BUDGET_EXHAUSTED_FORMAT = "paged kubectl read exceeded {timeout:.0f}s deadline"
#: The short and singular spellings the collectors' kind lists use, so a list
#: such as `"deploy,sts,ds,cronjob,pod"` names the same collections kubectl
#: resolves it to.
RESOURCE_ALIASES: dict[str, str] = {
    "cronjob": "cronjobs", "cj": "cronjobs",
    "daemonset": "daemonsets", "ds": "daemonsets",
    "deployment": "deployments", "deploy": "deployments",
    "endpointslice": "endpointslices",
    "event": "events", "ev": "events",
    "hpa": "horizontalpodautoscalers", "horizontalpodautoscaler": "horizontalpodautoscalers",
    "ingress": "ingresses", "ing": "ingresses",
    "job": "jobs",
    "limitrange": "limitranges", "limits": "limitranges",
    "mutatingwebhookconfiguration": "mutatingwebhookconfigurations",
    "namespace": "namespaces", "ns": "namespaces",
    "netpol": "networkpolicies", "networkpolicy": "networkpolicies",
    "node": "nodes", "no": "nodes",
    "pdb": "poddisruptionbudgets", "poddisruptionbudget": "poddisruptionbudgets",
    "persistentvolume": "persistentvolumes", "pv": "persistentvolumes",
    "persistentvolumeclaim": "persistentvolumeclaims", "pvc": "persistentvolumeclaims",
    "pod": "pods", "po": "pods",
    "replicaset": "replicasets", "rs": "replicasets",
    "resourcequota": "resourcequotas", "quota": "resourcequotas",
    "role": "roles", "rolebinding": "rolebindings",
    "clusterrole": "clusterroles", "clusterrolebinding": "clusterrolebindings",
    "serviceaccount": "serviceaccounts", "sa": "serviceaccounts",
    "service": "services", "svc": "services",
    "statefulset": "statefulsets", "sts": "statefulsets",
    "storageclass": "storageclasses", "sc": "storageclasses",
    "validatingwebhookconfiguration": "validatingwebhookconfigurations",
}


class Run(NamedTuple):
    """One subprocess's outcome, in the shape the manifest records it."""

    argv: list[str]
    rc: int
    stdout: str
    stderr: str
    duration_s: float


RunFn = Callable[..., Run]

# What a running cluster carries from the `clusters list` item that discovered
# it, so a collector can take that cluster's node pools from the listing
# instead of a `node-pools list` of its own. Every gcloud the broker runs costs
# it most of a CPU-second, and that bounds how fast a sweep goes (#4081); the
# listing's `nodePools[]` match `node-pools list` on every field the checks
# read. Held for this run only, never written to the manifest.
LISTING_ARGV_KEY = "listing_argv"
LISTED_NODE_POOLS_KEY = "listed_node_pools"
NODE_POOLS_FIELD = "nodePools"


def listing_fields(item: dict, listing_argv: list[str]) -> dict:
    """The keys a running cluster takes from its `clusters list` item: the
    argv that listed it, and the item's `nodePools` only where the item has
    the key, so an absent field stays distinguishable from an empty list."""
    fields: dict = {LISTING_ARGV_KEY: list(listing_argv)}
    if NODE_POOLS_FIELD in item:
        fields[LISTED_NODE_POOLS_KEY] = item[NODE_POOLS_FIELD]
    return fields


def listed_node_pools(cluster: dict) -> tuple[Run | None, str]:
    """The cluster's `node-pools list` answer from the listing that discovered
    it, or `(None, why not)`, and the caller runs the real read.

    The answer is the `Run` a successful `node-pools list` printing the same
    JSON would be, so every gate and failure branch downstream treats the two
    alike. Its `argv` is the discovery command, the read that produced the
    pools, so a record built from it names a command a reader can rerun; its
    stdout is the pools as sorted-key JSON, which is what the record's digest
    covers."""
    if LISTED_NODE_POOLS_KEY not in cluster or LISTING_ARGV_KEY not in cluster:
        return None, "nodePools absent from the discovery listing"
    pools = cluster[LISTED_NODE_POOLS_KEY]
    if not isinstance(pools, list):
        return None, f"nodePools in the discovery listing is a {type(pools).__name__}, not a list"
    return Run(list(cluster[LISTING_ARGV_KEY]), 0, json.dumps(pools, sort_keys=True), "", 0.0), ""


class Discovery(NamedTuple):
    """The projects a collector sweeps, and how complete that list is."""

    projects: list[str]
    # Set when no project could be resolved at all: an empty fleet is then a
    # failure to look, and the manifest says so with a top-level `error`.
    error: str | None
    # Set when discovery resolved part of the fleet, or `--project` narrowed
    # it; the collector turns it into a row the document must account for.
    partial: str | None = None


def _text(output: str | bytes | None) -> str:
    # `TimeoutExpired` carries the child's output as bytes even under `text=True`,
    # and every reader of `Run` matches markers against a str.
    if isinstance(output, bytes):
        return output.decode(errors="replace")
    return output or ""


def shim_retry_deadline(timeout: int) -> int:
    """The retry deadline a child capped at `timeout` is told: the cap less the broker's
    `gcloud` run bound, and never negative. Under every cap a collector binds it is 0."""
    return max(0, int(timeout) - BROKER_GCLOUD_RUN_S)


def child_env(env: dict | None, timeout: int) -> dict:
    """The environment the child runs in: the caller's, or this process's, with the shim's
    retry deadline derived from the cap when the caller named none."""
    child = dict(os.environ if env is None else env)
    child.setdefault(SHIM_RETRY_DEADLINE_ENV, str(shim_retry_deadline(timeout)))
    return child


def default_run(argv: list[str], *, env: dict | None = None, timeout: int) -> Run:
    """The real subprocess call. Every driver takes `run` as a parameter and the
    tests inject a fake in its place, so nothing above this needs a live cluster."""
    t0 = time.monotonic()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, env=child_env(env, timeout), timeout=timeout)
        return Run(argv, proc.returncode, proc.stdout, proc.stderr, time.monotonic() - t0)
    except subprocess.TimeoutExpired as exc:
        return Run(argv, TIMEOUT_RC, _text(exc.stdout), _text(exc.stderr), time.monotonic() - t0)
    except Exception as exc:  # a missing binary, a bad env
        return Run(argv, -1, "", str(exc), time.monotonic() - t0)


def canonical_resource(name: str) -> str:
    """The `LIST_KINDS` key for a kind as a collector spells it, or ValueError
    for one no paged read may page: a kind outside the table is a kind the
    policy refuses. The collectors' kind lists are constants, and
    `test_collector_run` resolves every one of them, so a misspelt kind fails
    there rather than inside a sweep."""
    resource = RESOURCE_ALIASES.get(name, name)
    if resource not in LIST_KINDS:
        raise ValueError(f"{name!r} is not a collection a paged read may page")
    return resource


def collection_path(resource: str, *, namespace: str | None = None) -> str:
    """The API collection path for `resource`, scoped to `namespace` when given."""
    canonical = canonical_resource(resource)
    base = LIST_KINDS[canonical].path
    if namespace is None:
        return base
    if not NAMESPACE_SEGMENT_RE.fullmatch(namespace):
        raise ValueError(f"{namespace!r} is not a valid namespace segment for a raw read")
    prefix, segment = base.rsplit(PATH_SEPARATOR, 1)
    return f"{prefix}{PATH_SEPARATOR}{NAMESPACES_PATH_SEGMENT}{PATH_SEPARATOR}{namespace}{PATH_SEPARATOR}{segment}"


def list_argv(
    resource: str,
    *,
    limit: int | None = None,
    continue_token: str = "",
    query: dict[str, str] | None = None,
    namespace: str | None = None,
) -> list[str]:
    """The `kubectl get --raw` argv for one page of `resource`: the collection
    path (scoped to `namespace` when given) with `limit`, the extra `query`
    (a field or label selector), and the `continue` token when one is being
    followed, percent-encoded."""
    canonical = canonical_resource(resource)
    params: dict[str, str] = {LIMIT_KEY: str(limit or PAGE_SIZE_BY_RESOURCE.get(canonical, PAGE_SIZE))}
    params.update(query or {})
    if continue_token:
        params[CONTINUE_KEY] = continue_token
    path = collection_path(canonical, namespace=namespace)
    return ["kubectl", "get", KUBECTL_RAW_FLAG, f"{path}{QUERY_MARK}{urllib.parse.urlencode(params)}"]


def failed_page_text(argv: list[str]) -> str:
    """The shell text of one page's argv, for an error that names the page that
    failed: `shlex.join` of the argv, with the value of a `continue` token in
    the `--raw` path replaced by `CONTINUE_ELIDED`. A first page's text is
    unchanged; a later page keeps its path and query and loses the token, which
    a reader could neither fit in a note nor re-run."""
    shown = list(argv)
    at = shown.index(KUBECTL_RAW_FLAG) + 1 if KUBECTL_RAW_FLAG in shown else len(shown)
    if at < len(shown):
        path, mark, query = shown[at].partition(QUERY_MARK)
        if mark:
            token_prefix = f"{CONTINUE_KEY}{QUERY_ASSIGN}"
            pairs = [f"{token_prefix}{CONTINUE_ELIDED}" if pair.startswith(token_prefix) else pair for pair in query.split(QUERY_PAIR_JOIN)]
            shown[at] = f"{path}{mark}{QUERY_PAIR_JOIN.join(pairs)}"
    return shlex.join(shown)


def paged_command_text(
    resources: Iterable[str],
    *,
    query: dict[str, str] | None = None,
    namespace: str | None = None,
    kubeconfig=None,
) -> str:
    """The shell line a paged read is recorded as: each kind's first page under
    the kubeconfig the reads ran under; a reader follows `continue`. One kind is
    `KUBECONFIG=<path> kubectl get --raw …`, the assignment scoping to the one
    simple command it precedes. A chain is wrapped as
    `( export KUBECONFIG=<path>; kubectl get --raw …; … )`: the subshell exports
    the kubeconfig once for every read in it and leaves the pasting shell's
    environment alone. The prefix is bound once rather than repeated per read
    because the line is published under `audit_report.MAX_COMMAND_CHARS`, and
    fifteen copies of a profile-directory path put a collector's chain over it
    (`test_fleet_waste` holds the longest chain under the cap)."""
    reads = [shlex.join(list_argv(resource, query=query, namespace=namespace)) for resource in resources]
    if not kubeconfig:
        return CHAIN_SEPARATOR.join(reads)
    assignment = f"{KUBECONFIG_VAR}={shlex.quote(str(kubeconfig))}"
    if len(reads) == 1:
        return f"{assignment} {reads[0]}"
    return f"( export {assignment}{CHAIN_SEPARATOR}{CHAIN_SEPARATOR.join(reads)} )"


def _strip_and_stamp(items: list, listed: ListKind) -> None:
    for item in items:
        if not isinstance(item, dict):
            continue
        metadata = item.get(METADATA_KEY)
        if isinstance(metadata, dict):
            metadata.pop(MANAGED_FIELDS_KEY, None)
        item.setdefault(KIND_KEY, listed.kind)
        item.setdefault(API_VERSION_KEY, listed.api_version)


def _failed(result: Run, reason: str) -> Run:
    return result._replace(stdout="", stderr=(result.stderr.rstrip() + "\n" + reason).strip())


def paged_list(
    resource: str,
    *,
    run: RunFn,
    query: dict[str, str] | None = None,
    namespace: str | None = None,
    page_size: int | None = None,
    max_pages: int | None = None,
    digest: "hashlib._Hash | None" = None,
    **run_kwargs,
) -> tuple[list | None, Run, int]:
    """Every object of one kind, read `page_size` at a time, with each page's
    `metadata.managedFields` dropped as it is decoded and each item stamped
    with its kind. `(items, run, pages)` on success; `(None, run, pages)` with
    the failing page's `Run` when any page failed, printed nothing, printed
    something that is not JSON or not a list, or the server looped on a token:
    a partial kind is never returned as a shorter one. `max_pages` lowers the
    ceiling of `MAX_PAGES` for a read whose caller would rather not evaluate
    than read that much; past it the read fails the same way. A page that failed with
    an exit code is handed back as it ran; one that exited 0 carries the
    `PAGE_*_TEXT` naming its class at the end of its stderr, so a caller's error
    reports the reason rather than inferring one. `run_kwargs` (`env`,
    `timeout`) reach every page's `run` as the caller's `run_and_gate` passes
    them."""
    listed = LIST_KINDS[canonical_resource(resource)]
    ceiling = max_pages or MAX_PAGES
    items: list = []
    token = ""
    seen_tokens: set[str] = set()
    elapsed = 0.0
    pages = 0
    first_argv: list[str] | None = None
    while True:
        argv = list_argv(resource, limit=page_size, continue_token=token, query=query, namespace=namespace)
        first_argv = first_argv or argv
        result = run(argv, **run_kwargs)
        elapsed += result.duration_s
        pages += 1
        if result.rc != 0:
            return None, result._replace(duration_s=elapsed), pages
        if not result.stdout.strip():
            return None, _failed(result._replace(duration_s=elapsed), PAGE_EMPTY_TEXT), pages
        try:
            page = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None, _failed(result._replace(duration_s=elapsed), PAGE_NOT_JSON_TEXT), pages
        if not isinstance(page, dict) or not isinstance(page.get(ITEMS_KEY), list):
            return None, _failed(result._replace(duration_s=elapsed), PAGE_NOT_A_LIST_TEXT), pages
        if digest is not None:
            digest.update(result.stdout.encode("utf-8"))
        page_items = page[ITEMS_KEY]
        _strip_and_stamp(page_items, listed)
        items.extend(page_items)
        metadata = page.get(METADATA_KEY)
        token = (metadata.get(CONTINUE_KEY) if isinstance(metadata, dict) else "") or ""
        del page, page_items, result
        if not token:
            break
        if token in seen_tokens:
            return None, Run(argv, 0, "", PAGE_LOOP_TEXT, elapsed), pages
        if pages >= ceiling:
            ceiling_text = PAGE_CEILING_FORMAT.format(pages=max_pages) if max_pages else PAGE_CEILING_TEXT
            return None, Run(argv, 0, "", ceiling_text, elapsed), pages
        seen_tokens.add(token)
    return items, Run(first_argv, 0, "", "", elapsed), pages


def paged_dump(
    resources: Iterable[str],
    *,
    run: RunFn,
    query: dict[str, str] | None = None,
    namespace: str | None = None,
    max_pages: int | None = None,
    **run_kwargs,
) -> tuple[dict | None, Run]:
    """The collectors' multi-kind dump, read one kind at a time in pages and
    merged into kubectl's `List` shape, behind the same fail-closed gate as
    `run_and_gate`: `(None, run)` with the failing page's `Run` when any kind
    failed. On success the `Run` is the first page's argv, rc 0, and a
    summary line (`PAGED_SUMMARY_FORMAT`) as its stdout, so a manifest record
    built from it still digests the content that was read."""
    merged: list = []
    digest = hashlib.sha256()
    elapsed = 0.0
    pages = 0
    first: Run | None = None
    for resource in resources:
        items, result, kind_pages = paged_list(
            resource, run=run, query=query, namespace=namespace, max_pages=max_pages, digest=digest, **run_kwargs
        )
        elapsed += result.duration_s
        pages += kind_pages
        if items is None:
            return None, result._replace(duration_s=elapsed)
        first = first or result
        merged.extend(items)
    if first is None:
        raise ValueError("paged_dump needs at least one resource")
    summary = PAGED_SUMMARY_FORMAT.format(items=len(merged), pages=pages, digest=digest.hexdigest())
    return (
        {API_VERSION_KEY: LIST_API_VERSION, KIND_KEY: LIST_KIND, ITEMS_KEY: merged},
        Run(first.argv, 0, summary, "", elapsed),
    )


def paged_resource(args: list[str]) -> str | None:
    """Canonical `LIST_KINDS` name when `args` is a cluster-wide `get` eligible for `--raw` paging.

    Namespaced kinds require `-A`/`--all-namespaces` so a current-namespace `kubectl get` is never
    widened to all namespaces; cluster-scoped kinds may omit `-A`.
    """
    if len(args) < MIN_GET_ARGS or args[0] != KUBECTL_GET_VERB:
        return None
    flags = args[MIN_GET_ARGS:]
    if any(flag not in ALL_NAMESPACES_FLAGS for flag in flags):
        return None
    try:
        canonical = canonical_resource(args[1])
    except ValueError:
        return None
    if not flags and canonical not in CLUSTER_SCOPED_LIST_KINDS:
        return None
    return canonical


def run_paged_kubectl_json(
    resource: str,
    env: dict[str, str],
    *,
    timeout: float,
    truncated_marker: str,
    run_subprocess: Callable[..., subprocess.CompletedProcess] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> tuple[int, dict]:
    """Page a `LIST_KINDS` resource through `paged_list` under one shared wall-clock deadline."""
    runner = run_subprocess or subprocess.run
    clock = monotonic_fn or time.monotonic
    deadline = clock() + timeout
    budget_error = PAGED_BUDGET_EXHAUSTED_FORMAT.format(timeout=timeout)
    last_stdout = ""
    last_stderr = ""

    def _run_page(argv: list[str]) -> Run:
        nonlocal last_stdout, last_stderr
        remaining = deadline - clock()
        if remaining <= 0:
            return Run(argv, 1, "", budget_error, 0.0)
        try:
            res = runner(
                argv,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=remaining,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return Run(argv, 1, "", f"{failed_page_text(argv)}: {budget_error}", 0.0)
        except Exception as exc:
            return Run(argv, 1, "", str(exc), 0.0)
        last_stdout = res.stdout
        last_stderr = res.stderr.strip()
        if res.returncode == 0:
            if truncated_marker in last_stderr.lower():
                return Run(argv, 1, "", last_stderr, 0.0)
            return Run(argv, 0, res.stdout, last_stderr, 0.0)
        return Run(argv, res.returncode, "", last_stderr or KUBECTL_NO_OUTPUT_FORMAT.format(rc=res.returncode), 0.0)

    items, result, _ = paged_list(resource, run=_run_page)
    if items is not None:
        return 0, {ITEMS_KEY: items}
    if result.rc == 0 and PAGE_NOT_JSON_TEXT in result.stderr:
        try:
            json.loads(last_stdout)
        except Exception as exc:
            err_text = f"{last_stderr} ({exc})" if last_stderr else str(exc)
            return 1, {ERROR_KEY: err_text}
    return result.rc or 1, {ERROR_KEY: result.stderr or KUBECTL_NO_OUTPUT_FORMAT.format(rc=result.rc)}


PERMISSION_DENIED_RE = re.compile(
    r"permission[ _]denied|iam_permission_denied|does not have permission|denied on resource"
    r"|403 forbidden|(?:httperror|http error|http|code|status|error)(?:['\"]?\s*[=:]\s*['\"]?|\s+\(?|\s*\()403\b",
    re.IGNORECASE,
)


def append_entry_text(entry: dict, field: str, text: str) -> None:
    """Append `text` once to a semicolon-separated string field on a manifest entry."""
    clean = str(text or "").strip()
    if not clean:
        return
    existing = str(entry.get(field) or "").strip()
    if not existing:
        entry[field] = clean
    elif clean not in existing:
        entry[field] = f"{existing}; {clean}"


def run_and_gate(
    argv: list[str],
    *,
    run: RunFn,
    env: dict | None = None,
    timeout: int | None = None,
) -> tuple[object | None, Run]:
    """One JSON-producing command behind a fail-closed gate: `(None, run)` when
    the command failed, printed nothing, or printed something that is not JSON,
    so a caller never reads a truncated or empty answer as "nothing here"."""
    kwargs: dict[str, object] = {}
    if env is not None:
        kwargs["env"] = env
    if timeout is not None:
        kwargs["timeout"] = timeout
    result = run(argv, **kwargs) if kwargs else run(argv)
    if result.rc != 0 or not result.stdout.strip():
        return None, result
    try:
        return json.loads(result.stdout), result
    except json.JSONDecodeError:
        return None, result


# --------------------------------------------------------------------------- #
# Regional GCE quota reads and surge/blue-green quota headroom helpers.
# Shared by `fleet_stockout.py`, `patch_readiness.py`, and
# `fleet-upgrade-verification` (`upgrade_readiness.py` / `fleet_upgrade_report.py`).
# --------------------------------------------------------------------------- #


def region_of(location: str) -> str:
    """A zonal location (`us-central1-a`) truncated to its region
    (`us-central1`); a regional location is returned unchanged."""
    parts = (location or "").rsplit(ZONE_SEGMENT_DELIMITER, 1)
    return parts[0] if len(parts) == ZONE_SPLIT_PARTS and len(parts[1]) == ZONE_SUFFIX_CHARS else (location or "")


def region_quotas_argv(project: str, region: str) -> list[str]:
    """The `gcloud compute regions describe` argv for one project and region."""
    return [*REGION_DESCRIBE_ARGV, region, PROJECT_FLAG, project, FORMAT_FLAG, REGION_QUOTAS_FORMAT]


def fetch_region_quotas(
    project: str, region: str, *, run: RunFn
) -> tuple[list[dict] | None, Run, str | None]:
    """Read one region's Compute Engine `quotas` list fail-closed.

    Returns `(quotas, run, None)` when the read succeeds with a JSON object
    carrying a `quotas` list, else `(None, run, detail)` naming the stderr
    excerpt or structural reason why the answer was rejected.
    """
    argv = region_quotas_argv(project, region)
    parsed, result = run_and_gate(argv, run=run)
    if not isinstance(parsed, dict) or not isinstance(parsed.get(REGION_QUOTAS_FIELD), list):
        detail = (
            QUOTA_NO_PARSEABLE_OUTPUT
            if not isinstance(parsed, dict)
            else QUOTA_NO_LIST_FORMAT.format(field=REGION_QUOTAS_FIELD)
        )
        reason = result.stderr.strip()[:QUOTA_STDERR_EXCERPT_CHARS] or detail
        return None, result, reason
    return parsed[REGION_QUOTAS_FIELD], result, None


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _nonneg_int(value: object, default: int | None = None) -> int | None:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, str):
        try:
            parsed = int(value.strip())
            return parsed if parsed >= 0 else default
        except ValueError:
            return default
    return default


def index_region_quotas(quotas: list[dict] | None) -> dict[str, tuple[float, float]]:
    """Map regional GCE quota `metric -> (limit, usage)` for finite numeric rows."""
    indexed: dict[str, tuple[float, float]] = {}
    for row in quotas or []:
        if not isinstance(row, dict):
            continue
        metric = str(row.get(REGION_QUOTA_METRIC_KEY) or "").strip()
        if not metric:
            continue
        limit = _finite_number(row.get(REGION_QUOTA_LIMIT_KEY))
        raw_usage = row.get(REGION_QUOTA_USAGE_KEY, 0)
        usage = 0.0 if raw_usage is None else _finite_number(raw_usage)
        if limit is None or usage is None or limit < 0:
            continue
        indexed[metric] = (limit, max(0.0, usage))
    return indexed


def _mig_key_from_url(url: object) -> tuple[str, str] | None:
    """Extract `(zone, mig_name)` from a GCE managed instance group URL."""
    if not isinstance(url, str) or not url.strip():
        return None
    parts = url.strip().rstrip(PATH_SLASH).split(PATH_SLASH)
    if (
        len(parts) >= MIG_URL_MIN_PARTS
        and parts[-MIG_URL_MIN_PARTS] == MIG_URL_ZONES_SEGMENT
        and parts[-2] in MIG_URL_GROUP_SEGMENTS
        and parts[-3]
        and parts[-1]
    ):
        return (parts[-3], parts[-1])
    return None


def parse_mig_sizes(migs: object) -> dict[tuple[str, str], int]:
    """Map `(zone, mig_name) -> targetSize` from `compute instance-groups managed list`."""
    sizes: dict[tuple[str, str], int] = {}
    if not isinstance(migs, list):
        return sizes
    for mig in migs:
        if not isinstance(mig, dict):
            continue
        size = _nonneg_int(mig.get("targetSize"))
        if size is None:
            continue
        key = _mig_key_from_url(mig.get("selfLink"))
        if key is None:
            name = str(mig.get("name") or "").strip()
            raw_zone = str(mig.get("zone") or "").strip().rstrip(PATH_SLASH)
            zone = raw_zone.rsplit(PATH_SLASH, 1)[-1] if raw_zone else ""
            if zone and name:
                key = (zone, name)
        if key is not None:
            sizes[key] = size
    return sizes


def machine_family(machine_type: str) -> str:
    """Lowercase GCE machine family prefix (`n1` for `custom-*`, `f1-*`, `g1-*`)."""
    raw = (machine_type or "").strip().lower()
    if not raw:
        return ""
    prefix = raw.split(ZONE_SEGMENT_DELIMITER, 1)[0]
    return N1_FAMILY if prefix in N1_TYPE_PREFIXES else prefix


def machine_type_vcpus(machine_type: str) -> int | None:
    """vCPU count of a GCE machine shape, or None when the shape does not state one."""
    raw = (machine_type or "").strip().lower()
    if not raw:
        return None
    if raw in ACCELERATOR_MACHINE_VCPUS:
        return ACCELERATOR_MACHINE_VCPUS[raw]
    for pattern in (MACHINE_TYPE_VCPU_RE, CUSTOM_MACHINE_TYPE_VCPU_RE):
        match = pattern.match(raw)
        if match:
            return int(match.group(1))
    return None


def pool_upgrade_settings(pool: dict) -> dict:
    """Resolve `strategy`, `max_surge`, `max_unavailable`, and `autoscaled_blue_green`.

    Matches GKE's API defaults: an absent `upgradeSettings` block (or a bare
    `{"strategy": "SURGE"}` with neither surge field set) uses `maxSurge=1,
    maxUnavailable=0`. When `maxUnavailable` is explicitly set in a `SURGE`
    block and `maxSurge` is omitted, proto3 omitted `maxSurge: 0`.
    """
    settings = pool.get(UPGRADE_SETTINGS_KEY) if isinstance(pool, dict) else None
    if not isinstance(settings, dict):
        return {
            "strategy": SURGE_STRATEGY_SURGE,
            "max_surge": DEFAULT_SURGE_MAX_SURGE,
            "max_unavailable": DEFAULT_SURGE_MAX_UNAVAILABLE,
            "autoscaled_blue_green": False,
        }
    strategy = str(settings.get(STRATEGY_KEY) or SURGE_STRATEGY_SURGE)
    blue_green = settings.get(BLUE_GREEN_SETTINGS_KEY)
    autoscaled_bg = (
        strategy == SURGE_STRATEGY_BLUE_GREEN
        and isinstance(blue_green, dict)
        and AUTOSCALED_ROLLOUT_POLICY_KEY in blue_green
    )
    if MAX_SURGE_KEY in settings:
        max_surge = _nonneg_int(settings.get(MAX_SURGE_KEY), 0) or 0
    elif MAX_UNAVAILABLE_KEY in settings:
        max_surge = 0
    else:
        max_surge = DEFAULT_SURGE_MAX_SURGE
    max_unavailable = _nonneg_int(settings.get(MAX_UNAVAILABLE_KEY), DEFAULT_SURGE_MAX_UNAVAILABLE) or 0
    return {
        "strategy": strategy,
        "max_surge": max_surge,
        "max_unavailable": max_unavailable,
        "autoscaled_blue_green": autoscaled_bg,
    }


def _node_zone(node: dict, fallback_location: str) -> str:
    labels = (node.get(METADATA_KEY) or {}).get("labels") or {}
    zone = labels.get(TOPOLOGY_ZONE_LABEL_KEY)
    if isinstance(zone, str) and zone.strip():
        return zone.strip()
    provider_id = (node.get("spec") or {}).get("providerID") or ""
    if isinstance(provider_id, str) and provider_id.startswith(GCE_PROVIDER_PREFIX):
        parts = provider_id[len(GCE_PROVIDER_PREFIX) :].split(PATH_SLASH)
        if len(parts) >= GCE_PROVIDER_MIN_PARTS and parts[1]:
            return parts[1]
    return fallback_location


def pool_live_nodes_by_zone(
    pool: dict,
    cluster: dict,
    *,
    nodes: list[dict] | None = None,
    mig_sizes: dict[tuple[str, str], int] | None = None,
) -> dict[str, int]:
    """Live node count per zone for `pool`.

    Prefers live Kubernetes `Node` objects when provided, then GCE MIG
    `targetSize` values keyed by `(zone, mig_name)` for the pool's
    `instanceGroupUrls`, and falls back to `pool.initialNodeCount` across the
    pool's zones. A scale-to-zero / zero-node pool returns `{}`.
    """
    pool_name = str(pool.get("name") or "")
    fallback_location = str(cluster.get("location") or cluster.get("zone") or "")
    if nodes is not None:
        counts: dict[str, int] = {}
        for node in nodes:
            if not isinstance(node, dict):
                continue
            labels = (node.get(METADATA_KEY) or {}).get("labels") or {}
            if labels.get(NODEPOOL_LABEL_KEY) != pool_name:
                continue
            zone = _node_zone(node, fallback_location)
            counts[zone] = counts.get(zone, 0) + 1
        return counts
    if mig_sizes:
        urls = pool.get("instanceGroupUrls") or []
        matched: dict[str, int] = {}
        found_any = False
        for url in urls:
            key = _mig_key_from_url(url)
            if key is not None and key in mig_sizes:
                found_any = True
                zone = key[0]
                if mig_sizes[key] > 0:
                    matched[zone] = matched.get(zone, 0) + mig_sizes[key]
        if found_any:
            return matched
    initial = _nonneg_int(pool.get("initialNodeCount"), 0) or 0
    if initial <= 0:
        return {}
    raw_zones = pool.get("locations") or cluster.get("locations") or ([fallback_location] if fallback_location else [""])
    zones = [str(z) for z in raw_zones if isinstance(z, str) and z]
    if not zones:
        zones = [""]
    return {zone: initial for zone in zones}


def pool_surge_nodes_needed(
    pool: dict,
    cluster: dict,
    *,
    nodes: list[dict] | None = None,
    mig_sizes: dict[tuple[str, str], int] | None = None,
) -> tuple[int, int, dict]:
    """Return `(surge_nodes_needed, live_nodes_total, settings)` for `pool`.

    GKE bounds surge nodes per zone by the live nodes in that zone
    (`min(maxSurge, live_in_zone)`). Standard blue-green duplicates the full
    live pool; autoscaled blue-green starts its green pool empty (0 upfront
    surge nodes). A zero-node pool needs 0 surge nodes.
    """
    settings = pool_upgrade_settings(pool)
    by_zone = pool_live_nodes_by_zone(pool, cluster, nodes=nodes, mig_sizes=mig_sizes)
    live_total = sum(count for count in by_zone.values() if count > 0)
    if live_total <= 0:
        return 0, 0, settings
    if settings["strategy"] == SURGE_STRATEGY_BLUE_GREEN:
        if settings["autoscaled_blue_green"]:
            return 0, live_total, settings
        return live_total, live_total, settings
    max_surge = settings["max_surge"]
    if max_surge <= 0:
        return 0, live_total, settings
    surge_total = sum(min(max_surge, count) for count in by_zone.values() if count > 0)
    return surge_total, live_total, settings


def _select_quota_metric(
    base_metric: str,
    quota_map: dict[str, tuple[float, float]],
    *,
    preemptible: bool,
) -> str | None:
    """Pick the active regional quota metric for `base_metric`, respecting Spot/Preemptible."""
    if preemptible:
        preemptible_metric = f"{PREEMPTIBLE_QUOTA_PREFIX}{base_metric}"
        if preemptible_metric in quota_map and quota_map[preemptible_metric][0] > 0:
            return preemptible_metric
    return base_metric if base_metric in quota_map else None


def _select_cpu_quota_metric(
    family: str,
    quota_map: dict[str, tuple[float, float]],
    *,
    preemptible: bool,
) -> str | None:
    """Pick the single active regional CPU quota metric for a node pool.

    Only N1 (including `custom-*`, `f1-*`, `g1-*`) and E2 draw from the
    regional `CPUS` quota. Every other machine family draws from its own
    dedicated `<FAMILY>_CPUS` metric (`N2_CPUS`, `C3_CPUS`, etc.) and never
    falls back to `CPUS`. For Spot/Preemptible pools on a dedicated family,
    Compute Engine checks `PREEMPTIBLE_<FAMILY>_CPUS` when its limit is
    positive, else `PREEMPTIBLE_CPUS` when its limit is positive, else the
    dedicated `<FAMILY>_CPUS` metric. `regions describe` lists no such metric
    for N4, C4, C4D and the other newer families (their limits are Service
    Usage's `cpus_per_vm_family`), so for those this returns None and
    `cpu_family_quota_unmeasured` says so.
    """
    if not family:
        return None
    if family in GENERAL_CPU_QUOTA_FAMILIES:
        return _select_quota_metric(QUOTA_METRIC_CPUS, quota_map, preemptible=preemptible)
    family_base = f"{family.upper()}{FAMILY_CPU_QUOTA_SUFFIX}"
    if preemptible:
        family_preemptible = f"{PREEMPTIBLE_QUOTA_PREFIX}{family_base}"
        if family_preemptible in quota_map and quota_map[family_preemptible][0] > 0:
            return family_preemptible
        general_preemptible = f"{PREEMPTIBLE_QUOTA_PREFIX}{QUOTA_METRIC_CPUS}"
        if general_preemptible in quota_map and quota_map[general_preemptible][0] > 0:
            return general_preemptible
    return family_base if family_base in quota_map else None


def cpu_family_quota_unmeasured(
    family: str,
    quota_map: dict[str, tuple[float, float]],
    *,
    preemptible: bool,
) -> bool:
    """Whether a pool of `family` draws from a Service Usage per-family CPU
    bucket (`PER_FAMILY_CPU_QUOTA_FAMILIES`) that `quota_map`, a `regions
    describe` read, has no metric for, so its CPU demand cannot be checked."""
    return family in PER_FAMILY_CPU_QUOTA_FAMILIES and _select_cpu_quota_metric(family, quota_map, preemptible=preemptible) is None


def pool_surge_quota_unmeasured(
    pool: dict,
    cluster: dict,
    quotas: list[dict] | dict[str, tuple[float, float]] | None,
    *,
    nodes: list[dict] | None = None,
    mig_sizes: dict[tuple[str, str], int] | None = None,
) -> str | None:
    """The `<FAMILY>_CPUS` metric `quotas` lacks for a pool whose surge or
    green vCPUs `evaluate_pool_surge_quota` therefore could not check (its
    family's CPU limit is a Service Usage per-family bucket); None otherwise
    (Autopilot, no surge nodes, no quota read, a family whose metric is listed
    or that has no per-family bucket). The pool's other quotas are still
    checked. A shape with no vCPU count in its name (`x4-960-16t`) is still
    named: the note prints no count."""
    if (cluster.get("autopilot") or {}).get("enabled"):
        return None
    quota_map = quotas if isinstance(quotas, dict) else index_region_quotas(quotas)
    if not quota_map:
        return None
    config = pool.get("config") if isinstance(pool.get("config"), dict) else {}
    family = machine_family(str(config.get("machineType") or "").strip())
    preemptible = bool(config.get("spot")) or bool(config.get("preemptible"))
    if not cpu_family_quota_unmeasured(family, quota_map, preemptible=preemptible):
        return None
    surge_nodes, _, _ = pool_surge_nodes_needed(pool, cluster, nodes=nodes, mig_sizes=mig_sizes)
    # A pool needing no surge node (scaled to zero, maxSurge 0) has no demand
    # to measure, as §3.12's "Do NOT flag" says; its note comes and goes with it.
    if surge_nodes <= 0:
        return None
    return f"{family.upper()}{FAMILY_CPU_QUOTA_SUFFIX}"


def surge_quota_unmeasured_note(cluster: dict, pools: list[dict], metrics: list[str], *, region: str = "") -> str | None:
    """One note for the `pools` (`nodePools[]` entries) whose family's CPU quota
    `pool_surge_quota_unmeasured` found unmeasured, with `metrics` the metrics
    it returned for them: pool names sorted and metrics deduplicated, so the
    note digests the same on every run of an unchanged cluster. None when
    `pools` is empty."""
    if not pools:
        return None
    named = sorted(
        UNMEASURED_POOL_FORMAT.format(
            pool=str(pool.get("name") or ""),
            machine_type=str((pool.get("config") if isinstance(pool.get("config"), dict) else {}).get("machineType") or "").strip(),
        )
        for pool in pools
    )
    resolved_region = region or region_of(str(cluster.get("location") or cluster.get("zone") or ""))
    return SURGE_FAMILY_QUOTA_UNMEASURED_NOTE.format(
        pools=UNMEASURED_LIST_SEPARATOR.join(named),
        region=resolved_region or UNKNOWN_REGION_LABEL,
        metrics=UNMEASURED_LIST_SEPARATOR.join(sorted(set(metrics))),
    )


def _pool_uses_private_nodes(pool: dict, cluster: dict) -> bool:
    pool_net = pool.get("networkConfig")
    if isinstance(pool_net, dict) and isinstance(pool_net.get("enablePrivateNodes"), bool):
        return pool_net["enablePrivateNodes"]
    private_cfg = cluster.get("privateClusterConfig")
    if isinstance(private_cfg, dict) and isinstance(private_cfg.get("enablePrivateNodes"), bool):
        return private_cfg["enablePrivateNodes"]
    cluster_net = cluster.get("networkConfig")
    return bool(isinstance(cluster_net, dict) and cluster_net.get("defaultEnablePrivateNodes"))


def _format_quota_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(round(value)))
    return f"{value:.1f}"


def evaluate_pool_surge_quota(
    pool: dict,
    cluster: dict,
    quotas: list[dict] | dict[str, tuple[float, float]] | None,
    *,
    region: str = "",
    nodes: list[dict] | None = None,
    mig_sizes: dict[tuple[str, str], int] | None = None,
) -> dict | None:
    """Cross-check one node pool's surge or blue-green quota delta against regional GCE quotas.

    Returns None when the cluster is Autopilot, the pool needs 0 surge nodes,
    no checked regional metric is short, or `quotas` has no applicable metrics.
    Otherwise returns a structured finding dict carrying `pool`, `machine_type`,
    `strategy`, `max_surge`, `live_nodes`, `surge_nodes`, `region`, and
    `shortfalls[]`. A pool on a per-family CPU bucket `quotas` lists no metric
    for has its CPUs unchecked: `pool_surge_quota_unmeasured` names it.
    """
    if (cluster.get("autopilot") or {}).get("enabled"):
        return None
    surge_nodes, live_nodes, settings = pool_surge_nodes_needed(
        pool, cluster, nodes=nodes, mig_sizes=mig_sizes
    )
    if surge_nodes <= 0:
        return None
    quota_map = quotas if isinstance(quotas, dict) else index_region_quotas(quotas)
    if not quota_map:
        return None
    config = pool.get("config") if isinstance(pool.get("config"), dict) else {}
    machine_type = str(config.get("machineType") or "").strip()
    preemptible = bool(config.get("spot")) or bool(config.get("preemptible"))
    resolved_region = region or region_of(str(cluster.get("location") or cluster.get("zone") or ""))

    demands: list[tuple[str, float, str]] = []
    seen_metrics: set[str] = set()

    def add_demand(metric: str | None, needed: float, unit: str) -> None:
        if not metric or metric in seen_metrics or needed <= 0 or metric not in quota_map:
            return
        seen_metrics.add(metric)
        demands.append((metric, needed, unit))

    vcpus = machine_type_vcpus(machine_type)
    if vcpus is not None and vcpus > 0:
        vcpu_needed = float(surge_nodes * vcpus)
        family = machine_family(machine_type)
        add_demand(_select_cpu_quota_metric(family, quota_map, preemptible=preemptible), vcpu_needed, UNIT_VCPU)

    gpu_totals: dict[str, int] = {}
    for acc in config.get("accelerators") or []:
        if not isinstance(acc, dict):
            continue
        acc_type = str(acc.get("acceleratorType") or "").strip().lower()
        base_gpu = GPU_QUOTA_METRICS.get(acc_type)
        if not base_gpu:
            continue
        count = _nonneg_int(acc.get("acceleratorCount"), DEFAULT_ACCELERATOR_COUNT) or 0
        if count <= 0:
            continue
        selected = _select_quota_metric(base_gpu, quota_map, preemptible=preemptible)
        if selected:
            gpu_totals[selected] = gpu_totals.get(selected, 0) + surge_nodes * count
    for gpu_metric in sorted(gpu_totals):
        add_demand(gpu_metric, float(gpu_totals[gpu_metric]), UNIT_GPU)

    disk_size_gb = _nonneg_int(config.get("diskSizeGb"), DEFAULT_BOOT_DISK_SIZE_GB) or 0
    disk_type = str(config.get("diskType") or DEFAULT_BOOT_DISK_TYPE).strip().lower()
    disk_metric = DISK_QUOTA_METRICS.get(disk_type)
    if disk_metric and disk_size_gb > 0:
        add_demand(disk_metric, float(surge_nodes * disk_size_gb), UNIT_GB)

    if not _pool_uses_private_nodes(pool, cluster):
        add_demand(QUOTA_METRIC_IN_USE_ADDRESSES, float(surge_nodes * EXTERNAL_IPS_PER_NODE), UNIT_EXTERNAL_IP)

    shortfalls = []
    for metric, needed, unit in demands:
        limit, usage = quota_map[metric]
        headroom = max(0.0, limit - usage)
        if needed > headroom:
            shortfalls.append(
                {
                    "metric": metric,
                    "needed": needed,
                    "headroom": headroom,
                    "usage": usage,
                    "limit": limit,
                    "unit": unit,
                }
            )
    if not shortfalls:
        return None
    return {
        "pool": str(pool.get("name") or ""),
        "machine_type": machine_type or UNKNOWN_MACHINE_TYPE_LABEL,
        "strategy": settings["strategy"],
        "max_surge": settings["max_surge"],
        "live_nodes": live_nodes,
        "surge_nodes": surge_nodes,
        "region": resolved_region,
        "shortfalls": shortfalls,
    }


def format_surge_quota_shortfall(finding: dict) -> str:
    """Render one pool's surge-quota shortfall as a concise single-line evidence string."""
    strategy = finding["strategy"]
    if strategy == SURGE_STRATEGY_BLUE_GREEN:
        strategy_detail = SURGE_STRATEGY_BLUE_GREEN
        node_noun = GREEN_NODE_NOUN
    else:
        strategy_detail = SURGE_STRATEGY_DETAIL_FORMAT.format(max_surge=finding["max_surge"])
        node_noun = SURGE_NODE_NOUN
    region = finding.get("region") or ""
    clauses = []
    for item in finding["shortfalls"]:
        fmt = SHORTFALL_CLAUSE_FORMAT if region else SHORTFALL_CLAUSE_NO_REGION_FORMAT
        clauses.append(
            fmt.format(
                needed=_format_quota_number(item["needed"]),
                unit=item["unit"],
                metric=item["metric"],
                region=region,
                headroom=_format_quota_number(item["headroom"]),
                usage=_format_quota_number(item["usage"]),
                limit=_format_quota_number(item["limit"]),
            )
        )
    return SURGE_EXCERPT_FORMAT.format(
        pool=finding["pool"],
        machine_type=finding["machine_type"],
        strategy_detail=strategy_detail,
        live_nodes=finding["live_nodes"],
        surge_nodes=finding["surge_nodes"],
        node_noun=node_noun,
        clauses=SHORTFALL_JOIN.join(clauses),
    )
