#!/usr/bin/env python3
# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Dry-run the rendered dispatch Job and session pods on the install's cluster, and report what it rewrote.

The admission policies hold the Jobs the dispatcher creates, and the pods the
gateway creates, to what the operator rendered:

- The dispatcher Job policy (k8s-operator/config/admission/a2a-dispatcher-job-policy.yaml)
  requires a Job's pod spec, labels and annotations to equal its template's,
  and forbids affinity, a node selector, tolerations, priority and another
  scheduler.
- The gateway pod policy (a2a-gateway-pod-policy.yaml) forbids affinity,
  another scheduler, positive priority, a runtime class other than gvisor, and
  tolerations beyond a short list.

A cluster's own admission can rewrite those fields before the policy sees
them. GKE Autopilot does: a pod marked
`cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` gets an
extended-duration node affinity and a 500m CPU request, which the Job policy
then refuses (#8140, #8143). No CI case creates a dispatch Job, so CI never
saw it, although the eval install's host is Autopilot.

This step sends each rendered object to the cluster with
`kubectl create --dry-run=server`, which runs admission, Autopilot's included,
and persists nothing. It compares what came back on the fields the policy
for that object pins. A pinned field the cluster changed is a finding: the
cluster would make the policy refuse every such object. A dry-run the cluster
refuses outright is one too. A dry-run that fails for any other reason, such
as a missing RuntimeClass on this cluster, is a note, not a finding, since
it says nothing about the policy.

The objects are fixtures the code's own tests hold equal to what it renders:
the dispatcher's (`TestTheBuiltJobMatchesTheAdmissionFixture`,
a2a/dispatch/kubejobs_test.go) for the Job, and the gateway's
(`TestSpawnedSessionPodsMatchTheAdmissionFixture`,
a2a/gateway/session_pod_admission_fixture_test.go) for the session pods. So a
change to a template reaches this step on the same pull request. Each is
created under a fresh generated name as its namespace's default
ServiceAccount, since the fixture's own isn't on this cluster.

The Job is compared as the policy compares it. The operator writes the
template the policy holds a Job to from a server-side dry-run of a
PodTemplate (defaultedJobTemplate, agentprofile_job_template.go), so this
step dry-runs the same template as a PodTemplate and as a Job, in the
namespace dispatch Jobs run in (`--profiles-namespace`), and requires the
two pod specs to be equal, as the policy does. It also applies the policy's
placement rule to the Job. In a profiles namespace with no Job-mode
templates, the dispatcher policy itself denies any dispatch-marked Job (its
params are missing), so the step falls back to `--namespace` and says so.

Advisory by default: it prints its findings and writes them to `--out`, and
exits 0 unless `--strict` is set.
"""

from __future__ import annotations

import argparse
import copy
import json
import pathlib
import subprocess
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
DISPATCH_JOB_FIXTURE = ROOT / "k8s-operator" / "internal" / "controller" / "testdata" / "a2a-dispatcher-job.json"
SESSION_PODS_FIXTURE = ROOT / "k8s-operator" / "internal" / "controller" / "testdata" / "a2a-gateway-session-pods.json"
# The labels the Job controller adds to a Job's pod template, which the Job
# policy allows beside the template's (its `controllerLabels` variable).
JOB_CONTROLLER_LABELS = frozenset(
    {"batch.kubernetes.io/controller-uid", "batch.kubernetes.io/job-name", "controller-uid", "job-name"}
)
# The gateway pod policy's placement rule (a2a-gateway-pod-policy.yaml): the
# schedulers it allows (GKE Autopilot's among them) and the toleration shapes
# mutating admission may add. session_pinned mirrors that rule exactly.
SESSION_SCHEDULERS = frozenset({"default-scheduler", "gke.io/optimize-utilization-scheduler"})
DEFAULT_SCHEDULER = "default-scheduler"
KUBECTL_TIMEOUT_SECONDS = 60
# kubectl's own request bound, under the process bound, so it fails cleanly.
KUBECTL_REQUEST_TIMEOUT = "30s"
DISPATCH_JOB_POLICY = "kube-agents-a2a-dispatcher-job"
# A refusal by admission, as kubectl prints it: a webhook or an admission
# policy denied the object. Anything else is a note, including a bare
# "is forbidden", which is also how RBAC and a missing RuntimeClass read.
REFUSED_MARKERS = ("admission webhook", "denied the request", "ValidatingAdmissionPolicy", "violates PodSecurity")


def _scheduler(spec: dict[str, Any]) -> str:
    return spec.get("schedulerName") or DEFAULT_SCHEDULER


def _resources(spec: dict[str, Any]) -> list[Any]:
    return [c.get("resources") or {} for c in (spec.get("containers") or []) + (spec.get("initContainers") or [])]


def job_placement_broken(spec: dict[str, Any]) -> list[str]:
    """What a Job's pod spec breaks of the dispatcher Job policy's placement rule."""
    broken = []
    if any(not (tl.get("key") == "kubernetes.io/arch" and tl.get("effect") == "NoSchedule") for tl in spec.get("tolerations") or []):
        broken.append("tolerations")
    for field in ("nodeSelector", "affinity", "priorityClassName"):
        if field in spec:
            broken.append(field)
    if "schedulerName" in spec and spec["schedulerName"] != DEFAULT_SCHEDULER:
        broken.append("schedulerName")
    return broken


def _diff_paths(a: Any, b: Any, path: str = "") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        out: list[str] = []
        for k in sorted(set(a) | set(b)):
            out += _diff_paths(a.get(k), b.get(k), f"{path}.{k}" if path else k) if (k in a and k in b) else [f"{path}.{k}" if path else k]
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        out = []
        for i, (x, y) in enumerate(zip(a, b)):
            out += _diff_paths(x, y, f"{path}[{i}]")
        return out
    return [] if a == b else [path or "(root)"]


def job_findings(job_template: dict[str, Any], defaulted: dict[str, Any]) -> dict[str, Any]:
    """Where a dry-run Job's pod template parts from the defaulted template, as the Job policy reads them."""
    spec, want = job_template.get("spec") or {}, defaulted.get("spec") or {}
    meta, want_meta = job_template.get("metadata") or {}, defaulted.get("metadata") or {}
    labels = {k: v for k, v in (meta.get("labels") or {}).items() if k not in JOB_CONTROLLER_LABELS}
    out: dict[str, Any] = {}
    unequal = _diff_paths(want, spec)
    if unequal:
        out["podSpecNotEqual"] = unequal
    placement = job_placement_broken(spec)
    if placement:
        out["placementRuleBroken"] = placement
    if (meta.get("annotations") or {}) != (want_meta.get("annotations") or {}):
        out["annotations"] = _diff_paths(want_meta.get("annotations") or {}, meta.get("annotations") or {}, "annotations")
    if labels != (want_meta.get("labels") or {}):
        out["labels"] = _diff_paths(want_meta.get("labels") or {}, labels, "labels")
    return out


def _session_toleration_allowed(t: dict[str, Any], gvisor: bool) -> bool:
    key, op, effect = t.get("key"), t.get("operator"), t.get("effect")
    return (
        (key in ("node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable") and op == "Exists" and effect == "NoExecute")
        or (key == "kubernetes.io/arch" and op == "Equal" and effect == "NoSchedule")
        or (gvisor and key == "sandbox.gke.io/runtime" and op == "Equal" and t.get("value") == "gvisor" and effect == "NoSchedule")
    )


def session_pinned(pod: dict[str, Any]) -> dict[str, Any]:
    """What a session pod breaks of the gateway pod policy's placement rule.

    The fixture keeps the rule, so anything listed after a dry-run is the
    cluster's doing.
    """
    spec = pod.get("spec") or {}
    gvisor = spec.get("runtimeClassName") == "gvisor"
    broken = []
    if "runtimeClassName" in spec and not gvisor:
        broken.append("runtimeClassName")
    if "affinity" in spec:
        broken.append("affinity")
    if (spec.get("priority") or 0) > 0:
        broken.append("priority")
    if "schedulerName" in spec and spec["schedulerName"] not in SESSION_SCHEDULERS:
        broken.append("schedulerName")
    broken += sorted(
        "toleration " + str(t.get("key", "")) for t in (spec.get("tolerations") or []) if not _session_toleration_allowed(t, gvisor)
    )
    selector = spec.get("nodeSelector")
    if selector is not None and not (gvisor and selector == {"sandbox.gke.io/runtime": "gvisor"}):
        broken.append("nodeSelector " + ",".join(sorted(selector)))
    return {"placementRuleBroken": broken}


def _for_dry_run(obj: dict[str, Any], namespace: str) -> dict[str, Any]:
    out = copy.deepcopy(obj)
    meta = out.setdefault("metadata", {})
    for key in ("name", "uid", "resourceVersion", "creationTimestamp", "ownerReferences", "managedFields"):
        meta.pop(key, None)
    meta["generateName"] = "autopilot-dry-run-"
    meta["namespace"] = namespace
    out.pop("status", None)
    pod_spec = out["spec"]["template"]["spec"] if out.get("kind") == "Job" else out["spec"]
    pod_spec["serviceAccountName"] = "default"
    return out


def _pod_template(job: dict[str, Any]) -> dict[str, Any]:
    """The Job's pod template as a PodTemplate, as the operator dry-runs it to default it."""
    return {
        "apiVersion": "v1",
        "kind": "PodTemplate",
        "metadata": {"generateName": "autopilot-dry-run-", "namespace": job["metadata"]["namespace"]},
        "template": copy.deepcopy(job["spec"]["template"]),
    }


def dry_run(obj: dict[str, Any], context: str | None) -> tuple[dict[str, Any] | None, str]:
    """The object as the cluster's admission returned it, or None and kubectl's error."""
    argv = (["kubectl"] + (["--context", context] if context else [])
            + [f"--request-timeout={KUBECTL_REQUEST_TIMEOUT}", "create", "--dry-run=server", "-o", "json", "-f", "-"])
    try:
        done = subprocess.run(
            argv, input=json.dumps(obj), capture_output=True, text=True, timeout=KUBECTL_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"kubectl did not run: {exc}"
    if done.returncode != 0:
        lines = [line for line in done.stderr.strip().splitlines() if line.strip()]
        # The error line, not a warning before it; the whole text is classified.
        errors = [line for line in lines if line.startswith(("Error", "error"))]
        return None, (errors or lines or [f"kubectl exited {done.returncode}"])[-1] + ("\n" + "\n".join(lines) if len(lines) > 1 else "")
    try:
        return json.loads(done.stdout), ""
    except ValueError:
        return None, "kubectl printed no JSON"


def _refused(error: str) -> bool:
    return any(marker in error for marker in REFUSED_MARKERS)


def _first_line(error: str) -> str:
    return error.splitlines()[0] if error else error


def check_job(label: str, job: dict[str, Any], context: str | None, namespaces: list[str]) -> dict[str, Any]:
    notes = []
    for namespace in namespaces:
        sent = _for_dry_run(job, namespace)
        got, error = dry_run(sent, context)
        if got is None and DISPATCH_JOB_POLICY in error:
            # The dispatcher policy denies any dispatch-marked Job here: no Job-mode params in this namespace.
            notes.append(f"{namespace}: the dispatcher Job policy has no templates here")
            continue
        if got is None:
            return {"object": label, "namespace": namespace, "result": "refused" if _refused(error) else "not-checked",
                    "detail": _first_line(error), "notes": notes}
        defaulted, error = dry_run(_pod_template(sent), context)
        if defaulted is None:
            return {"object": label, "namespace": namespace, "result": "not-checked",
                    "detail": "the PodTemplate dry-run failed: " + _first_line(error), "notes": notes}
        changed = job_findings(got["spec"]["template"], defaulted["template"])
        return {"object": label, "namespace": namespace, "result": "mutated" if changed else "unchanged",
                "changed": changed, "notes": notes}
    return {"object": label, "result": "not-checked", "detail": "no namespace to dry-run in", "notes": notes}


def check_pod(label: str, pod: dict[str, Any], context: str | None, namespace: str) -> dict[str, Any]:
    sent = _for_dry_run(pod, namespace)
    got, error = dry_run(sent, context)
    if got is None:
        return {"object": label, "namespace": namespace, "result": "refused" if _refused(error) else "not-checked",
                "detail": _first_line(error)}
    after = session_pinned(got)["placementRuleBroken"]
    return {"object": label, "namespace": namespace, "result": "mutated" if after else "unchanged",
            "changed": {"placementRuleBroken": after} if after else {}}


def run(context: str | None, namespace: str, profiles_namespace: str | None) -> list[dict[str, Any]]:
    results = []
    job_namespaces = [n for n in (profiles_namespace, namespace) if n]
    try:
        job = json.loads(DISPATCH_JOB_FIXTURE.read_text(encoding="utf-8"))
        results.append(check_job("dispatch Job", job, context, job_namespaces))
    except Exception as exc:  # an odd reply must not cost the other objects their check
        results.append({"object": "dispatch Job", "result": "not-checked", "detail": f"{type(exc).__name__}: {exc}"})
    pods = json.loads(SESSION_PODS_FIXTURE.read_text(encoding="utf-8"))
    for i, pod in enumerate(pods if isinstance(pods, list) else [pods]):
        meta = pod.get("metadata") or {}
        label = f"session pod {meta.get('name') or meta.get('generateName') or i}"
        try:
            results.append(check_pod(label, pod, context, namespace))
        except Exception as exc:
            results.append({"object": label, "result": "not-checked", "detail": f"{type(exc).__name__}: {exc}"})
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--context", default=None, help="kubectl context (default: the current one)")
    parser.add_argument("--namespace", default="default", help="an existing namespace: the session pods', and the Job's fallback")
    parser.add_argument("--profiles-namespace", default=None, help="the namespace dispatch Jobs run in, tried first for the Job")
    parser.add_argument("--out", default=None, help="write the results as JSON here")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a finding")
    args = parser.parse_args(argv)
    results = run(args.context, args.namespace, args.profiles_namespace)
    findings = [r for r in results if r["result"] in ("mutated", "refused")]
    for r in results:
        if r["result"] == "mutated":
            print(f"AUTOPILOT DRY-RUN: {r['object']}: the cluster changed {', '.join(sorted(r['changed']))}, which its policy pins")
        elif r["result"] == "refused":
            print(f"AUTOPILOT DRY-RUN: {r['object']}: the cluster refused it: {r['detail']}")
        elif r["result"] == "not-checked":
            print(f"note: autopilot dry-run of {r['object']} not checked: {r['detail']}")
        for note in r.get("notes") or []:
            print(f"note: autopilot dry-run of {r['object']}: {note}; dry-run in {r.get('namespace', 'no namespace')} instead")
    print(f"autopilot dry-run: {len(results)} object(s), {len(findings)} finding(s)")
    if args.out:
        pathlib.Path(args.out).write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return 1 if findings and args.strict else 0


if __name__ == "__main__":
    sys.exit(main())
