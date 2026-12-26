#!/usr/bin/env python3
"""Before a nightly records into the replay cache: is the answer path as main declared it?

Run by hack/ci-env.sh (start_replay_shadow_collector) on a trusted nightly or
re-record whose proxy records, after the deploy and before any case, and on a
re-record also by hack/ci-replay-preclaim-check.sh, before its deploy. A presubmit leased into
the same pool project earlier holds cluster admin there, and anything it left
behind that the chart doesn't own survives the next lease's teardown
(hack/ci-teardown.sh sweeps by the chart's labels). The replay key covers every
tool result, so leftovers that only change what the agent sees produce answers
no clean run will hit; what can poison a replayed answer is what sits on the
answer path itself (gke-labs/kube-agents#9151). This reads that path, read-only,
and exits 1 when anything on it isn't what main declared or what GKE manages:

- every mutating and validating webhook is the chart's (a Helm release this
  install owns) or GKE's (its endpoint on the control plane's localhost, or the
  GKE add-on manager's label with its Service in a GKE namespace);
- kube-dns carries no stubDomains or upstreamNameservers;
- the agent namespace holds no Service, EndpointSlice, NetworkPolicy, workload
  or bare Pod the chart doesn't label or that no owner vouches for. An owner
  vouches only when it exists, is of a kind this check knows (OWNER_RESOURCES),
  has the uid the reference names, and itself passes: the chart labels it, or
  an owner of its own vouches for it, within MAX_OWNER_HOPS (#10391);
- every DaemonSet outside it is GKE's, the chart's, or vouched for the same way;
- no controller outside it (Deployment, ReplicaSet, StatefulSet, DaemonSet, Job
  or CronJob) has a pod template that reaches the host, by the rule for pods
  below, unless the chart labels it or, in GKE's namespaces, GKE manages it: it
  carries the add-on manager's label in Reconcile mode (the add-on manager puts
  a changed template back), or it runs only GKE's images and its owner chain
  reaches a controller with GKE's label. A controller with no pod yet (scaled to
  zero, a CronJob that hasn't fired, a DaemonSet that matches no node) can start
  one during the run (#10392). Every controller's own template is read. A
  ReplicaSet or Job whose every owner is its Deployment or CronJob (matched by
  name and uid) and exempt itself, chart-labelled or a Reconcile-mode add-on in
  GKE's namespaces, takes that exemption; one whose parent is reported is left
  to it, so one leftover is one finding;
- no pod outside it, whatever controls it, runs with the host's network, PID
  or IPC namespace, a hostPath volume, privileged, or with a capability that
  reaches other pods' traffic (ephemeral containers included), unless the
  chart labels it or, in GKE's namespaces (kube-system, gmp-system, and any
  gke-* namespace carrying GKE's add-on label), GKE manages it: no ephemeral
  container, and either its owner chain reaches a controller with GKE's add-on
  label and it runs only GKE's images (gke.gcr.io or a regional gke-release
  mirror), or it has the balloon pod's whole shape (balloon_shaped: kube-system,
  host network only, no volumes or init containers, gke.gcr.io/pause running
  /pause unprivileged), or it is a mirrored static pod running only GKE's images;
- the project's Cloud DNS zones are the expected ones plus GKE's per-cluster zones;
- the project's IAM grants nothing beyond what scripts/verify_ci_pool_project.py's
  IAM check allows: an extra, public or widened grant is a mismatch, read by its
  finding id from the check's --report. A missing grant or a missing account, and
  any finding the verifier calls lease-silent (LEASE_SILENT_FINDINGS), take
  nothing from what a presubmit could reach and change no recorded answer, so
  they are noted and written to the report under "ignored_iam", not counted. A
  read the verifier reports as failed is a mismatch whatever sits beside it: a
  policy it failed to read or parse ("Failed reading/parsing ..."), or a bound
  calendar-mode role it could not read for any reason but NOT_FOUND. A failed
  read of a service account's own policy, which checks only bindings this
  ignores (its Workload Identity or token-creator ones), is filed under the
  account's absent finding and ignored with it. A refused
  or transient read is a note, as the verifier's exit 2 is. A report this
  cannot read is a mismatch;
- LiteLLM, the replay proxy, their ConfigMap and the two inference Services
  match the release's own manifest; each running pod of those Deployments runs
  the template's containers, and its image digest is the one pinned (LiteLLM)
  or the one the registry holds for the tag (the proxy); the Services'
  EndpointSlices point only at those pods.

It bounds itself (--deadline-seconds) and, when the budget runs out or the
caller's `timeout` sends SIGTERM (the first one; any later one is ignored),
still prints and writes what it found and names the checks it did not run, or
says it stopped between two checks.

`--checks` runs a subset of the checks, by name (CHECK_NAMES), and `--enforce`
names the ones whose findings and failed reads count; the others' are written
under "advisory" and printed as ADVISORY, and do not change the exit code. A
timeout, inside a check or between two, counts as unread whatever `--enforce`
says: a check that could not run is not a pass. With
neither, every check runs and counts, as on the nightly. The re-record
enforces eight after its deploy and runs check_iam, report-only, before it
claims: a grant is reach during the run, the live tampering this never
defended against, not state on the answer path. The nightly still counts the
IAM check, as before: the split changed only the re-record, so that a reach
finding does not cost it a claim. REPLAY_PRECLAIM_CHECKS in
hack/ci-env.sh says why for each
(hack/replay-proxy/README.md, "Re-recording after main's prompts move").

Exit 0 when every enforced check passes, 1 when any finds a mismatch, 2 when something
could not be read (the caller treats it as 1: an answer path it can't vouch for
is not recorded). Prints one line per finding and writes them to --report.
Insurance against leftovers, not a defence against a presubmit tampering live
while the night runs, nor against a cluster admin faking GKE's labels.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

EXIT_CLEAN = 0
EXIT_MISMATCH = 1
EXIT_UNREAD = 2

# The checks by name, in the order they run: the names `--checks` and `--enforce` take.
CHECK_NAMES = (
    "check_webhooks", "check_kube_dns", "check_namespace", "check_daemonsets",
    "check_host_pods", "check_controller_templates", "check_dns_zones", "check_iam", "check_answer_path",
)
CHECK_ALL = "all"
CHECK_NONE = "none"

CHART_PART_OF = "app.kubernetes.io/part-of"
CHART_PART_OF_VALUE = "kube-agents"
HELM_MANAGED_BY = ("app.kubernetes.io/managed-by", "Helm")
HELM_RELEASE_ANNOTATION = "meta.helm.sh/release-name"
GKE_ADDON_LABEL = "addonmanager.kubernetes.io/mode"
# Namespaces GKE runs its own add-ons in; a webhook carrying the add-on
# manager's label must have its Service in one of these.
GKE_BASE_NAMESPACES = frozenset({"kube-system", "gmp-system"})
GKE_NAMESPACE_RE = re.compile(r"^(" + "|".join(sorted(GKE_BASE_NAMESPACES)) + r"|gke-[a-z0-9-]+)$")
# A webhook served by the control plane itself, as GKE's common webhooks are.
LOCALHOST_URL_RE = re.compile(r"^https://localhost(:\d+)?(/|$)")
# GKE's private zone for a cluster's Cloud DNS: gke-<cluster>-<8 hex>-dns.
GKE_DNS_ZONE_RE = re.compile(r"^gke-[a-z0-9-]+-[0-9a-f]{8}-dns$")
KUBE_DNS_FORBIDDEN_KEYS = ("stubDomains", "upstreamNameservers")
NAMESPACED_KINDS = ("services", "endpointslices", "networkpolicies", "deployments", "daemonsets",
                    "statefulsets", "replicasets", "jobs", "cronjobs", "pods")
# The answer path in the chart (charts/kube-agents/templates/litellm.yaml).
ANSWER_DEPLOYMENTS = ("litellm", "inference-replay-shadow")
ANSWER_CONFIGMAPS = ("litellm-config",)
ANSWER_SERVICES = ("inference-gateway", "inference-gateway-upstream")
DIGEST_RE = re.compile(r"@(sha256:[0-9a-f]{64})$")
# What the kubelet stamps on the API copy of a static pod it runs.
MIRROR_POD_ANNOTATION = "kubernetes.io/config.mirror"
# Where GKE's add-on images come from: gke.gcr.io, or a regional mirror of
# gke-release (us-central1-artifactregistry.gcr.io/gke-release/...).
GKE_IMAGE_RE = re.compile(r"^(gke\.gcr\.io/|[a-z0-9-]+-artifactregistry\.gcr\.io/gke-release/)")
# The one bare pod GKE runs on the pool's host clusters: the balloon pod, only
# gke.gcr.io/pause running /pause. Pause has no shell, so on the host's network
# it can do nothing; any other image or command in a bare pod is not GKE's.
GKE_PAUSE_IMAGE = "gke.gcr.io/pause:"
GKE_PAUSE_COMMANDS = ((), ("/pause",))
BALLOON_NAMESPACE = "kube-system"
# (GKE_BASE_NAMESPACES, above: the namespaces GKE always has. A gke-* namespace
# counts as GKE's only when it carries GKE's add-on label: gke_namespace.)
# How far up a pod's owner chain is followed (Pod -> ReplicaSet -> Deployment
# is two hops; a chain longer than this, or one that loops, is not GKE's).
MAX_OWNER_HOPS = 8
# The controllers a pod's owner chain is followed through, by kind.
OWNER_KINDS = {"ReplicaSet": "replicasets", "Deployment": "deployments", "DaemonSet": "daemonsets",
               "StatefulSet": "statefulsets", "Job": "jobs", "CronJob": "cronjobs"}
# Every owner kind an ownerReference may name and still vouch for an object
# (#10391), by kind: the resource kubectl lists it as. All are namespaced, so an
# owner is looked up in the object's own namespace. The operator stamps its
# objects with the PlatformAgent as owner (and the litellm Deployment for its
# NetworkPolicy); its other custom resources are listed in case it starts owning
# objects through them. A kind not here, a cluster scoped one such as a
# Namespace or a Node included, vouches for nothing.
CR_GROUP = "kubeagents.x-k8s.io"
OWNER_RESOURCES = {
    **OWNER_KINDS, "Service": "services", "Pod": "pods",
    **{k: f"{r}.{CR_GROUP}" for k, r in (
        ("PlatformAgent", "platformagents"), ("AgentProfile", "agentprofiles"),
        ("AgentSchedule", "agentschedules"), ("AgentPlugin", "agentplugins"),
        ("DispatchJobTemplate", "dispatchjobtemplates"), ("ScheduleRunners", "schedulerunners"),
        ("TeamBinding", "teambindings"), ("Tier", "tiers"))},
}
# The controllers whose pod templates check_controller_templates reads, and
# where each keeps its template.
TEMPLATE_CONTROLLERS = ("deployments", "replicasets", "statefulsets", "daemonsets", "jobs", "cronjobs")
# The owner whose template a controller's comes from, by resource: the owner
# whose exemption it inherits, and when both are reported the owned one is left
# out (check_controller_templates).
TEMPLATE_PARENT = {"replicasets": "Deployment", "jobs": "CronJob"}
# The add-on manager's mode in which it reconciles the object back to GKE's
# manifest, template included; EnsureExists only creates it.
GKE_ADDON_RECONCILE = "Reconcile"
# How much of a name from an ownerReference a finding quotes. The API server
# checks only that the field is set, so a name can be long or hold a newline.
OWNER_NAME_CHARS = 80
# Capabilities that let a pod reach other pods' traffic or processes.
HOST_REACHING_CAPABILITIES = frozenset({"NET_ADMIN", "NET_RAW", "SYS_ADMIN", "SYS_PTRACE", "ALL"})

Runner = Callable[[Sequence[str], Optional[str]], Tuple[int, str, str]]

# The verifier's --report (docs/ci-health.md, "The pool-state scan"): its IAM
# check's record and the fields of each finding.
IAM_CHECK_ID = "iam"
IAM_REPORT_STATUS_FAIL = "fail"
# IAM findings that only say a grant or an account is missing: they narrow what
# a lease can reach, so they cannot be what a presubmit left behind to change an
# answer. Everything else (extra, public, a custom role's permissions, a failed
# check with no finding, an id this does not know) counts.
# A read or parse the IAM check could not finish: the verifier writes it as a
# detail and names no finding for it (verify_ci_pool_project.py's IAM check,
# "Failed reading ..." / "Failed parsing ..."), and what it could not read --
# the project policy, a service account's policy (a failed parse; a failed
# read files under its absent finding), the calendar-mode role (a failed parse;
# a failed read is IAM_UNREADABLE_ROLE_DETAIL's) -- is where an extra or
# widened grant would show. Any such detail fails closed, whatever
# the findings beside it are.
IAM_UNFINISHED_DETAIL = re.compile(r"^Failed (?:reading|parsing)\b")
# The calendar-mode role the GSA is bound to, read back with an error that is
# neither a refusal nor transient: the verifier files it under the role's
# missing finding (ignorable here) and quotes the error in this detail. Only a
# NOT_FOUND is the role absent, a binding that grants nothing; any other error
# left the role's permissions unread, so it fails closed like the others.
IAM_UNREADABLE_ROLE_DETAIL = re.compile(r"^The platform agent GSA is bound to \S+ on \S+, but the role could not be read \(")
# Searched only in the quoted error's first ERROR: line (its first line when
# none starts so), after the prefix: the prefix carries the project id, which
# can itself hold a word like 404; gcloud may write WARNING: lines first, and
# puts the status on its ERROR: line, so a NOT_FOUND: on a later line (a cause
# it quotes) is not the role's.
IAM_ROLE_NOT_FOUND = re.compile(r"\bNOT_FOUND:")
# How much of a verifier detail or unread entry a finding or note quotes:
# enough for the calendar role's detail, whose prefix alone runs to about 150
# characters, to keep the status of the error it quotes.
IAM_QUOTE_CHARS = 600
# The who-segment is an account's slug: never `public` (an allUsers or
# allAuthenticatedUsers grant), whatever follows it.
IAM_IGNORED_FINDING = re.compile(
    r"^iam/(?!public/)[a-z0-9-]+/(?:missing(?:/.*)?|absent|workload-identity)$|^iam/fleet-reader/token-creator/[^/]+$"
)


def lease_silent_findings(verifier: str) -> frozenset:
    """The verifier's LEASE_SILENT_FINDINGS, read from the module itself; empty when it cannot be loaded, which
    only means fewer findings are ignored."""
    try:
        spec = importlib.util.spec_from_file_location("_prerecord_verifier", verifier)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return frozenset(getattr(module, "LEASE_SILENT_FINDINGS", frozenset()))
    except TimedOut:
        # The deadline or the caller's SIGTERM landed during the import: it must stop the run, not read as a
        # verifier this cannot load.
        raise
    except Exception:  # noqa: BLE001 -- a verifier this cannot import ignores nothing extra
        return frozenset()


def unreadable_role(detail: str) -> bool:
    """A bound calendar-mode role the verifier could not read, for any reason but the role being absent."""
    m = IAM_UNREADABLE_ROLE_DETAIL.match(detail)
    if not m:
        return False
    lines = detail[m.end():].split("\n")
    status = next((line for line in lines if line.lstrip().startswith("ERROR:")), lines[0])
    return not IAM_ROLE_NOT_FOUND.search(status)


def iam_report_findings(
    report_text: Optional[str], lease_silent: frozenset
) -> Optional[Tuple[List[str], List[str], List[str], List[str]]]:
    """(The IAM findings that count, the ones ignored, the details of reads the check could not finish, its unread
    entries) from the verifier's --report, or None when the report is missing, malformed, or has no failing IAM
    record with findings."""
    try:
        doc = json.loads(report_text or "")
        record = doc["checks"][IAM_CHECK_ID]
        if record["status"] != IAM_REPORT_STATUS_FAIL:
            return None
        ids = [f["id"] for f in record["findings"]]
        details = [str(d) for d in record.get("details") or []]
        unread = [str(u) for u in record.get("unread") or []]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if not ids or not all(isinstance(i, str) for i in ids):
        return None
    ignored = [i for i in ids if IAM_IGNORED_FINDING.match(i) or i in lease_silent]
    unfinished = [d for d in details if IAM_UNFINISHED_DETAIL.match(d) or unreadable_role(d)]
    return [i for i in ids if i not in ignored], ignored, unfinished, unread


# The longest any one read may take, and the script's own budget unless
# --deadline-seconds says otherwise: it bounds itself, so a host without
# `timeout` still has a bound, and it stops in time to write its report.
CALL_TIMEOUT_SECONDS = 120
DEFAULT_DEADLINE_SECONDS = 170


class TimedOut(Exception):
    """The budget ran out, or the caller's `timeout` sent SIGTERM."""


_DEADLINE = [float("inf")]


def printable(value: Any) -> str:
    """A name from an object, safe for a one-line finding: control characters
    become "?", and it is cut at OWNER_NAME_CHARS."""
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return text if len(text) <= OWNER_NAME_CHARS else text[:OWNER_NAME_CHARS] + "..."


def run(cmd: Sequence[str], stdin: Optional[str] = None) -> Tuple[int, str, str]:
    left = _DEADLINE[0] - time.monotonic()
    if left <= 0:
        raise TimedOut("the budget ran out")
    try:
        done = subprocess.run(list(cmd), input=stdin, capture_output=True, text=True,
                              timeout=min(CALL_TIMEOUT_SECONDS, left))
    except subprocess.TimeoutExpired as exc:
        if _DEADLINE[0] - time.monotonic() <= 0:
            raise TimedOut("the budget ran out") from exc
        return 127, "", str(exc)
    except OSError as exc:
        return 127, "", str(exc)
    return done.returncode, done.stdout, done.stderr


def json_documents(text: str) -> List[Dict[str, Any]]:
    """Every JSON value in text: kubectl create -o json prints one per object, back to back."""
    decoder, out, i = json.JSONDecoder(), [], 0
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return out
        obj, i = decoder.raw_decode(text, i)
        out.append(obj)


def manifest_documents(manifest: str) -> List[str]:
    """The YAML documents of a rendered manifest, split on its `---` lines."""
    docs: List[List[str]] = [[]]
    for line in manifest.splitlines():
        if line.rstrip() == "---":
            docs.append([])
        else:
            docs[-1].append(line)
    return ["\n".join(d) for d in docs if any(x.strip() for x in d)]


def manifest_key(doc: str) -> Tuple[str, str]:
    """(kind, metadata.name) of one rendered manifest document, read line by line.

    A line scan, not a regex over the document: a nested repeat across lines
    backtracks badly on long runs of blank lines.
    """
    kind = name = ""
    in_metadata = False
    for line in doc.splitlines():
        if line.startswith("kind:") and not kind:
            kind = line[len("kind:"):].strip()
        elif line.rstrip() == "metadata:":
            in_metadata = True
        elif in_metadata and line and not line[0].isspace() and not line.startswith("#"):
            in_metadata = False  # the next top-level key: metadata is over
        elif in_metadata and line.startswith("  name:") and not name:
            name = line[len("  name:"):].strip().strip("\"'")
    return kind, name


class Unread(Exception):
    """A read the check needs failed."""


class Check:
    def __init__(self, args: argparse.Namespace, runner: Runner = run):
        self.args = args
        self.runner = runner
        self.findings: List[str] = []
        self.unread: List[str] = []
        self.notes: List[str] = []
        self.ignored_iam: List[str] = []
        self.advisory: List[str] = []
        self._labelled_namespaces: Optional[set] = None
        # (resource, namespace) -> the items there, read once each (owner lookups).
        self._listed: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}

    # --- reads -------------------------------------------------------------
    def kubectl_raw(self, *argv: str, namespace: Optional[str] = None, stdin: Optional[str] = None) -> str:
        cmd = [self.args.kubectl, "--request-timeout=30s"]
        if self.args.context:
            cmd += ["--context", self.args.context]
        if namespace:
            cmd += ["-n", namespace]
        code, out, err = self.runner(cmd + list(argv) + ["-o", "json"], stdin)
        if code != 0:
            raise Unread(f"kubectl {' '.join(argv)}: {err.strip()[:200]}")
        return out

    def kubectl(self, *argv: str, namespace: Optional[str] = None, stdin: Optional[str] = None) -> Dict[str, Any]:
        return json.loads(self.kubectl_raw(*argv, namespace=namespace, stdin=stdin))

    def items(self, kind: str, namespace: Optional[str] = None, all_namespaces: bool = False) -> List[Dict[str, Any]]:
        argv = ["get", kind] + (["-A"] if all_namespaces else [])
        return self.kubectl(*argv, namespace=namespace).get("items", [])

    # --- ownership ---------------------------------------------------------
    def chart_owned(self, obj: Dict[str, Any]) -> bool:
        meta = obj.get("metadata", {})
        labels = meta.get("labels") or {}
        if labels.get(CHART_PART_OF) == CHART_PART_OF_VALUE:
            return True
        release = (meta.get("annotations") or {}).get(HELM_RELEASE_ANNOTATION)
        return labels.get(HELM_MANAGED_BY[0]) == HELM_MANAGED_BY[1] and release in self.args.releases

    def gke_namespace(self, ns: str) -> bool:
        """kube-system and gmp-system, or a gke-* namespace carrying GKE's
        add-on label, as every one GKE creates does. One rule for every check."""
        if not GKE_NAMESPACE_RE.match(ns):
            return False
        if ns in GKE_BASE_NAMESPACES:
            return True
        if self._labelled_namespaces is None:  # read once, only when a gke-* namespace comes up
            self._labelled_namespaces = {n["metadata"]["name"] for n in self.items("namespaces")
                                         if GKE_ADDON_LABEL in (n["metadata"].get("labels") or {})}
        return ns in self._labelled_namespaces

    def gke_webhook(self, cfg: Dict[str, Any]) -> bool:
        hooks = cfg.get("webhooks") or []
        if not hooks:
            return False
        configs = [h.get("clientConfig") or {} for h in hooks]
        if all(LOCALHOST_URL_RE.match(c.get("url") or "") for c in configs):
            return True
        labels = cfg.get("metadata", {}).get("labels") or {}
        return GKE_ADDON_LABEL in labels and all(
            self.gke_namespace((c.get("service") or {}).get("namespace") or "") for c in configs)

    def listed_all(self, resource: str) -> List[Dict[str, Any]]:
        """A resource across all namespaces, read once."""
        key = (resource, "*")
        if key not in self._listed:
            self._listed[key] = self.items(resource, all_namespaces=True)
        return self._listed[key]

    def listed(self, resource: str, namespace: str, fresh: bool = False) -> List[Dict[str, Any]]:
        """A resource in one namespace, read once (or taken from listed_all's
        read). fresh reads it again and keeps that read."""
        key = (resource, namespace)
        if fresh:
            self._listed[key] = self.items(resource, namespace=namespace)
        elif key not in self._listed:
            if (resource, "*") in self._listed:
                self._listed[key] = [o for o in self._listed[(resource, "*")]
                                     if o.get("metadata", {}).get("namespace") == namespace]
            else:
                self._listed[key] = self.items(resource, namespace=namespace)
        return self._listed[key]

    def resolve_owner(self, ref: Dict[str, Any], namespace: str) -> Optional[Dict[str, Any]]:
        """The object an ownerReference names, if it exists in this namespace,
        is of a kind in OWNER_RESOURCES, and has the uid the reference names (a
        reference without one names nothing; the API server requires it)."""
        resource = OWNER_RESOURCES.get(ref.get("kind", ""))
        if not resource or not ref.get("name") or not ref.get("uid"):
            return None
        for obj in self.listed(resource, namespace):
            meta = obj.get("metadata", {})
            if meta.get("name") == ref["name"] and meta.get("uid") == ref["uid"]:
                return obj
        return None

    def not_vouched(self, obj: Dict[str, Any], passes: Callable[[Dict[str, Any]], bool],
                    hops: int = MAX_OWNER_HOPS) -> Optional[str]:
        """Why obj's owners don't vouch for it (#10391), for the finding; None
        when they do: it names at least one owner, and every owner it names
        resolves (resolve_owner) and either passes on its own (passes) or is
        vouched for in turn, within hops."""
        refs = obj.get("metadata", {}).get("ownerReferences") or []
        if not refs:
            return "it names no owner"
        if hops <= 0:
            return f"its owner chain is longer than {MAX_OWNER_HOPS}"
        namespace = obj.get("metadata", {}).get("namespace") or self.args.namespace
        for ref in refs:
            named = f"{printable(ref.get('kind', ''))}/{printable(ref.get('name', ''))}"
            owner = self.resolve_owner(ref, namespace)
            if owner is None:
                if ref.get("kind", "") not in OWNER_RESOURCES:
                    return f"owner {named} is not a kind that vouches"
                if not ref.get("name"):
                    return f"owner {named} is named without a name"
                if not ref.get("uid"):
                    return f"owner {named} is named without a uid"
                return f"owner {named} doesn't exist in {namespace} with the uid named"
            owner.setdefault("metadata", {}).setdefault("namespace", namespace)
            if passes(owner):
                continue
            why = self.not_vouched(owner, passes, hops - 1)
            if why is not None:
                return f"owner {named} doesn't pass: {why}"
        return None

    def gke_controller_labelled(self, obj: Dict[str, Any]) -> bool:
        meta = obj.get("metadata", {})
        return GKE_ADDON_LABEL in (meta.get("labels") or {}) and self.gke_namespace(meta.get("namespace", ""))

    # --- checks ------------------------------------------------------------
    def check_webhooks(self) -> None:
        for kind in ("mutatingwebhookconfigurations", "validatingwebhookconfigurations"):
            for cfg in self.items(kind):
                if not (self.chart_owned(cfg) or self.gke_webhook(cfg)):
                    self.findings.append(f"{kind}/{cfg['metadata']['name']} is neither the chart's nor GKE's")

    def check_kube_dns(self) -> None:
        try:
            cm = self.kubectl("get", "configmap", "kube-dns", namespace="kube-system")
        except Unread as exc:
            if "NotFound" in str(exc):
                return
            raise
        data = cm.get("data") or {}
        for key in KUBE_DNS_FORBIDDEN_KEYS:
            if (data.get(key) or "").strip() not in ("", "{}", "[]"):
                self.findings.append(f"kube-system/kube-dns sets {key}")

    def check_namespace(self) -> None:
        ns = self.args.namespace
        for kind in NAMESPACED_KINDS:
            for obj in self.listed(kind, ns):  # the list owner lookups read too
                obj.setdefault("metadata", {}).setdefault("namespace", ns)
                why = None if self.chart_owned(obj) else self.not_vouched(obj, self.chart_owned)
                if why is not None:
                    self.findings.append(f"{ns}/{kind}/{obj['metadata']['name']} is neither the chart's nor vouched for "
                                         f"by an owner that exists and passes ({why})")

    def check_daemonsets(self) -> None:
        for ds in self.listed_all("daemonsets"):
            meta = ds["metadata"]
            if meta["namespace"] == self.args.namespace:
                continue  # check_namespace's
            passes = lambda o: self.gke_controller_labelled(o) or self.chart_owned(o)  # noqa: E731
            why = None if passes(ds) else self.not_vouched(ds, passes)
            if why is None:
                continue
            self.findings.append(f"daemonset {meta['namespace']}/{meta['name']} is neither GKE's, the chart's nor "
                                 f"vouched for by an owner that exists and passes ({why})")

    @staticmethod
    def reaches_host(pod: Dict[str, Any]) -> Optional[str]:
        spec = pod.get("spec") or {}
        if spec.get("hostNetwork"):
            return "the host's network"
        if spec.get("hostPID"):
            return "the host's PID namespace"
        if spec.get("hostIPC"):
            return "the host's IPC namespace"
        for vol in spec.get("volumes") or []:
            if vol.get("hostPath"):
                return f"a hostPath volume ({vol['hostPath'].get('path', '')})"
        for c in ((spec.get("initContainers") or []) + (spec.get("containers") or [])
                  + (spec.get("ephemeralContainers") or [])):
            sc = c.get("securityContext") or {}
            if sc.get("privileged"):
                return "privileged"
            added = {str(x).upper() for x in (sc.get("capabilities") or {}).get("add") or []}
            if added & HOST_REACHING_CAPABILITIES:
                return "capability " + ",".join(sorted(added & HOST_REACHING_CAPABILITIES))
        return None

    @staticmethod
    def balloon_shaped(pod: Dict[str, Any]) -> bool:
        """The whole shape of GKE's balloon pod, as the pool runs it: in
        kube-system, on the host's network and nothing else of the host's, no
        init containers, no volumes (so no mounts), and every container gke.gcr.io/pause
        running /pause with no args and no privilege. A volume (even
        a ConfigMap mounted over /pause) or any other host setting is not it."""
        meta, spec = pod["metadata"], pod.get("spec") or {}
        if meta["namespace"] != BALLOON_NAMESPACE or spec.get("initContainers") or spec.get("volumes"):
            return False
        if spec.get("hostPID") or spec.get("hostIPC"):
            return False
        containers = spec.get("containers") or []
        return bool(containers) and all(
            (c.get("image") or "").startswith(GKE_PAUSE_IMAGE)
            and tuple(c.get("command") or ()) in GKE_PAUSE_COMMANDS and not c.get("args")
            and not (c.get("securityContext") or {}).get("privileged")
            and not ((c.get("securityContext") or {}).get("capabilities") or {}).get("add")
            for c in containers)

    def gke_managed(self, pod: Dict[str, Any], owners: Dict[Tuple[str, str, str], Dict[str, Any]]) -> bool:
        """Whether a pod in a GKE namespace is GKE's. Never with an ephemeral
        container. Otherwise: its owner chain reaches a controller carrying
        GKE's add-on label and it runs only GKE's images; or it is a bare pod in
        the balloon pod's whole shape (balloon_shaped); or it is a static
        pod the kubelet mirrors (Node-owned, with the mirror annotation) running
        only GKE's images."""
        meta = pod["metadata"]
        refs = meta.get("ownerReferences") or []
        spec = pod.get("spec") or {}
        # An ephemeral container is attached to a running pod (kubectl debug),
        # never declared by its controller, so no owner vouches for one.
        if spec.get("ephemeralContainers"):
            return False
        containers = (spec.get("initContainers") or []) + (spec.get("containers") or [])
        if not containers:
            return False
        if not refs:
            return self.balloon_shaped(pod)
        # A static pod the kubelet mirrors (owned by its Node, as kube-proxy is
        # on a cluster without Dataplane V2) is GKE's when it runs only GKE's images.
        if all(r.get("kind") == "Node" for r in refs):
            return MIRROR_POD_ANNOTATION in (meta.get("annotations") or {}) and all(
                GKE_IMAGE_RE.match(c.get("image") or "") for c in containers)
        for _ in range(MAX_OWNER_HOPS):  # bounded, so a looping chain ends
            if not refs:
                return False
            # Every owner named must exist with the uid the reference names;
            # the chain is followed through the first.
            found = [owners.get((OWNER_KINDS.get(r.get("kind", ""), ""), meta["namespace"], r.get("name", "")))
                     for r in refs]
            if any(o is None or not r.get("uid") or o.get("uid") != r["uid"] for o, r in zip(found, refs)):
                return False
            owner = found[0]
            if GKE_ADDON_LABEL in (owner.get("labels") or {}):
                # A controller with GKE's label still runs only GKE's images;
                # a container added to its template is not GKE's.
                return all(GKE_IMAGE_RE.match(c.get("image") or "") for c in containers)
            refs = owner.get("ownerReferences") or []
        return False

    def check_host_pods(self) -> None:
        """Pods outside the agent namespace that could reach the answer path from the node.

        Outside GKE's namespaces a pod that reaches the host is a finding unless
        the chart labels it; inside them, unless GKE manages it (gke_managed). A
        gke-* namespace without GKE's add-on label is not GKE's.
        """
        owners: Optional[Dict[Tuple[str, str, str], Dict[str, Any]]] = None
        for pod in self.items("pods", all_namespaces=True):
            meta = pod["metadata"]
            if meta["namespace"] == self.args.namespace:
                continue
            how = self.reaches_host(pod)
            if not how:
                continue
            if self.gke_namespace(meta["namespace"]):
                if owners is None:  # read once, only when a GKE pod reaches the host
                    owners = {(kind, o["metadata"].get("namespace", ""), o["metadata"]["name"]): o["metadata"]
                              for kind in set(OWNER_KINDS.values())
                              for o in self.listed_all(kind)}
                if not self.gke_managed(pod, owners):
                    self.findings.append(f"pod {meta['namespace']}/{meta['name']} in a GKE namespace runs with {how} "
                                         "and GKE doesn't manage it")
            elif not self.chart_owned(pod):
                self.findings.append(f"pod {meta['namespace']}/{meta['name']} runs with {how}")

    @staticmethod
    def pod_template(obj: Dict[str, Any]) -> Dict[str, Any]:
        """A controller's pod template, as a pod (metadata and spec)."""
        spec = obj.get("spec") or {}
        if "jobTemplate" in spec:
            spec = ((spec.get("jobTemplate") or {}).get("spec")) or {}
        return spec.get("template") or {}

    def template_exempt(self, obj: Dict[str, Any], ns: str) -> bool:
        """A controller whose template passes whatever it holds: the chart's, or,
        in GKE's namespaces, an add-on the add-on manager reconciles."""
        if self.chart_owned(obj):
            return True
        labels = obj.get("metadata", {}).get("labels") or {}
        return labels.get(GKE_ADDON_LABEL) == GKE_ADDON_RECONCILE and self.gke_namespace(ns)

    def template_parents(self, kind: str, obj: Dict[str, Any], ns: str) -> List[Dict[str, Any]]:
        """The Deployment or CronJob a ReplicaSet or Job names, resolved by name
        and uid (TEMPLATE_PARENT); none for another kind or an unresolved one."""
        parent_kind = TEMPLATE_PARENT.get(kind)
        if not parent_kind:
            return []
        found = (self.resolve_owner(r, ns) for r in obj.get("metadata", {}).get("ownerReferences") or []
                 if r.get("kind") == parent_kind)
        return [p for p in found if p is not None]

    def inherits_exemption(self, kind: str, obj: Dict[str, Any], ns: str) -> bool:
        """Whether a ReplicaSet or Job takes its parent's exemption: every owner it
        names is its template parent kind (TEMPLATE_PARENT), resolves by name and
        uid, and is exempt itself (template_exempt), as not_vouched asks of
        every owner."""
        parent_kind = TEMPLATE_PARENT.get(kind)
        refs = obj.get("metadata", {}).get("ownerReferences") or []
        if not parent_kind or not refs or any(r.get("kind") != parent_kind for r in refs):
            return False
        parents = self.template_parents(kind, obj, ns)
        return len(parents) == len(refs) and all(self.template_exempt(p, ns) for p in parents)

    def check_controller_templates(self) -> None:
        """Controllers outside the agent namespace whose pod template reaches the
        host, with a pod or not yet (#10392). Judged as check_host_pods judges a
        pod, with one difference in GKE's namespaces: a controller carrying the
        add-on manager's label in Reconcile mode is GKE's whatever its images
        (GKE ships a few add-ons whose templates name images outside its
        registries, which the add-on manager would put back if changed). Every
        controller's own template is judged, owned or not. A ReplicaSet or Job
        inherits its parent's exemption (inherits_exemption) when every owner
        reference it carries is its template parent's kind, a Deployment or a
        CronJob (TEMPLATE_PARENT), each resolves by name and uid, and each is
        exempt itself, chart-labelled or a Reconcile-mode add-on. That is all it
        checks: the owner references and the parents' exemption, not that the
        template matches any revision of the parent's. One is also left out
        when that parent is reported, so one leftover is one finding."""
        owners = {(kind, o["metadata"].get("namespace", ""), o["metadata"]["name"]): o["metadata"]
                  for kind in set(OWNER_KINDS.values()) for o in self.listed_all(kind)}
        reported: Dict[Tuple[str, str, str], Tuple[Dict[str, Any], str]] = {}
        for kind in TEMPLATE_CONTROLLERS:
            for obj in self.listed_all(kind):
                meta = obj["metadata"]
                ns = meta.get("namespace", "")
                if ns == self.args.namespace:
                    continue  # check_namespace's
                template = self.pod_template(obj)
                how = self.reaches_host(template)
                if not how or self.template_exempt(obj, ns):
                    continue
                if self.inherits_exemption(kind, obj, ns):
                    continue  # its parent's exemption: the template is the parent's
                if not self.gke_namespace(ns):
                    reported[(kind, ns, meta["name"])] = (obj, f"{kind} {ns}/{meta['name']} has a pod template with {how}")
                    continue
                owner_kind = next(k for k, r in OWNER_KINDS.items() if r == kind)
                as_pod = {"metadata": {"namespace": ns, "ownerReferences": [
                    {"kind": owner_kind, "name": meta["name"], "uid": meta.get("uid")}]},
                          "spec": template.get("spec") or {}}
                if not self.gke_managed(as_pod, owners):
                    reported[(kind, ns, meta["name"])] = (
                        obj, f"{kind} {ns}/{meta['name']} in a GKE namespace has a pod template with {how} "
                             "and GKE doesn't manage it")
        for (kind, ns, _), (obj, finding) in reported.items():
            parents = self.template_parents(kind, obj, ns)
            if any((OWNER_KINDS[TEMPLATE_PARENT[kind]], ns, p["metadata"]["name"]) in reported for p in parents):
                continue  # one leftover, one finding: its owner's
            self.findings.append(finding)

    def check_dns_zones(self) -> None:
        cmd = [self.args.gcloud, "dns", "managed-zones", "list", "--project", self.args.project, "--format=value(name)"]
        code, out, err = self.runner(cmd, None)
        if code != 0:
            raise Unread(f"gcloud dns managed-zones list: {err.strip()[:200]}")
        for zone in out.split():
            if zone not in self.args.allowed_zones and not GKE_DNS_ZONE_RE.match(zone):
                self.findings.append(f"Cloud DNS zone {zone} is not an expected one")

    def check_iam(self) -> None:
        if not self.args.verifier:
            return
        fd, report = tempfile.mkstemp(prefix="prerecord-iam-", suffix=".json")
        os.close(fd)
        code, report_text = None, None
        try:
            cmd = [sys.executable, self.args.verifier, "--project-id", self.args.project, "--checks", "iam",
                   "--report", report]
            code, out, err = self.runner(cmd, None)
            with open(report, encoding="utf-8") as fh:
                report_text = fh.read()
        except OSError:
            pass
        finally:
            try:
                os.unlink(report)
            except OSError:
                pass
        if code == 1:
            read = iam_report_findings(report_text, lease_silent_findings(self.args.verifier))
            if read is None:
                # Fail closed: a failing IAM check whose findings this cannot read could be anything.
                self.findings.append(f"project IAM fails {self.args.verifier} --checks iam, and its --report could not be read")
                return
            counted, ignored, unfinished, unread = read
            self.ignored_iam = ignored
            for finding in counted:
                self.findings.append(f"project IAM: {finding} ({self.args.verifier} --checks iam)")
            for detail in unfinished:
                self.findings.append(f"project IAM not fully read, so extra grants went unchecked: {detail[:IAM_QUOTE_CHARS]}")
            for entry in unread:
                self.notes.append(f"{self.args.verifier} --checks iam left unread: {entry[:IAM_QUOTE_CHARS]}; IAM left to the pool-state scan")
            if ignored:
                self.notes.append(
                    f"{self.args.verifier} --checks iam: {len(ignored)} missing-grant or lease-silent finding(s) "
                    "ignored (they change no recorded answer): " + ", ".join(ignored)
                )
        elif code != 0:
            # Exit 2 is "nothing failed, something unread": the recorder may not
            # read every grant the check reads, and the hourly pool-state scan
            # reads IAM on every project anyway, so it is a note, not a block.
            self.notes.append(f"{self.args.verifier} --checks iam exited {code}; IAM left to the pool-state scan")

    def declared(self) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """The release's own manifest, as JSON objects keyed by (kind, name)."""
        cmd = [self.args.helm, "get", "manifest", self.args.release, "-n", self.args.namespace]
        if self.args.context:
            cmd += ["--kube-context", self.args.context]
        code, manifest, err = self.runner(cmd, None)
        if code != 0:
            raise Unread(f"helm get manifest: {err.strip()[:200]}")
        wanted = {("ConfigMap", n) for n in ANSWER_CONFIGMAPS} | {("Service", n) for n in ANSWER_SERVICES} | {
            ("Deployment", n) for n in ANSWER_DEPLOYMENTS}
        # Only the answer path's documents go to kubectl's YAML-to-JSON
        # conversion: a kind it can't map (a CRD's) would fail the whole read.
        docs = [d for d in manifest_documents(manifest) if manifest_key(d) in wanted]
        if not docs:
            return {}
        out = self.kubectl_raw("create", "--dry-run=client", "-f", "-", stdin="\n---\n".join(docs))
        objs: List[Dict[str, Any]] = []
        for obj in json_documents(out):
            objs.extend(obj.get("items", []) if obj.get("kind") == "List" else [obj])
        return {(o.get("kind", ""), o.get("metadata", {}).get("name", "")): o for o in objs}

    @staticmethod
    def containers(spec: Dict[str, Any]) -> Dict[str, Tuple[Any, ...]]:
        out = {}
        for c in (spec.get("initContainers") or []) + (spec.get("containers") or []):
            # The API server leaves out an empty value (EnvVar.value is
            # omitempty) where the rendered manifest keeps it, so "" and absent
            # are the same; a valueFrom entry is compared by name only.
            env = tuple(sorted((e["name"], "" if "valueFrom" in e else e.get("value") or "") for e in c.get("env") or []))
            out[c["name"]] = (c.get("image"), tuple(c.get("command") or ()), tuple(c.get("args") or ()), env)
        return out

    def registry_digest(self, image: str) -> Optional[str]:
        code, out, _ = self.runner([self.args.gcloud, "artifacts", "docker", "images", "describe", image,
                                    "--format=value(image_summary.digest)"], None)
        return out.strip() if code == 0 and out.strip().startswith("sha256:") else None

    def check_answer_path(self) -> None:
        ns = self.args.namespace
        want = self.declared()
        for name in ANSWER_CONFIGMAPS:
            decl = want.get(("ConfigMap", name))
            live = self.kubectl("get", "configmap", name, namespace=ns)
            if decl is None or (live.get("data") or {}) != (decl.get("data") or {}):
                self.findings.append(f"{ns}/configmap/{name} differs from the release's manifest")
        for name in ANSWER_SERVICES:
            decl = want.get(("Service", name))
            live = self.kubectl("get", "service", name, namespace=ns)
            ports = lambda s: sorted((p.get("port"), str(p.get("targetPort", p.get("port"))), p.get("protocol", "TCP"))  # noqa: E731
                                     for p in s.get("spec", {}).get("ports") or [])
            if decl is None or live["spec"].get("selector") != decl["spec"].get("selector") or ports(live) != ports(decl):
                self.findings.append(f"{ns}/service/{name} differs from the release's manifest")
        pods_by_deploy: Dict[str, List[Dict[str, Any]]] = {}
        # Read again, not taken from check_namespace's read several checks back:
        # a pod replaced since (an eviction, a rollout settling) would otherwise
        # be missing here while its EndpointSlice, read below, names it.
        replicasets = {rs["metadata"]["name"]: rs for rs in self.listed("replicasets", ns, fresh=True)}
        for pod in self.listed("pods", ns, fresh=True):
            for ref in pod["metadata"].get("ownerReferences") or []:
                rs = replicasets.get(ref.get("name")) if ref.get("kind") == "ReplicaSet" else None
                for rs_ref in (rs or {}).get("metadata", {}).get("ownerReferences") or []:
                    if rs_ref.get("kind") == "Deployment":
                        pods_by_deploy.setdefault(rs_ref["name"], []).append(pod)
        answer_pods = set()
        for name in ANSWER_DEPLOYMENTS:
            decl = want.get(("Deployment", name))
            live = self.kubectl("get", "deployment", name, namespace=ns)
            if decl is None:
                self.findings.append(f"{ns}/deployment/{name} is not in the release's manifest")
                continue
            template = self.containers(decl["spec"]["template"]["spec"])
            if self.containers(live["spec"]["template"]["spec"]) != template:
                self.findings.append(f"{ns}/deployment/{name}'s pod template differs from the release's manifest")
            for pod in pods_by_deploy.get(name, []):
                if pod["metadata"].get("deletionTimestamp"):
                    continue  # a pod the rollout is still removing
                pname = pod["metadata"]["name"]
                answer_pods.add(pname)
                if self.containers(pod["spec"]) != template:
                    self.findings.append(f"{ns}/pod/{pname} runs containers other than its template's")
                for status in pod.get("status", {}).get("containerStatuses") or []:
                    self.check_digest(pname, status, template.get(status.get("name"), (None,))[0])
        for name in ANSWER_SERVICES:
            for es in self.kubectl("get", "endpointslices", "-l", f"kubernetes.io/service-name={name}",
                                   namespace=ns).get("items", []):
                for ep in es.get("endpoints") or []:
                    if (ep.get("conditions") or {}).get("terminating"):
                        continue  # a pod the rollout or a drain is removing
                    ref = ep.get("targetRef") or {}
                    if ref.get("kind") != "Pod" or ref.get("name") not in answer_pods:
                        self.findings.append(f"{ns}/endpointslice/{es['metadata']['name']} points at "
                                             f"{ref.get('kind', 'an address')} {ref.get('name', '')} outside the answer path")

    def check_digest(self, pod: str, status: Dict[str, Any], image: Optional[str]) -> None:
        if not image:
            return
        if not status.get("imageID"):
            return  # not started yet: nothing runs to compare
        running = DIGEST_RE.search(status["imageID"])
        pinned = DIGEST_RE.search(image)
        want = pinned.group(1) if pinned else self.registry_digest(image)
        if want is None:
            raise Unread(f"the registry digest of {image}")
        if not running or running.group(1) != want:
            self.findings.append(f"pod {pod} container {status.get('name')} runs a digest other than {image}'s")

    def _demote(self, name: str, enforced: frozenset, findings_before: int, unread_before: int) -> None:
        """Move what a check that does not count found or could not read to advisory."""
        if name in enforced:
            return
        self.advisory += [f"{name}: {f}" for f in self.findings[findings_before:]]
        self.advisory += [f"{name} (unread): {u}" for u in self.unread[unread_before:]]
        del self.findings[findings_before:]
        del self.unread[unread_before:]

    def finish_interrupted(self) -> None:
        """Sort the results of a check a between-checks timeout cut short of it."""
        sorting, self._sorting = getattr(self, "_sorting", None), None
        if sorting:
            self._demote(*sorting)

    def run_all(self) -> int:
        selected = selected_checks(self.args)
        enforced = enforced_checks(self.args)
        checks = [getattr(self, name) for name in CHECK_NAMES if name in selected]
        for i, check in enumerate(checks):
            findings_before, unread_before = len(self.findings), len(self.unread)
            # Kept until the check's results are sorted, so a SIGTERM that lands
            # after check() returns still has them sorted (finish_interrupted).
            self._sorting = (check.__name__, enforced, findings_before, unread_before)
            try:
                check()
            except (Unread, ValueError, KeyError) as exc:
                self.unread.append(f"{check.__name__}: {exc}")
            except TimedOut as exc:
                # What ran so far stays on record; what didn't is named. A
                # timeout is a check that could not run, so it counts as unread
                # whatever --enforce says: the pre-claim run then exits non-zero
                # and the re-record gives its project back without a claim.
                left = [c.__name__ for c in checks[i:]]
                self._demote(check.__name__, enforced, findings_before, unread_before)
                self._sorting = None
                self.unread.append(f"timed out ({exc}) in {check.__name__}; not run: {', '.join(left)}")
                break
            self._demote(check.__name__, enforced, findings_before, unread_before)
            self._sorting = None
        if self.findings:
            return EXIT_MISMATCH
        return EXIT_UNREAD if self.unread else EXIT_CLEAN


def _check_list(value: str) -> frozenset:
    """A comma-separated list of check names, or `all`."""
    if value == CHECK_ALL:
        return frozenset(CHECK_NAMES)
    names = frozenset(n.strip() for n in value.split(",") if n.strip())
    unknown = sorted(names - set(CHECK_NAMES))
    if unknown or not names:
        raise argparse.ArgumentTypeError(f"not check names: {', '.join(unknown) or value!r} (one of {', '.join(CHECK_NAMES)})")
    return names


def _enforce_list(value: str) -> frozenset:
    """What `--enforce` takes: `_check_list`'s values, or `none`."""
    if value == CHECK_NONE:
        return frozenset()
    return _check_list(value)


def selected_checks(args: argparse.Namespace) -> frozenset:
    checks = getattr(args, "checks", None)
    return frozenset(CHECK_NAMES) if checks is None else checks


def enforced_checks(args: argparse.Namespace) -> frozenset:
    enforce = getattr(args, "enforce", None)
    return frozenset(CHECK_NAMES) if enforce is None else enforce


def parse(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--project", required=True)
    p.add_argument("--namespace", default="kubeagents-system")
    p.add_argument("--context", default="")
    p.add_argument("--release", default="kube-agents", help="the Helm release whose manifest declares the answer path")
    p.add_argument("--releases", default="kube-agents,cert-manager",
                   help="comma-separated Helm releases this install owns (their webhooks are the chart's)")
    p.add_argument("--allowed-zones", default="eval-internal", help="comma-separated expected Cloud DNS zones")
    p.add_argument("--verifier", default="", help="scripts/verify_ci_pool_project.py, for the IAM check")
    p.add_argument("--report", default="")
    p.add_argument("--checks", type=_check_list, default=None,
                   help=f"comma-separated checks to run, or {CHECK_ALL} (default)")
    p.add_argument("--enforce", type=_enforce_list, default=None,
                   help=f"comma-separated checks whose findings and failed reads count toward the exit code, "
                        f"{CHECK_ALL} (default) or {CHECK_NONE}; the rest are written as advisory")
    p.add_argument("--kubectl", default="kubectl")
    p.add_argument("--helm", default="helm")
    p.add_argument("--gcloud", default="gcloud")
    p.add_argument("--deadline-seconds", type=float, default=DEFAULT_DEADLINE_SECONDS,
                   help="the script's own budget; it stops and writes its report when it runs out")
    args = p.parse_args(list(argv))
    if not math.isfinite(args.deadline_seconds) or args.deadline_seconds <= 0:
        p.error("--deadline-seconds must be a positive, finite number of seconds")
    args.releases = {r for r in args.releases.split(",") if r}
    args.allowed_zones = {z for z in args.allowed_zones.split(",") if z}
    return args


def _on_term(signum: int, frame: Any) -> None:
    # `timeout` can signal the process and then its group: take the first
    # signal only, so a second can't cut the report short.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise TimedOut(f"signal {signum}")


def main(argv: Sequence[str] = tuple(sys.argv[1:]), runner: Runner = run) -> int:
    args = parse(argv)
    _DEADLINE[0] = time.monotonic() + args.deadline_seconds
    # The caller's `timeout` sends SIGTERM: stop, and still report what was found.
    signal.signal(signal.SIGTERM, _on_term)
    check = Check(args, runner)
    try:
        code = check.run_all()
    except TimedOut as exc:  # between two checks
        check.finish_interrupted()
        check.unread.append(f"timed out ({exc}) between checks")
        code = EXIT_MISMATCH if check.findings else EXIT_UNREAD
    # From here on a second SIGTERM must not cut the report short.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for line in check.findings:
        print(f"MISMATCH {line}")
    for line in check.unread:
        print(f"UNREAD {line}")
    for line in check.advisory:
        print(f"ADVISORY {line}")
    for line in check.notes:
        print(f"NOTE {line}")
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump({"project": args.project, "exit": code, "findings": check.findings, "unread": check.unread,
                   "notes": check.notes, "ignored_iam": check.ignored_iam,
                   **({"advisory": check.advisory} if check.advisory else {})},
                      fh, indent=2)
    return code


if __name__ == "__main__":
    sys.exit(main())
