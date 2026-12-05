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

The objects are the fixtures the operator's and dispatcher's tests hold equal
to what they render (`TestTheBuiltJobMatchesTheAdmissionFixture`,
`TestRenderedSessionPodsFixture` and their neighbours), so a change to a
template reaches this step on the same pull request. Each is created under a
fresh generated name in `--namespace`, as the namespace's default
ServiceAccount, since the fixture's own ServiceAccount isn't on this cluster:
the ServiceAccount is not a field compared here.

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
# A refusal by admission, as kubectl prints it: a webhook or an admission
# policy denied the object. Anything else is a note, including a bare
# "is forbidden", which is also how RBAC and a missing RuntimeClass read.
REFUSED_MARKERS = ("admission webhook", "denied the request", "ValidatingAdmissionPolicy", "violates PodSecurity")


def _scheduler(spec: dict[str, Any]) -> str:
    return spec.get("schedulerName") or DEFAULT_SCHEDULER


def _resources(spec: dict[str, Any]) -> list[Any]:
    return [c.get("resources") or {} for c in (spec.get("containers") or []) + (spec.get("initContainers") or [])]


def job_pinned(template: dict[str, Any]) -> dict[str, Any]:
    """The dispatcher Job policy's pinned fields of a Job's pod template."""
    spec = template.get("spec") or {}
    meta = template.get("metadata") or {}
    labels = {k: v for k, v in (meta.get("labels") or {}).items() if k not in JOB_CONTROLLER_LABELS}
    return {
        "affinity": spec.get("affinity"),
        "nodeSelector": spec.get("nodeSelector"),
        "tolerations": spec.get("tolerations"),
        "priorityClassName": spec.get("priorityClassName"),
        "priority": spec.get("priority"),
        "schedulerName": _scheduler(spec),
        "resources": _resources(spec),
        "annotations": meta.get("annotations") or {},
        "labels": labels,
    }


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


def dry_run(obj: dict[str, Any], context: str | None) -> tuple[dict[str, Any] | None, str]:
    """The object as the cluster's admission returned it, or None and kubectl's error."""
    argv = ["kubectl"] + (["--context", context] if context else []) + ["create", "--dry-run=server", "-o", "json", "-f", "-"]
    try:
        done = subprocess.run(
            argv, input=json.dumps(obj), capture_output=True, text=True, timeout=KUBECTL_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"kubectl did not run: {exc}"
    if done.returncode != 0:
        return None, (done.stderr.strip().splitlines() or [f"kubectl exited {done.returncode}"])[-1]
    try:
        return json.loads(done.stdout), ""
    except ValueError:
        return None, "kubectl printed no JSON"


def check(label: str, obj: dict[str, Any], pinned, context: str | None, namespace: str) -> dict[str, Any]:
    sent = _for_dry_run(obj, namespace)
    got, error = dry_run(sent, context)
    if got is None:
        refused = any(marker in error for marker in REFUSED_MARKERS)
        return {"object": label, "result": "refused" if refused else "not-checked", "detail": error}
    template = (lambda o: o["spec"]["template"]) if obj.get("kind") == "Job" else (lambda o: o)
    before, after = pinned(template(sent)), pinned(template(got))
    changed = {k: {"sent": before[k], "got": after[k]} for k in before if before[k] != after[k]}
    return {"object": label, "result": "mutated" if changed else "unchanged", "changed": changed}


def objects() -> list[tuple[str, dict[str, Any], Any]]:
    out: list[tuple[str, dict[str, Any], Any]] = [
        ("dispatch Job", json.loads(DISPATCH_JOB_FIXTURE.read_text(encoding="utf-8")), job_pinned)
    ]
    pods = json.loads(SESSION_PODS_FIXTURE.read_text(encoding="utf-8"))
    for i, pod in enumerate(pods if isinstance(pods, list) else [pods]):
        name = (pod.get("metadata") or {}).get("name") or (pod.get("metadata") or {}).get("generateName") or str(i)
        out.append((f"session pod {name}", pod, session_pinned))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--context", default=None, help="kubectl context (default: the current one)")
    parser.add_argument("--namespace", default="default", help="an existing namespace to dry-run in")
    parser.add_argument("--out", default=None, help="write the results as JSON here")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a finding")
    args = parser.parse_args(argv)
    results = [check(label, obj, pinned, args.context, args.namespace) for label, obj, pinned in objects()]
    findings = [r for r in results if r["result"] in ("mutated", "refused")]
    for r in results:
        if r["result"] == "mutated":
            print(f"AUTOPILOT DRY-RUN: {r['object']}: the cluster changed {', '.join(sorted(r['changed']))}, which its policy pins")
        elif r["result"] == "refused":
            print(f"AUTOPILOT DRY-RUN: {r['object']}: the cluster refused it: {r['detail']}")
        elif r["result"] == "not-checked":
            print(f"note: autopilot dry-run of {r['object']} not checked: {r['detail']}")
    print(f"autopilot dry-run: {len(results)} object(s), {len(findings)} finding(s)")
    if args.out:
        pathlib.Path(args.out).write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return 1 if findings and args.strict else 0


if __name__ == "__main__":
    sys.exit(main())
