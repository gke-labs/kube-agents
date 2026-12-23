#!/usr/bin/env python3
"""cluster_inventory_collect.py: the single-cluster inventory audit as one command.

The onboarding sweep's Step 3 (`bootstrap_scan_gate.py` task body,
`governance/inventory.md`) has the sweep's own worker audit every cluster the
Cluster Agent cards do not cover: the clusters with no Cluster Agent and, since
the first-run card cap (#3702), the clusters past it. Walking Steps 2 to 4 of
`cluster_inventory_audit_sop.md` by hand costs the worker twenty to forty tool
calls per cluster, and three such walks do not fit the platform profile's
kanban worker budget; the sweep then completes with one cluster recorded, or
runs past the hand-off's wait (#4115). This script reads the same facts in
three reads and writes the SOP's Step 5 ``metadata`` object where the
onboarding hand-off reads it, one file per cluster under ``SWEEP_DIR``; the
worker names the cluster on its card and nothing more, because a worker that
relays the object through its completion call has lost it (partial objects on
one model, booleans on another, #4115). The object is printed as well.

Three reads: ``gcloud container clusters describe`` for the topology, through
the credential proxy's gcloud shim; a paged workload dump (Deployments,
StatefulSets, DaemonSets, Jobs) and a paged dump of namespaces with their
ResourceQuotas and LimitRanges, as ``kubectl get --raw`` pages through the
kube-proxy kubeconfig the sandbox's ``get-credentials`` writes (#3760), which
needs the sandbox image's kubectl 1.34 or later (#4739). Nine reads plus one
page per 500 objects of a kind, each up to 60 s, under a run-wide budget of
READ_BUDGET_SECONDS, so the script returns inside the terminal's 600 s cap. A
read that fails, or finds no budget left, is a ``gaps`` entry, never a guess:
the unread fields are null, and the object still names its project and
cluster, so the hand-off lists the cluster with its gap rather than losing it.

Findings carry the SOP's own slugs and nothing the first-run audits own.
Workloads in provider namespaces (kube-system and the ``gke-``/``gmp-``
families) are listed in ``workloads`` but raise no finding: the hand-off
marks a finding there ``provider_managed`` and the ranking stage scores it
apart, and the by-hand audit this replaces reports on the user's workloads.

    cluster_inventory_collect.py --project P --location L --cluster C --sweep-id T [--sweep-dir DIR] [--out FILE]
    cluster_inventory_collect.py --record --project P --location L --cluster C
    cluster_inventory_collect.py --merge-records P/L/C=FILE [P/L/C=FILE ...] [--out FILE]

The last two are the fleet-audit profile's onboarding task (#5623): a
``cluster`` child prints its cluster's object as one sealed record line and
writes no file, and the parent, which reads no cluster, reads its children's
saved results (see "Profile records" below).

The file carries the sweep card it belongs to: ``--sweep-id``, required
unless the dispatcher's ``HERMES_KANBAN_TASK`` names the card (it does in the
card's workspace); the hand-off takes only a file stamped with its own sweep.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import time
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent))
import collect  # noqa: E402
import collector_run  # noqa: E402
# On collect's path (the shared scripts directory, beside collector_run).
from declared_intent_search import publishable_text  # noqa: E402

# The SOP's check slugs (cluster_inventory_audit_sop.md, Step 5).
CHECK_PROBES_STARTUP = "probes-startup"
CHECK_READONLY_ROOT_FS = "readonly-root-fs"
CHECK_ADDED_CAPABILITIES = "added-capabilities"
CHECK_NO_RESOURCEQUOTA = "no-resourcequota"
CHECK_SHIELDED_NODES = "shielded-nodes"
CHECK_DATAPATH_PROVIDER = "datapath-provider"
CHECK_MANAGED_PROMETHEUS = "managed-prometheus"
CHECK_NO_AUTOUPGRADE = "no-autoupgrade"
CHECK_STATIC_SA_KEY = "static-sa-key"
# Step 4.1's "no collector is reachable at all"; the SOP's table gives it no slug.
CHECK_NO_OTEL_COLLECTOR = "no-otel-collector"
# Every check this collector decides, in the SOP's table order: the roster a
# profile record accounts for, each check run, not applicable or unevaluated.
ROSTER = (
    CHECK_PROBES_STARTUP, CHECK_NO_RESOURCEQUOTA, CHECK_READONLY_ROOT_FS, CHECK_SHIELDED_NODES,
    CHECK_DATAPATH_PROVIDER, CHECK_MANAGED_PROMETHEUS, CHECK_NO_AUTOUPGRADE, CHECK_STATIC_SA_KEY,
    CHECK_ADDED_CAPABILITIES, CHECK_NO_OTEL_COLLECTOR,
)
# The three reads, and which each check needs: a check runs only when every
# read it needs answered, and its evidence is the last read named, the one
# whose output decides it.
READ_TOPOLOGY = "topology"
READ_WORKLOADS = "workloads"
READ_GOVERNANCE = "governance"
CHECK_READS = {
    CHECK_PROBES_STARTUP: (READ_WORKLOADS,),
    CHECK_NO_RESOURCEQUOTA: (READ_GOVERNANCE,),
    CHECK_READONLY_ROOT_FS: (READ_WORKLOADS,),
    CHECK_SHIELDED_NODES: (READ_TOPOLOGY,),
    CHECK_DATAPATH_PROVIDER: (READ_TOPOLOGY,),
    CHECK_MANAGED_PROMETHEUS: (READ_TOPOLOGY,),
    CHECK_NO_AUTOUPGRADE: (READ_TOPOLOGY,),
    CHECK_STATIC_SA_KEY: (READ_WORKLOADS,),
    CHECK_ADDED_CAPABILITIES: (READ_WORKLOADS,),
    CHECK_NO_OTEL_COLLECTOR: (READ_TOPOLOGY, READ_WORKLOADS),
}
# Checks cluster_findings skips on Autopilot, where the node settings are Google's.
STANDARD_ONLY_CHECKS = (CHECK_SHIELDED_NODES, CHECK_NO_AUTOUPGRADE)
AUTOPILOT_NOT_APPLICABLE = "an Autopilot cluster's nodes are managed by Google Cloud"
READ_DID_NOT_ANSWER = "the {read} read did not answer (see the gaps)"

AREA_SECURITY = "security"
AREA_RELIABILITY = "reliability"
AREA_OBSERVABILITY = "observability"
SEVERITY_HIGH = "high"
SEVERITY_MEDIUM = "medium"
SEVERITY_LOW = "low"

# An added SYS_ADMIN counts as a privileged container, which the first-run
# audits report; the SOP keeps it out of `added-capabilities`.
PRIVILEGED_CAPABILITY = "SYS_ADMIN"

# The kinds Step 3 lists, as the paged reader names them.
WORKLOAD_RESOURCES = "deployments,statefulsets,daemonsets,jobs"
GOVERNANCE_RESOURCES = "namespaces,resourcequotas,limitranges"
KIND_NAMESPACE = "Namespace"
KIND_RESOURCE_QUOTA = "ResourceQuota"
KIND_LIMIT_RANGE = "LimitRange"
KIND_DEPLOYMENT = "Deployment"
KIND_STATEFULSET = "StatefulSet"
KIND_DAEMONSET = "DaemonSet"
KIND_JOB = "Job"
WORKLOAD_KINDS = (KIND_DEPLOYMENT, KIND_STATEFULSET, KIND_DAEMONSET, KIND_JOB)

# bootstrap_handoff.PROVIDER_NAMESPACES and PROVIDER_NAMESPACE_PREFIXES: the
# namespaces the platform provider runs. Repeated here because that module
# lives in the agent pod and this script runs in the shell sandbox.
PROVIDER_NAMESPACES = ("kube-system", "kube-public", "kube-node-lease")
PROVIDER_NAMESPACE_PREFIXES = ("gke-", "gmp-")

# GKE API values the topology reads.
DATAPATH_V2 = "ADVANCED_DATAPATH"
# Namespaces and names that identify an OpenTelemetry collector (Step 4.1).
OTEL_MANAGED_NAMESPACE = "gke-managed-otel"
OTEL_NAME_WORDS = ("otel-collector", "opentelemetry")
OBSERVABILITY_MANAGED = "gke-managed-otel"
OBSERVABILITY_SELF_HOSTED = "self-hosted"
OBSERVABILITY_NONE = "none"
# Step 3.3's deployment toolchains, by the namespace each one installs into,
# in the order the first match wins.
TOOLCHAIN_NAMESPACES = (
    ("config-management-system", "Config Sync"),
    ("argocd", "Argo CD"),
    ("flux-system", "Flux"),
)
HELM_MANAGED_BY = "Helm"
MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
HELM_RELEASE_ANNOTATION = "meta.helm.sh/release-name"
TOOLCHAIN_HELM = "Helm releases"
TOOLCHAIN_NONE = "none observed"
# How a workload shows it exports telemetry (Step 5's `telemetry` values).
TELEMETRY_OTLP = "otlp"
TELEMETRY_PROMETHEUS = "prometheus-scrape"
TELEMETRY_NONE = "none"
OTLP_ENV_PREFIX = "OTEL_EXPORTER_OTLP"
PROMETHEUS_SCRAPE_ANNOTATION = "prometheus.io/scrape"
# The variable a workload's container hands a static service-account key file
# in by: a name this collector looks for in pod specs, never one it reads.
STATIC_KEY_VARIABLE = "GOOGLE_APPLICATION_CREDENTIALS"
AUTOSCALING_OFF = "off"
AUTOSCALING_FORMAT = "{min}-{max}"
# The SOP step each read answers, named in its gap.
STEP_TOPOLOGY = "Step 2"
STEP_WORKLOADS = "Step 3"
TRUE_WORD = "true"
# What a cluster description that is not a JSON object is reported as.
DESCRIBE_NOT_AN_OBJECT = "the cluster description was not a JSON object"
# How much of a failed command's stderr a gap quotes.
GAP_STDERR_CHARS = 200
# The whole run's read budget: the terminal that runs this script is capped at
# TERMINAL_TIMEOUT_SECONDS (agents/platform/AGENTS.md, the foreground maximum),
# and nine reads plus one page per 500 objects of a kind, each up to
# collect.DEFAULT_TIMEOUT_S, can pass it on a large, slow cluster. Every read
# gets the time left under this budget, and a read that finds none left is a
# gap, so the script always returns before the terminal gives up on it.
TERMINAL_TIMEOUT_SECONDS = 600
READ_BUDGET_SECONDS = 480
BUDGET_EXHAUSTED = "the read budget of {budget} s was spent before this read, so it did not run"
# Where the object goes for the hand-off (bootstrap_handoff.SWEEP_DIR and
# SWEEP_FILE_FORMAT; test_cluster_inventory_collect.py holds the copies equal),
# stamped with when it was collected and the sweep card it belongs to, which
# the dispatcher hands the worker as HERMES_KANBAN_TASK.
SWEEP_DIR = "/opt/data/INVENTORY.sweep"
SWEEP_FILE_FORMAT = "{project}__{location}__{cluster}.json"
SWEEP_FILE_STAMP_AT = "collected_at"
SWEEP_FILE_STAMP_SWEEP = "sweep_id"
SWEEP_CARD_ENV = "HERMES_KANBAN_TASK"
# The hand-off refuses a file over this many bytes (bootstrap_handoff.SWEEP_FILE_MAX_BYTES,
# pinned equal by the tests), so the object is written compact and, when it still
# will not fit, with its lists cut from the end and a gap naming the count.
SWEEP_FILE_MAX_BYTES = 1 << 20
CUT_TO_FIT_LISTS = ("workloads", "findings")
# A record carries no workload or governance rows (RECORD_INVENTORY_KEYS), so
# its findings are the only list it cuts.
CUT_TO_FIT_RECORD_LISTS = ("findings",)
CUT_TO_FIT = "{key}: {cut} of {total} cut from the end so {what} fits {whose} cap of {cap} bytes"
CUT_TO_FIT_FILE = ("the file", "the hand-off's")
CUT_TO_FIT_RECORD = ("the record", "a child's result's")
TMP_SUFFIX = ".tmp"
# bootstrap_handoff.IDENTITY_COMPONENT_RE: the hand-off reads a file only for an
# identity of bare names, and the file is named from these three arguments.
IDENTITY_COMPONENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
EXIT_OK = 0
EXIT_RECORD_TOO_LONG = 1
EXIT_WRITE_FAILED = 1

Run = collector_run.Run
RunFn = collect.RunFn
default_run = functools.partial(collector_run.default_run, timeout=collect.DEFAULT_TIMEOUT_S)
failed_page_text = collector_run.failed_page_text
TIMEOUT_RC = collector_run.TIMEOUT_RC


def _describe_argv(project: str, location: str, cluster: str) -> list[str]:
    return [
        "gcloud", "container", "clusters", "describe", cluster,
        "--location", location, "--project", project, "--format", "json",
    ]


def _gap(step: str, argv: list[str], result: Run) -> str:
    text = result.stderr.strip() or result.stdout.strip()
    return f"{step}: `{failed_page_text(argv)}` failed (rc={result.rc}): {text[:GAP_STDERR_CHARS]}"


def _provider_managed(namespace: str) -> bool:
    return namespace in PROVIDER_NAMESPACES or namespace.startswith(PROVIDER_NAMESPACE_PREFIXES)


def _items(dump: dict | None, kind: str) -> list[dict]:
    return [i for i in (dump or {}).get("items", []) or [] if isinstance(i, dict) and i.get("kind") == kind]


def _containers(workload: dict) -> list[dict]:
    template = ((workload.get("spec") or {}).get("template") or {}).get("spec") or {}
    return [c for c in (template.get("containers") or []) if isinstance(c, dict)]


def _pod_annotations(workload: dict) -> dict:
    return (((workload.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("annotations") or {}


def _replicas(workload: dict) -> str:
    spec, status = workload.get("spec") or {}, workload.get("status") or {}
    kind = workload.get("kind")
    if kind == KIND_DAEMONSET:
        return f"{status.get('numberReady') or 0}/{status.get('desiredNumberScheduled') or 0}"
    if kind == KIND_JOB:
        return f"{status.get('succeeded') or 0}/{spec.get('completions') or 1}"
    return f"{status.get('readyReplicas') or 0}/{spec.get('replicas') if spec.get('replicas') is not None else 1}"


def _telemetry(workload: dict) -> str:
    for c in _containers(workload):
        for env in c.get("env") or []:
            if isinstance(env, dict) and str(env.get("name", "")).startswith(OTLP_ENV_PREFIX):
                return TELEMETRY_OTLP
    if str(_pod_annotations(workload).get(PROMETHEUS_SCRAPE_ANNOTATION, "")).lower() == TRUE_WORD:
        return TELEMETRY_PROMETHEUS
    return TELEMETRY_NONE


def _added_capabilities(workload: dict) -> list[str]:
    added: list[str] = []
    for c in _containers(workload):
        for cap in ((c.get("securityContext") or {}).get("capabilities") or {}).get("add") or []:
            name = str(cap).upper()
            if name not in added:
                added.append(name)
    return added


def _uses_static_key(workload: dict) -> bool:
    return any(
        isinstance(env, dict) and env.get("name") == STATIC_KEY_VARIABLE
        for c in _containers(workload)
        for env in c.get("env") or []
    )


def workload_entry(workload: dict) -> dict:
    """One Step 5 ``workloads`` entry from a workload object."""
    containers = _containers(workload)
    meta = workload.get("metadata") or {}
    return {
        "namespace": meta.get("namespace", ""),
        "name": meta.get("name", ""),
        "kind": workload.get("kind", ""),
        "replicas": _replicas(workload),
        "probes": {"startup": bool(containers) and all(c.get("startupProbe") for c in containers)},
        "telemetry": _telemetry(workload),
        "security_context": {
            "read_only_root_fs": bool(containers)
            and all((c.get("securityContext") or {}).get("readOnlyRootFilesystem") is True for c in containers),
            "added_capabilities": _added_capabilities(workload),
        },
    }


def _finding(check: str, severity: str, area: str, namespace: str, workload: str, issue: str, rec: str) -> dict:
    return {
        "check": check, "severity": severity, "area": area, "namespace": namespace,
        "workload": workload, "issue": issue, "recommendation": rec,
    }


def workload_findings(entry: dict) -> list[dict]:
    """The SOP's per-workload findings for one ``workloads`` entry."""
    ns, name = entry["namespace"], entry["name"]
    if _provider_managed(ns):
        return []
    out = []
    label = f"{entry['kind']} {ns}/{name}"
    if not entry["probes"]["startup"]:
        out.append(_finding(
            CHECK_PROBES_STARTUP, SEVERITY_MEDIUM, AREA_RELIABILITY, ns, name,
            f"{label} has a container with no startupProbe",
            "Add a startupProbe so a slow start is not killed by the liveness probe",
        ))
    sc = entry["security_context"]
    if not sc["read_only_root_fs"]:
        out.append(_finding(
            CHECK_READONLY_ROOT_FS, SEVERITY_MEDIUM, AREA_SECURITY, ns, name,
            f"{label} has a container without readOnlyRootFilesystem: true",
            "Set securityContext.readOnlyRootFilesystem: true and mount writable paths as volumes",
        ))
    added = [c for c in sc["added_capabilities"] if c != PRIVILEGED_CAPABILITY]
    if added:
        out.append(_finding(
            CHECK_ADDED_CAPABILITIES, SEVERITY_HIGH, AREA_SECURITY, ns, name,
            f"{label} adds Linux capabilities {', '.join(added)}",
            "Drop the added capabilities or move the work to a component that needs them",
        ))
    # The kind names the object with the workload's name: a Deployment and a
    # Job may share one in a namespace.
    return [dict(f, kind=entry["kind"]) for f in out]


def static_key_findings(workloads: list[dict]) -> list[dict]:
    out = []
    for w in workloads:
        meta = w.get("metadata") or {}
        ns = meta.get("namespace", "")
        if _provider_managed(ns) or not _uses_static_key(w):
            continue
        out.append(dict(_finding(
            CHECK_STATIC_SA_KEY, SEVERITY_HIGH, AREA_SECURITY, ns, meta.get("name", ""),
            f"{w.get('kind')} {ns}/{meta.get('name', '')} reaches Google Cloud APIs with a static key file ({STATIC_KEY_VARIABLE})",
            "Use Workload Identity: annotate the Kubernetes ServiceAccount with iam.gke.io/gcp-service-account",
        ), kind=w.get("kind", "")))
    return out


def namespace_governance(dump: dict | None) -> tuple[list[dict], list[dict]]:
    """Step 3.1: one row per non-provider namespace, and a finding for each without a quota or limit range."""
    quotas = {(q.get("metadata") or {}).get("namespace") for q in _items(dump, KIND_RESOURCE_QUOTA)}
    limits = {(lr.get("metadata") or {}).get("namespace") for lr in _items(dump, KIND_LIMIT_RANGE)}
    rows, findings = [], []
    for ns_obj in _items(dump, KIND_NAMESPACE):
        ns = (ns_obj.get("metadata") or {}).get("name", "")
        if not ns or _provider_managed(ns):
            continue
        row = {"namespace": ns, "resource_quota": ns in quotas, "limit_range": ns in limits}
        rows.append(row)
        if not (row["resource_quota"] and row["limit_range"]):
            missing = [n for n, present in ((KIND_RESOURCE_QUOTA, row["resource_quota"]), (KIND_LIMIT_RANGE, row["limit_range"])) if not present]
            findings.append(_finding(
                CHECK_NO_RESOURCEQUOTA, SEVERITY_LOW, AREA_RELIABILITY, ns, "",
                f"namespace {ns} has no {' or '.join(missing)}",
                "Add a ResourceQuota and a LimitRange so one namespace cannot take the cluster's capacity",
            ))
    return rows, findings


def _observability(workloads: list[dict] | None) -> str | None:
    """Step 4.1's verdict from the workload dump, or None when the dump was not read."""
    if workloads is None:
        return None
    for w in workloads:
        meta = w.get("metadata") or {}
        if meta.get("namespace") == OTEL_MANAGED_NAMESPACE:
            return OBSERVABILITY_MANAGED
    for w in workloads:
        name = str((w.get("metadata") or {}).get("name", "")).lower()
        if any(word in name for word in OTEL_NAME_WORDS):
            return OBSERVABILITY_SELF_HOSTED
    return OBSERVABILITY_NONE


def _deployment_toolchain(namespaces: list[str] | None, workloads: list[dict] | None) -> str | None:
    """Step 3.3's toolchain column: a toolchain's namespace when the namespace dump
    was read and names one, else what the workloads say, else None when the
    workload dump was not read ("none observed" is a verdict only on a dump that was)."""
    for ns, toolchain in TOOLCHAIN_NAMESPACES:
        if ns in (namespaces or []):
            return toolchain
    if workloads is None:
        return None
    for w in workloads:
        meta = w.get("metadata") or {}
        managed_by = str((meta.get("labels") or {}).get(MANAGED_BY_LABEL, "")).lower()
        if managed_by == HELM_MANAGED_BY.lower() or HELM_RELEASE_ANNOTATION in (meta.get("annotations") or {}):
            return TOOLCHAIN_HELM
    return TOOLCHAIN_NONE


def _node_pools(describe: dict) -> list[dict]:
    pools = []
    for pool in describe.get("nodePools") or []:
        if not isinstance(pool, dict):
            continue
        scaling = pool.get("autoscaling") or {}
        pools.append({
            "name": pool.get("name", ""),
            "machine_type": (pool.get("config") or {}).get("machineType", ""),
            "nodes": pool.get("initialNodeCount") or 0,
            "autoscaling": (
                AUTOSCALING_FORMAT.format(min=scaling.get("minNodeCount") or 0, max=scaling.get("maxNodeCount") or 0)
                if scaling.get("enabled") else AUTOSCALING_OFF
            ),
        })
    return pools


def topology(describe: dict | None, namespaces: list[str] | None, workloads: list[dict] | None) -> dict:
    """Step 2 and the Step 3.3 toolchain column, from the cluster description and the dumps.

    A field whose read failed is None, which the report renders as n/a; a
    False here would state a setting as off that was never read.
    """
    if describe is None:
        version, pools, identity, dataplane = None, [], None, None
    else:
        version = describe.get("currentMasterVersion", "")
        pools = _node_pools(describe)
        identity = bool((describe.get("workloadIdentityConfig") or {}).get("workloadPool"))
        dataplane = (describe.get("networkConfig") or {}).get("datapathProvider") == DATAPATH_V2
    return {
        "k8s_version": version,
        "node_pools": pools,
        "workload_identity": identity,
        "dataplane_v2": dataplane,
        "observability": _observability(workloads),
        "deployment_toolchain": _deployment_toolchain(namespaces, workloads),
    }


def cluster_findings(describe: dict, topo: dict) -> list[dict]:
    """Step 4's cluster-level checks, with the SOP's slugs. Standard-only checks skip Autopilot."""
    out = []
    autopilot = bool((describe.get("autopilot") or {}).get("enabled"))
    if not autopilot and not (describe.get("shieldedNodes") or {}).get("enabled"):
        out.append(_finding(
            CHECK_SHIELDED_NODES, SEVERITY_MEDIUM, AREA_SECURITY, "", "",
            "Shielded GKE Nodes are not enabled", "Enable Shielded GKE Nodes on the cluster",
        ))
    if topo["dataplane_v2"] is False:
        out.append(_finding(
            CHECK_DATAPATH_PROVIDER, SEVERITY_LOW, AREA_SECURITY, "", "",
            "The cluster does not use Dataplane V2", "Migrate to Dataplane V2 for eBPF networking and NetworkPolicy logging",
        ))
    monitoring = describe.get("monitoringConfig") or {}
    if not (monitoring.get("managedPrometheusConfig") or {}).get("enabled"):
        out.append(_finding(
            CHECK_MANAGED_PROMETHEUS, SEVERITY_LOW, AREA_OBSERVABILITY, "", "",
            "Managed Service for Prometheus is not enabled", "Enable Managed Service for Prometheus on the cluster",
        ))
    if topo["observability"] == OBSERVABILITY_NONE:
        out.append(_finding(
            CHECK_NO_OTEL_COLLECTOR, SEVERITY_LOW, AREA_OBSERVABILITY, "", "",
            "No OpenTelemetry collector is deployed", "Enable GKE managed OTLP collection or deploy a collector",
        ))
    if not autopilot:
        for pool in describe.get("nodePools") or []:
            if isinstance(pool, dict) and not ((pool.get("management") or {}).get("autoUpgrade")):
                finding = _finding(
                    CHECK_NO_AUTOUPGRADE, SEVERITY_MEDIUM, AREA_SECURITY, "", "",
                    f"node pool {pool.get('name', '')} has node auto-upgrade off", "Enable auto-upgrade on the node pool",
                )
                # The pool is the finding's object: two pools are two findings.
                finding["node_pool"] = str(pool.get("name", ""))
                out.append(finding)
    return out


def build_metadata(
    project: str, location: str, cluster: str,
    describe: dict | None, workload_dump: dict | None, governance_dump: dict | None, gaps: list[str],
) -> dict:
    """The SOP's Step 5 object. ``None`` for a read that failed; its gap is already in ``gaps``."""
    # None for a dump that was not read: no workload, namespace or verdict is
    # derived from it, and the gap already in ``gaps`` says why.
    workloads = None if workload_dump is None else [w for kind in WORKLOAD_KINDS for w in _items(workload_dump, kind)]
    namespaces = (
        None if governance_dump is None
        else [(n.get("metadata") or {}).get("name", "") for n in _items(governance_dump, KIND_NAMESPACE)]
    )
    entries = [workload_entry(w) for w in workloads or []]
    governance, governance_findings = namespace_governance(governance_dump)
    topo = topology(describe, namespaces, workloads)
    findings: list[dict] = []
    if describe is not None:
        findings += cluster_findings(describe, topo)
    for entry in entries:
        findings += workload_findings(entry)
    findings += static_key_findings(workloads or [])
    findings += governance_findings
    return {
        "cluster": cluster,
        "location": location,
        "project": project,
        "topology": topo,
        "workloads": entries,
        "namespace_governance": governance,
        "findings": findings,
        "gaps": list(gaps),
    }


class _Budget:
    """The seconds left for the next read under READ_BUDGET_SECONDS; 0 means none."""

    def __init__(self, seconds: int = READ_BUDGET_SECONDS, clock=time.monotonic) -> None:
        self._deadline = clock() + seconds
        self._clock = clock
        self.seconds = seconds

    def left(self) -> int:
        return max(0, int(min(collect.DEFAULT_TIMEOUT_S, self._deadline - self._clock())))


def _run_within(budget: "_Budget", run: RunFn) -> RunFn:
    """``run`` with each call's timeout cut to what the budget has left."""

    def within(argv: list[str], **kwargs) -> Run:
        left = budget.left()
        if left <= 0:
            # A page asked for after the budget is spent is the budget's gap,
            # not a one-second timeout the reader would retry.
            return Run(argv, TIMEOUT_RC, "", BUDGET_EXHAUSTED.format(budget=budget.seconds), 0.0)
        return run(argv, **{**kwargs, "timeout": left})

    return within


def collect_cluster_inventory(
    project: str, location: str, cluster: str, *, run: RunFn = default_run, budget: "_Budget | None" = None,
    reads: dict | None = None,
) -> dict:
    """The Step 5 object. ``reads``, when given, gets each read that ran: its
    command line, its exit code and whether its output passed the gate, by
    READ_TOPOLOGY, READ_WORKLOADS and READ_GOVERNANCE; a read that never ran
    is not in it. Plus ``autopilot``, when the description says."""
    reads = {} if reads is None else reads
    budget = budget or _Budget()
    paced = _run_within(budget, run)
    gaps: list[str] = []
    describe_argv = _describe_argv(project, location, cluster)
    kubeconfig, cred = collect.fetch_credentials(project, cluster, location, run=paced)
    describe, result = collect.run_and_gate(describe_argv, kubeconfig, run=paced)
    reads[READ_TOPOLOGY] = {"command": shlex.join(describe_argv), "rc": result.rc, "ok": isinstance(describe, dict)}
    if isinstance(describe, dict):
        reads["autopilot"] = bool((describe.get("autopilot") or {}).get("enabled"))
    if describe is None:
        gaps.append(_gap(STEP_TOPOLOGY, describe_argv, result))
    elif not isinstance(describe, dict):
        gaps.append(f"{STEP_TOPOLOGY}: `{shlex.join(describe_argv)}`: {DESCRIBE_NOT_AN_OBJECT}")
        describe = None
    if cred.rc != 0:
        gaps.append(_gap(STEP_WORKLOADS, cred.argv, cred))
        return build_metadata(project, location, cluster, describe, None, None, gaps)
    dumps: dict[str, dict | None] = {}
    for resources in (WORKLOAD_RESOURCES, GOVERNANCE_RESOURCES):
        if budget.left() <= 0:
            dumps[resources] = None
            gaps.append(f"{STEP_WORKLOADS}: `kubectl get {resources}`: " + BUDGET_EXHAUSTED.format(budget=budget.seconds))
            continue
        dump, result = collect.paged_and_gate(resources, kubeconfig, run=paced, timeout=max(1, budget.left()))
        reads[READ_WORKLOADS if resources == WORKLOAD_RESOURCES else READ_GOVERNANCE] = {
            "command": collect.paged_command_text(resources.split(","), kubeconfig=kubeconfig),
            "rc": result.rc,
            "ok": dump is not None,
        }
        dumps[resources] = dump
        if dump is None:
            gaps.append(_gap(STEP_WORKLOADS, result.argv, result))
    return build_metadata(
        project, location, cluster, describe, dumps[WORKLOAD_RESOURCES], dumps[GOVERNANCE_RESOURCES], gaps
    )


def sweep_file_path(project: str, location: str, cluster: str, sweep_dir: str = SWEEP_DIR) -> Path:
    """The hand-off's file for this cluster (bootstrap_handoff.sweep_file_path)."""
    return Path(sweep_dir) / SWEEP_FILE_FORMAT.format(project=project, location=location, cluster=cluster)


def serialise(metadata: dict) -> str:
    """The object as the file and the printed copy carry it: compact JSON, one line."""
    return json.dumps(metadata, separators=(",", ":"), ensure_ascii=True) + "\n"


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def fit_to_cap(
    metadata: dict, cap: int = SWEEP_FILE_MAX_BYTES, fits: tuple[str, str] = CUT_TO_FIT_FILE,
    lists: tuple[str, ...] = CUT_TO_FIT_LISTS,
) -> str:
    """``metadata`` serialised under ``cap`` bytes, cut in place when it must be.

    The workload list goes first, then the findings, each from the end, by the
    count the overrun divides into at the list's own bytes per entry; a gap names
    each cut. A whole audit the reader refuses is worth less than a trimmed one.
    """
    text = serialise(metadata)
    for key in lists:
        entries = metadata.get(key)
        if _size(text) <= cap or not isinstance(entries, list) or not entries:
            continue
        total = len(entries)
        without = _size(serialise({**metadata, key: []}))
        kept = total
        while kept > 0 and _size(text) > cap:
            per_entry = max(1, (_size(text) - without) // kept)
            kept = max(0, kept - ((_size(text) - cap) // per_entry + 1))
            metadata[key] = entries[:kept]
            gaps = [g for g in metadata.get("gaps") or [] if not g.startswith(f"{key}: ")]
            metadata["gaps"] = gaps + [CUT_TO_FIT.format(key=key, cut=total - kept, total=total, what=fits[0], whose=fits[1], cap=cap)]
            text = serialise(metadata)
    return text


def write_sweep_file(text: str, path: Path) -> str | None:
    """Write the serialised object atomically for the hand-off; the reason when it could not be."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, tmp = tempfile.mkstemp(prefix=path.name, suffix=TMP_SUFFIX, dir=path.parent)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError as exc:
        return f"could not write {path}: {exc}"
    return None


# ---------------------------------------------------------------------------
# Profile records (#5623). On the fleet-audit profile the onboarding parent
# reaches no cluster: it delegates one `cluster` child per cluster, and each
# child runs `--record`, which reads its one cluster and prints one line, the
# Step 5 object wrapped in a record with a digest of itself, and writes no
# sweep file. The worker returns that line verbatim (verbatim-results.json,
# a2a/worker-adapter/verbatimresult.go), and the parent reads its children's
# saved results with `--merge-records`, which reads no cluster. A record a
# relay changed or cut fails its digest, and its cluster is a coverage gap,
# never an inventory. The digest catches an accident on the way; it is not a
# signature.

RECORD_KIND = "cluster-inventory-record"
# Version 2 carries only what the merge reads, and names each finding's
# workload kind and node pool; the parent refuses a version-1 record.
RECORD_VERSION = 2
# verbatim-results.json names this prefix for `--record`, and
# test_worker_fleet_audit_scripts.py holds the two equal.
RECORD_PREFIX = "CLUSTER_INVENTORY_RECORD "
# A child's result is cut at 64 KiB (lib.ChildResultTextCap); the record stays
# under audit_report's RECORD_MAX_BYTES, with room for the worker's note and
# the model's reply after it.
RECORD_MAX_BYTES = 48 * 1024
# Room for the record's own keys around the inventory when it is cut to fit.
RECORD_WRAPPER_BYTES = 1024
RECORD_KEYS = frozenset({"kind", "version", "target", "inventory", "coverage"})
COVERAGE_KEYS = ("run", "not_applicable", "unevaluated")
# The Step 5 object's keys (build_metadata) that the merge reads
# (`manifest_entry`); a record's inventory holds no other. The workload and
# per-namespace governance rows stay out: no merge reads them, and on a cluster
# of many namespaces they would push the findings past the cap.
RECORD_INVENTORY_KEYS = frozenset({"cluster", "location", "project", "topology", "findings", "gaps"})
# A finding's text the merge does not read either: a recommendation is the
# parent's to write in `fill`.
RECORD_DROPPED_FINDING_KEYS = frozenset({"recommendation"})
# A record's findings go in by severity, so a cut takes the least severe
# first and the gap counts what was left off the bottom.
SEVERITY_ORDER = (SEVERITY_HIGH, SEVERITY_MEDIUM, SEVERITY_LOW)
RECORD_TOO_LONG = "the record is {size} bytes even with its lists cut, over the {cap}-byte cap a child's result carries; no record printed"
RECORD_TARGET_RE = re.compile(rf"{IDENTITY_COMPONENT_RE.pattern}/{IDENTITY_COMPONENT_RE.pattern}/{IDENTITY_COMPONENT_RE.pattern}")
# The merge's manifest: the onboarding stream's (audit_report.AUDITS), in the
# collectors' manifest vocabulary (audit_report's MANIFEST_OUTCOME_COLLECTED).
MANIFEST_AUDIT = "onboarding"
MANIFEST_COLLECTED = "collected"
MANIFEST_GATE_FAILED = "gate-failed"
# The findings document's severities (audit_report.SEVERITIES). A pod on a
# static Google Cloud key is the compliance audit's critical class (an
# exposed long-lived credential); the SOP's other high is major, the rest minor.
DOCUMENT_CRITICAL, DOCUMENT_MAJOR, DOCUMENT_MINOR = "critical", "major", "minor"
CRITICAL_CHECKS = (CHECK_STATIC_SA_KEY,)
# A candidate's object kinds (`candidate_object`). A workload finding carries
# its own kind; one from a record that names none is filed as a Workload.
OBJECT_KIND_NODE_POOL = "NodePool"
OBJECT_KIND_NAMESPACE = "Namespace"
OBJECT_KIND_CLUSTER = "Cluster"
OBJECT_KIND_WORKLOAD = "Workload"
# A candidate's impact by the finding's area; its excerpt is the finding's issue.
AREA_IMPACT = {
    AREA_SECURITY: "Widens what a compromised workload or node can reach.",
    AREA_RELIABILITY: "Makes an outage on this path likelier or longer.",
    AREA_OBSERVABILITY: "Leaves failures on this path harder to see.",
}


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def record_digest(body: dict) -> str:
    """sha256 of a record's canonical JSON, its digest left out."""
    return hashlib.sha256(_canonical({k: v for k, v in body.items() if k != "digest"}).encode()).hexdigest()


def _publishable(value: object) -> object:
    """``value`` with every string in it through `publishable_text`, the
    redaction and comment-opener escape every audit's published text passes.
    Keys are the collector's own and stay as they are."""
    if isinstance(value, str):
        return publishable_text(value)
    if isinstance(value, dict):
        return {k: _publishable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_publishable(v) for v in value]
    return value


def check_coverage(reads: dict) -> dict:
    """What each roster check came to on this cluster, from the reads that ran
    (`collect_cluster_inventory`'s ``reads``): ``run`` with the real command
    and exit code of the read that decided it, ``not_applicable`` with why, or
    ``unevaluated`` naming the read that did not answer. Every roster check is
    in exactly one."""
    run: list[dict] = []
    not_applicable: list[dict] = []
    unevaluated: list[dict] = []
    for check in ROSTER:
        if check in STANDARD_ONLY_CHECKS and reads.get("autopilot"):
            not_applicable.append({"check": check, "reason": AUTOPILOT_NOT_APPLICABLE})
            continue
        # The parent's rule (`_coverage_problem`): a check ran only on reads
        # that passed their gate and exited 0.
        missing = [
            name for name in CHECK_READS[check]
            if not ((reads.get(name) or {}).get("ok") and (reads.get(name) or {}).get("rc") == 0)
        ]
        if missing:
            unevaluated.append({"check": check, "reason": READ_DID_NOT_ANSWER.format(read=missing[0])})
            continue
        deciding = reads[CHECK_READS[check][-1]]
        run.append({"check": check, "command": deciding["command"], "rc": deciding["rc"]})
    return {"run": run, "not_applicable": not_applicable, "unevaluated": unevaluated}


def inventory_record(metadata: dict, coverage: dict | None = None) -> dict:
    """The record for one cluster's Step 5 object, redacted, then cut to fit,
    with what each roster check came to (`check_coverage`)."""
    project, location, cluster = metadata["project"], metadata["location"], metadata["cluster"]
    inventory = _publishable({k: v for k, v in metadata.items() if k in RECORD_INVENTORY_KEYS})
    inventory["findings"] = [
        {k: v for k, v in f.items() if k not in RECORD_DROPPED_FINDING_KEYS} if isinstance(f, dict) else f
        for f in inventory["findings"]
    ]
    # The identity is the delegated one, as the argument guard took it.
    inventory.update(project=project, location=location, cluster=cluster)
    # Cut least severe first on the findings document's scale (candidate_severity),
    # so a critical static-key finding outranks a major one the collector also
    # calls high; the collector's own severity breaks ties within a grade.
    document_rank = {severity: i for i, severity in enumerate((DOCUMENT_CRITICAL, DOCUMENT_MAJOR, DOCUMENT_MINOR))}
    rank = {severity: i for i, severity in enumerate(SEVERITY_ORDER)}
    inventory["findings"] = sorted(
        inventory["findings"],
        key=lambda f: (
            (document_rank[candidate_severity(f)], rank.get(f.get("severity"), len(rank)))
            if isinstance(f, dict) else (len(document_rank), len(rank))
        ),
    )
    coverage = _publishable(coverage if coverage is not None else check_coverage({}))
    # The coverage repeats a read's command line per check it decided, so it
    # is counted in the inventory's budget rather than assumed into the wrapper's.
    inventory = json.loads(fit_to_cap(
        inventory, cap=RECORD_MAX_BYTES - RECORD_WRAPPER_BYTES - _size(_canonical(coverage)),
        fits=CUT_TO_FIT_RECORD, lists=CUT_TO_FIT_RECORD_LISTS,
    ))
    return {
        "kind": RECORD_KIND,
        "version": RECORD_VERSION,
        "target": f"{project}/{location}/{cluster}",
        "inventory": inventory,
        "coverage": coverage,
    }


def seal_record(body: dict) -> str:
    """The record's line: the prefix, then its canonical JSON with its digest."""
    return RECORD_PREFIX + _canonical({**body, "digest": record_digest(body)})


def record_lines(text: str) -> list[str]:
    """Each record in ``text``, its prefix taken off."""
    return [line.strip()[len(RECORD_PREFIX):] for line in text.splitlines() if line.strip().startswith(RECORD_PREFIX)]


def parse_record(text: str, target: str) -> tuple[dict | None, str]:
    """The inventory in one record line for ``target``, or why it is refused.
    Nothing a line carries raises out of here."""
    try:
        return _parse_record(text, target)
    except Exception as exc:  # noqa: BLE001 - any shape refuses its own record
        return None, f"the record could not be read ({type(exc).__name__})"


def _parse_record(text: str, target: str) -> tuple[dict | None, str]:
    if _size(text) > RECORD_MAX_BYTES:
        return None, "the record is longer than a child's record may be"
    try:
        body = json.loads(text)
    except (ValueError, RecursionError):
        return None, "the record is not JSON (cut short on the way?)"
    if not isinstance(body, dict) or set(body) != RECORD_KEYS | {"digest"}:
        return None, "the record's keys are not an inventory record's"
    if body["kind"] != RECORD_KIND or body["version"] != RECORD_VERSION:
        return None, f"the record is not a version-{RECORD_VERSION} {RECORD_KIND}"
    if body["digest"] != record_digest(body):
        return None, "the record failed its digest check (changed or cut short on the way)"
    if body["target"] != target:
        return None, "the record names another cluster than the one its child was delegated"
    inventory = body["inventory"]
    if not isinstance(inventory, dict) or set(inventory) != RECORD_INVENTORY_KEYS:
        return None, "the record's inventory does not hold exactly a record's keys"
    if "/".join(str(inventory[k]) for k in ("project", "location", "cluster")) != target:
        return None, "the record's inventory names another cluster than its target"
    if not isinstance(inventory["findings"], list) or not all(isinstance(e, dict) for e in inventory["findings"]):
        return None, "the record's findings is not a list of objects"
    if not isinstance(inventory["topology"], dict):
        return None, "the record's topology is not an object"
    if not isinstance(inventory["gaps"], list) or not all(isinstance(g, str) for g in inventory["gaps"]):
        return None, "the record's gaps are not text"
    problem = _coverage_problem(body["coverage"])
    if problem:
        return None, problem
    return {**inventory, "coverage": body["coverage"]}, ""


def _coverage_problem(coverage: object) -> str:
    if not isinstance(coverage, dict) or set(coverage) != set(COVERAGE_KEYS):
        return "the record's coverage is not run, not_applicable and unevaluated"
    seen: list[str] = []
    for part in COVERAGE_KEYS:
        entries = coverage[part]
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            return f"the record's coverage {part} is not a list of objects"
        for entry in entries:
            want = {"check", "command", "rc"} if part == "run" else {"check", "reason"}
            if set(entry) != want or not all(isinstance(entry[k], str) for k in want - {"rc"}):
                return f"the record's coverage {part} holds an entry of the wrong shape"
            if part == "run" and (type(entry["rc"]) is not int or entry["rc"] != 0):
                return "the record's coverage counts a check as run on a read that failed"
            seen.append(entry["check"])
    if sorted(seen) != sorted(ROSTER):
        return "the record's coverage does not account for each check once"
    return ""


def merge_records(results: list[tuple[str, str]]) -> dict:
    """The onboarding stream's collector manifest, from the parent's children's
    results: `audit_report.py assemble --manifest-file` drafts the findings
    document from it, and `finish --manifest-file` checks the document against
    it, as for any collector's.

    ``results`` pairs each cluster the parent delegated with that child's
    result text. A cluster is collected only when its child's result holds
    exactly one record, readable and naming that cluster; anything else is
    that cluster's gate-failed entry, with why, and touches no other, so one
    child can't speak for, or knock out, a peer. A collected entry's
    ``commands`` are the reads that decided each check that ran, with their
    real exit codes, never one made up per check. ``started_at`` and
    ``finished_at`` are the merge's own times, not when the children read."""
    started = time.strftime(collect.TIMESTAMP_FORMAT, time.gmtime())
    inventories: dict[str, dict] = {}
    gaps: dict[str, str] = {}
    for target, text in results:
        if target in inventories or target in gaps:
            inventories.pop(target, None)
            gaps[target] = "the parent holds two results for this cluster"
            continue
        lines = record_lines(text)
        if len(lines) != 1:
            gaps[target] = "the child's result carried no record" if not lines else f"the child's result carried {len(lines)} records, not one"
            continue
        inventory, reason = parse_record(lines[0], target)
        if inventory is not None:
            reason = _document_problem(target, inventory, started)
        if reason:
            gaps[target] = reason
        else:
            inventories[target] = inventory
    clusters = [manifest_entry(target, inventory) for target, inventory in inventories.items()]
    clusters += [{"name": target, "outcome": MANIFEST_GATE_FAILED, "error": reason} for target, reason in gaps.items()]
    return {
        "audit": MANIFEST_AUDIT,
        "collector": Path(__file__).name,
        "started_at": started,
        "finished_at": time.strftime(collect.TIMESTAMP_FORMAT, time.gmtime()),
        "clusters": sorted(clusters, key=lambda e: e["name"]),
    }


def _document_problem(target: str, inventory: dict, now: str) -> str:
    """Why one cluster's record would fail the findings document's own checks
    (`audit_report.py`'s draft and `validate_findings`), or "". The digest proves
    a record arrived as written, not that it is well formed, and `assemble`
    validates the whole document at once: so each record is drafted and checked
    on its own here, and one that fails is its cluster's gate-failed entry
    rather than the reason no cluster's document is written."""
    import audit_report  # noqa: PLC0415  # the merge's alone; the record route doesn't load it

    try:
        # The entry is built in here too: a finding of the wrong shape (a `check`
        # that isn't text) fails building it, and that is this record's fault alone.
        manifest = {
            "audit": MANIFEST_AUDIT, "collector": Path(__file__).name, "started_at": now, "finished_at": now,
            "clusters": [manifest_entry(target, inventory)],
        }
        document = audit_report.draft_findings(manifest, MANIFEST_AUDIT)
        audit_report.validate_findings(audit_report._with_pending_recommendations(document), MANIFEST_AUDIT)
    except (audit_report.ValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return f"the record's findings would not pass the findings document's checks: {exc}"
    return ""


def candidate_severity(finding: dict) -> str:
    """A finding's severity on the findings document's scale (SEVERITIES):
    the compliance audit's for the same class where it has one, so one
    problem isn't graded two ways."""
    if finding.get("check") in CRITICAL_CHECKS:
        return DOCUMENT_CRITICAL
    return DOCUMENT_MAJOR if finding.get("severity") == SEVERITY_HIGH else DOCUMENT_MINOR


def topology_note(topology: dict) -> str:
    """The cluster's topology in one line, for its scope entry's notes."""
    pools = topology.get("node_pools") or []
    parts = [
        f"GKE {topology.get('k8s_version') or 'version unread'}",
        f"{len(pools)} node pool(s)" if isinstance(pools, list) else "",
        f"observability: {topology.get('observability') or 'unread'}",
        f"deployment toolchain: {topology.get('deployment_toolchain') or 'unread'}",
    ]
    return "; ".join(p for p in parts if p)


def candidate_object(finding: dict, cluster: str) -> str:
    """The object a finding judged, as `Kind/name` (the form every audit's
    findings name objects in, and that the summary's phrases take the name
    from): the node pool, else the workload by its kind, else the namespace,
    else the cluster. The kind is part of it, so a Deployment and a Job of one
    name in one namespace are two findings, not one id derived twice."""
    if finding.get("node_pool"):
        return f"{OBJECT_KIND_NODE_POOL}/{finding['node_pool']}"
    if finding.get("workload"):
        return f"{finding.get('kind') or OBJECT_KIND_WORKLOAD}/{finding['workload']}"
    if finding.get("namespace"):
        return f"{OBJECT_KIND_NAMESPACE}/{finding['namespace']}"
    return f"{OBJECT_KIND_CLUSTER}/{cluster}"


def manifest_entry(target: str, inventory: dict) -> dict:
    """One collected cluster's manifest entry."""
    coverage = inventory["coverage"]
    commands = {e["check"]: e["command"] for e in coverage["run"]}
    _, _, cluster = target.split("/")
    entry: dict = {
        "name": target,
        "outcome": MANIFEST_COLLECTED,
        "commands": [{"check": e["check"], "command": e["command"], "rc": e["rc"]} for e in coverage["run"]],
        "checks_not_applicable": [dict(e) for e in coverage["not_applicable"]],
        "checks_unevaluated": [dict(e) for e in coverage["unevaluated"]],
        "notes": topology_note(inventory["topology"]),
        "candidates": [],
    }
    if inventory["gaps"]:
        entry["limitations"] = "; ".join(inventory["gaps"])
    for finding in inventory["findings"]:
        check = finding.get("check")
        if check not in commands:
            continue  # a check that did not run vouches for nothing
        issue = str(finding.get("issue") or "")
        entry["candidates"].append({
            "check": check,
            "cluster": target,
            "namespace": str(finding.get("namespace") or ""),
            "object": candidate_object(finding, cluster),
            "severity": candidate_severity(finding),
            "excerpt": issue,
            "impact": AREA_IMPACT.get(str(finding.get("area") or ""), issue),
            "command": commands[check],
        })
    return entry


def _bare_name(value: str) -> str:
    if not IDENTITY_COMPONENT_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a bare name (letters, digits, . _ : -)")
    return value


def _merge_pair(value: str) -> tuple[str, str]:
    target, sep, path = value.partition("=")
    if not sep or not path or not RECORD_TARGET_RE.fullmatch(target):
        raise argparse.ArgumentTypeError(f"expected PROJECT/LOCATION/CLUSTER=FILE, not {value!r}")
    return target, path


def _print_merge(pairs: list[tuple[str, str]], out: str | None = None) -> int:
    results = []
    for target, path in pairs:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            collect.log(f"WARNING: {path}: {exc}")
            text = ""
        results.append((target, text))
    merged = merge_records(results)
    text = json.dumps(merged, indent=2, sort_keys=True) + "\n"
    if out:
        # Through a temporary file, so a merge that fails leaves no empty or
        # partial manifest for `assemble` to read.
        problem = write_sweep_file(text, Path(out))
        if problem:
            collect.log(f"ERROR: {problem}")
            return EXIT_WRITE_FAILED
    else:
        sys.stdout.write(text)
    for entry in merged["clusters"]:
        if entry["outcome"] != MANIFEST_COLLECTED:
            collect.log(f"{entry['name']}: no inventory: {entry['error']}")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--record", action="store_true",
        help="profile work: read the one cluster named and print its sealed record for the parent; write no sweep file",
    )
    mode.add_argument(
        "--merge-records", nargs="+", type=_merge_pair, metavar="PROJECT/LOCATION/CLUSTER=FILE",
        help="profile work: read no cluster; read each delegated cluster's saved child result and print each inventory or its gap",
    )
    parser.add_argument("--project", type=_bare_name)
    parser.add_argument("--location", type=_bare_name, help="the cluster's region or zone")
    parser.add_argument("--cluster", type=_bare_name, help="the bare GKE cluster name")
    parser.add_argument("--out", help="write the printed copy of the object to this file instead of stdout")
    parser.add_argument("--sweep-dir", help=f"where the hand-off reads the object from (default {SWEEP_DIR})")
    card_from_env = os.environ.get(SWEEP_CARD_ENV, "")
    parser.add_argument(
        "--sweep-id", type=_bare_name,
        help=f"the sweep card this audit belongs to; defaults to ${SWEEP_CARD_ENV}, the card the dispatcher named",
    )
    args = parser.parse_args(argv)
    identity = (args.project, args.location, args.cluster)
    if args.merge_records:
        if any(identity) or args.sweep_dir or args.sweep_id:
            parser.error("--merge-records reads no cluster: it takes no flag but --out")
        return _print_merge(args.merge_records, args.out)
    if not all(identity):
        parser.error("--project, --location and --cluster are required")
    if args.record:
        # The record goes to stdout alone, where the worker takes it from.
        if args.out or args.sweep_dir or args.sweep_id:
            parser.error("--record prints its record and writes no file: --out, --sweep-dir and --sweep-id don't go with it")
        reads: dict = {}
        metadata = collect_cluster_inventory(args.project, args.location, args.cluster, run=default_run, reads=reads)
        record = inventory_record(metadata, check_coverage(reads))
        # The record's gaps, which went through the redaction: a failed read's
        # stderr is in them, and stderr reaches the worker's log.
        for gap in record["inventory"]["gaps"]:
            collect.log(f"{args.project}/{args.location}/{args.cluster}: {gap}")
        line = seal_record(record)
        size = _size(line[len(RECORD_PREFIX):])
        if size > RECORD_MAX_BYTES:
            # Only the topology is left uncut, and the parent would refuse the
            # line; say why here instead, and the cluster is the parent's gap.
            collect.log(f"{args.project}/{args.location}/{args.cluster}: " + RECORD_TOO_LONG.format(size=size, cap=RECORD_MAX_BYTES))
            return EXIT_RECORD_TOO_LONG
        sys.stdout.write(line + "\n")
        return EXIT_OK
    sweep_id = args.sweep_id
    if not sweep_id and card_from_env:
        # The dispatcher's card is held to the flag's own guard.
        try:
            sweep_id = _bare_name(card_from_env)
        except argparse.ArgumentTypeError as exc:
            parser.error(f"${SWEEP_CARD_ENV}: {exc}")
    if not sweep_id:
        parser.error(f"--sweep-id is required unless ${SWEEP_CARD_ENV} names the card")
    metadata = collect_cluster_inventory(args.project, args.location, args.cluster, run=default_run)
    metadata[SWEEP_FILE_STAMP_AT] = int(time.time())
    metadata[SWEEP_FILE_STAMP_SWEEP] = sweep_id
    text = fit_to_cap(metadata)
    problem = write_sweep_file(text, sweep_file_path(args.project, args.location, args.cluster, args.sweep_dir or SWEEP_DIR))
    if problem:
        metadata["gaps"].append(problem)
        text = serialise(metadata)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    for gap in metadata["gaps"]:
        collect.log(f"{args.project}/{args.location}/{args.cluster}: {gap}")
    collect.log(
        f"{args.project}/{args.location}/{args.cluster}: {len(metadata['workloads'])} workload(s), "
        f"{len(metadata['findings'])} finding(s), {len(metadata['gaps'])} gap(s)"
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
