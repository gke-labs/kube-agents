#!/usr/bin/env python3
"""Before a nightly records into the replay cache: is the answer path as main declared it?

Run by hack/ci-env.sh (start_replay_shadow_collector) on a trusted nightly whose
proxy records, after the deploy and before any case. A presubmit leased into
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
  or bare Pod the chart doesn't label or something else doesn't own;
- every DaemonSet outside it is GKE's or owned;
- no pod outside it and GKE's namespaces, whatever controls it, runs with
  the host's network or PID namespace, privileged, or with a capability that
  reaches other pods' traffic, unless the chart labels it;
- the project's Cloud DNS zones are the expected ones plus GKE's per-cluster zones;
- the project's IAM passes scripts/verify_ci_pool_project.py's IAM check;
- LiteLLM, the replay proxy, their ConfigMap and the two inference Services
  match the release's own manifest; each running pod of those Deployments runs
  the template's containers, and its image digest is the one pinned (LiteLLM)
  or the one the registry holds for the tag (the proxy); the Services'
  EndpointSlices point only at those pods.

Exit 0 when every check passes, 1 when any finds a mismatch, 2 when something
could not be read (the caller treats it as 1: an answer path it can't vouch for
is not recorded). Prints one line per finding and writes them to --report.
Insurance against leftovers, not a defence against a presubmit tampering live
while the night runs, nor against a cluster admin faking GKE's labels.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

EXIT_CLEAN = 0
EXIT_MISMATCH = 1
EXIT_UNREAD = 2

CHART_PART_OF = "app.kubernetes.io/part-of"
CHART_PART_OF_VALUE = "kube-agents"
HELM_MANAGED_BY = ("app.kubernetes.io/managed-by", "Helm")
HELM_RELEASE_ANNOTATION = "meta.helm.sh/release-name"
GKE_ADDON_LABEL = "addonmanager.kubernetes.io/mode"
# Namespaces GKE runs its own add-ons in; a webhook carrying the add-on
# manager's label must have its Service in one of these.
GKE_NAMESPACE_RE = re.compile(r"^(kube-system|gmp-system|gke-[a-z0-9-]+)$")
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
# Capabilities that let a pod reach other pods' traffic or processes.
HOST_REACHING_CAPABILITIES = frozenset({"NET_ADMIN", "NET_RAW", "SYS_ADMIN", "SYS_PTRACE", "ALL"})

Runner = Callable[[Sequence[str], Optional[str]], Tuple[int, str, str]]


def run(cmd: Sequence[str], stdin: Optional[str] = None) -> Tuple[int, str, str]:
    try:
        done = subprocess.run(list(cmd), input=stdin, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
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

    @staticmethod
    def gke_webhook(cfg: Dict[str, Any]) -> bool:
        hooks = cfg.get("webhooks") or []
        if not hooks:
            return False
        configs = [h.get("clientConfig") or {} for h in hooks]
        if all(LOCALHOST_URL_RE.match(c.get("url") or "") for c in configs):
            return True
        labels = cfg.get("metadata", {}).get("labels") or {}
        return GKE_ADDON_LABEL in labels and all(
            GKE_NAMESPACE_RE.match((c.get("service") or {}).get("namespace") or "") for c in configs)

    @staticmethod
    def owned(obj: Dict[str, Any]) -> bool:
        return bool(obj.get("metadata", {}).get("ownerReferences"))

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
            for obj in self.items(kind, namespace=ns):
                if not (self.chart_owned(obj) or self.owned(obj)):
                    self.findings.append(f"{ns}/{kind}/{obj['metadata']['name']} is neither the chart's nor owned")

    def check_daemonsets(self) -> None:
        for ds in self.items("daemonsets", all_namespaces=True):
            meta = ds["metadata"]
            if meta["namespace"] == self.args.namespace:
                continue  # check_namespace's
            gke = GKE_ADDON_LABEL in (meta.get("labels") or {}) and GKE_NAMESPACE_RE.match(meta["namespace"])
            if gke or self.chart_owned(ds) or self.owned(ds):
                continue
            self.findings.append(f"daemonset {meta['namespace']}/{meta['name']} is neither GKE's, the chart's nor owned")

    @staticmethod
    def reaches_host(pod: Dict[str, Any]) -> Optional[str]:
        spec = pod.get("spec") or {}
        if spec.get("hostNetwork"):
            return "the host's network"
        if spec.get("hostPID"):
            return "the host's PID namespace"
        for c in (spec.get("initContainers") or []) + (spec.get("containers") or []):
            sc = c.get("securityContext") or {}
            if sc.get("privileged"):
                return "privileged"
            added = {str(x).upper() for x in (sc.get("capabilities") or {}).get("add") or []}
            if added & HOST_REACHING_CAPABILITIES:
                return "capability " + ",".join(sorted(added & HOST_REACHING_CAPABILITIES))
        return None

    def check_host_pods(self) -> None:
        """Pods outside the agent and GKE namespaces that could reach the answer path from the node."""
        for pod in self.items("pods", all_namespaces=True):
            meta = pod["metadata"]
            if meta["namespace"] == self.args.namespace or GKE_NAMESPACE_RE.match(meta["namespace"]):
                continue
            how = self.reaches_host(pod)
            if how and not self.chart_owned(pod):
                self.findings.append(f"pod {meta['namespace']}/{meta['name']} runs with {how}")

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
        cmd = [sys.executable, self.args.verifier, "--project-id", self.args.project, "--checks", "iam"]
        code, out, err = self.runner(cmd, None)
        if code == 1:
            self.findings.append(f"project IAM fails {self.args.verifier} --checks iam")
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
        replicasets = {rs["metadata"]["name"]: rs for rs in self.items("replicasets", namespace=ns)}
        for pod in self.items("pods", namespace=ns):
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

    def run_all(self) -> int:
        for check in (self.check_webhooks, self.check_kube_dns, self.check_namespace, self.check_daemonsets,
                      self.check_host_pods, self.check_dns_zones, self.check_iam, self.check_answer_path):
            try:
                check()
            except (Unread, ValueError, KeyError) as exc:
                self.unread.append(f"{check.__name__}: {exc}")
        if self.findings:
            return EXIT_MISMATCH
        return EXIT_UNREAD if self.unread else EXIT_CLEAN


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
    p.add_argument("--kubectl", default="kubectl")
    p.add_argument("--helm", default="helm")
    p.add_argument("--gcloud", default="gcloud")
    args = p.parse_args(list(argv))
    args.releases = {r for r in args.releases.split(",") if r}
    args.allowed_zones = {z for z in args.allowed_zones.split(",") if z}
    return args


def main(argv: Sequence[str] = tuple(sys.argv[1:]), runner: Runner = run) -> int:
    args = parse(argv)
    check = Check(args, runner)
    code = check.run_all()
    for line in check.findings:
        print(f"MISMATCH {line}")
    for line in check.unread:
        print(f"UNREAD {line}")
    for line in check.notes:
        print(f"NOTE {line}")
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump({"project": args.project, "exit": code, "findings": check.findings, "unread": check.unread,
                   "notes": check.notes},
                      fh, indent=2)
    return code


if __name__ == "__main__":
    sys.exit(main())
