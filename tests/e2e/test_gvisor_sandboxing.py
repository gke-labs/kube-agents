"""Live-cluster E2E tests verifying default gVisor kernel sandboxing.

REQUIRES A LIVE GKE CLUSTER (Autopilot or Standard with a gVisor node pool).
Zero cluster mutations: every check uses `kubectl get`, `kubectl exec` (reading
`/proc/version` and `dmesg`), or `kubectl create --dry-run=server`. Safe to run
against any live cluster (`rc`, `nightly`, staging, or a developer install).

What this suite verifies end-to-end against real pods and the real API server:

  1. The cluster serves the `gvisor` RuntimeClass, and the PlatformAgent CR
     sets `spec.harness.experimental.shellSandbox.runtimeClassName: gvisor`
     while leaving `spec.deployment.availability.runtimeClassName` empty so
     `<agent>-gateway` stays off gVisor's gofer mount.
  2. `<agent>-shell` runs with `spec.runtimeClassName: gvisor`, carries GKE's
     RuntimeClass-injected scheduling fields when the cluster's RuntimeClass
     declares them, and reports a gVisor user-space kernel from inside the
     running `shell` container.
  3. `<agent>-gateway` leaves `spec.runtimeClassName` unset and runs on the
     host Linux kernel (positive control: its `/proc/version` does not match
     gVisor and differs from `<agent>-shell`'s).
  4. `AgentProfile` Job templates (`DispatchJobTemplate`), warm-pool
     Deployments, and any running `AgentProfile` worker pods in
     `<namespace>-profiles` all specify `runtimeClassName: gvisor`, and
     running worker pods execute inside gVisor.
  5. `<agent>-a2a-gateway` carries `A2A_SESSION_RUNTIME_CLASS=gvisor`, and
     every running A2A session pod (warm pool or active conversation) runs
     under `gvisor` and reports a gVisor kernel inside its `worker` container
     (requiring at least one running session pod when `A2A_WARM_SESSIONS > 0`).
  6. The live `kube-agents-a2a-gateway-pod` ValidatingAdmissionPolicy fails
     closed and, verified via `kubectl create --dry-run=server` impersonating
     `<agent>-a2a-gateway`, admits a gVisor session pod after GKE's
     RuntimeClass mutating admission runs while denying `sandbox.gke.io/runtime`
     nodeSelector/toleration escapes.

Run directly:
    pytest tests/e2e/test_gvisor_sandboxing.py -v

Or via the declarative suite runner:
    ./scripts/release/execute_e2e_tests.sh --suite gvisor
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest

# Expected RuntimeClass for model-executing workloads; defaults to "gvisor".
EXPECTED_SANDBOX_RUNTIME_CLASS_ENV = "EXPECTED_SANDBOX_RUNTIME_CLASS"
ENABLE_GVISOR_ENV = "ENABLE_GVISOR"
FALSY_ENV_VALUES = frozenset({"false", "0", "no", "off"})
DEFAULT_SANDBOX_RUNTIME_CLASS = "gvisor"
KUBE_CONTEXT_ENV = "KUBE_CONTEXT"
WAIT_SECONDS_ENV = "GVISOR_E2E_WAIT_SECONDS"
DEFAULT_POD_WAIT_SECONDS = 180
POD_POLL_INTERVAL_SECONDS = 5

# GKE RuntimeClass scheduling label/taint key for gVisor node pools / Autopilot.
GVISOR_SCHEDULING_KEY = "sandbox.gke.io/runtime"
GVISOR_TOLERATION_OPERATOR = "Equal"
GVISOR_TOLERATION_EFFECT = "NoSchedule"

# Kubernetes resource names, labels, containers, and environment variables.
PLATFORM_AGENT_RESOURCE = "platformagents.kubeagents.x-k8s.io"
AGENT_PROFILE_RESOURCE = "agentprofiles.kubeagents.x-k8s.io"
DISPATCH_JOB_TEMPLATE_RESOURCE = "dispatchjobtemplates.kubeagents.x-k8s.io"
DISPATCH_JOB_INDEX_NAME = "kube-agents-dispatch-job-index"
GATEWAY_POD_POLICY_NAME = "kube-agents-a2a-gateway-pod"

PROFILE_NAMESPACE_SUFFIX = "-profiles"
SHELL_SANDBOX_COMPONENT_LABEL = "kubeagents.x-k8s.io/component=shell-sandbox"
A2A_SESSION_SELECTOR = "app.kubernetes.io/part-of=a2a-next,app.kubernetes.io/component=a2a-session"
AGENT_PROFILE_WORKER_SELECTOR = "kubeagents.x-k8s.io/a2a-component=agentprofile-worker"
OPERATOR_LABEL_SELECTOR = "app.kubernetes.io/name=kube-agents-operator"

GATEWAY_CONTAINER = "platform-agent"
SHELL_CONTAINER = "shell"
WORKER_CONTAINER = "worker"
A2A_GATEWAY_CONTAINER = "gateway"

A2A_GATEWAY_SUFFIX = "-a2a-gateway"
A2A_SESSION_SA_SUFFIX = "-a2a-session"
A2A_SESSION_RUNTIME_CLASS_ENV = "A2A_SESSION_RUNTIME_CLASS"
A2A_WARM_SESSIONS_ENV = "A2A_WARM_SESSIONS"
A2A_WORKER_IMAGE_ENV = "A2A_WORKER_IMAGE"
A2A_GATEWAY_POD_POLICY_ENV = "A2A_GATEWAY_POD_POLICY"

FALLBACK_PROBE_IMAGE = "busybox:1.36"
PROBE_POD_NAME = "e2e-gvisor-admission-probe"
PROBE_WORKER_UID = 1000
PROBE_CPU_REQUEST = "500m"
PROBE_MEMORY_REQUEST = "512Mi"
PROBE_SCRATCH_SIZE_LIMIT = "1Gi"
# An Autopilot-permitted standard Kubernetes label key so GKE's own Autopilot
# webhook does not preempt kube-agents-a2a-gateway-pod on the negative probe.
EXTRA_SELECTOR_KEY = "topology.kubernetes.io/zone"
EXTRA_SELECTOR_VALUE = "us-central1-a"

# gVisor sentry kernel signatures (third_party/gvisor/pkg/sentry/kernel/version/version.go
# and pkg/sentry/kernel/syslog.go).
GVISOR_PROC_VERSION_MARKER = "#1 SMP Sun Jan 10 15:06:54 PST 2016"
GVISOR_RELEASE_TOKEN = "-gvisor"
GVISOR_DMESG_MARKER = "Starting gVisor"
KERNEL_PROBE_SEPARATOR = "---GVISOR-E2E-DMESG---"
KERNEL_PROBE_CMD = (
    f"cat /proc/version; echo '{KERNEL_PROBE_SEPARATOR}'; "
    "dmesg 2>/dev/null | head -n 5 || true"
)

KUBECTL_TIMEOUT_SECONDS = 30
EXEC_TIMEOUT_SECONDS = 30
STATUS_PHASE_DEGRADED = "Degraded"
REASON_RUNTIME_CLASS_NOT_FOUND = "RuntimeClassNotFound"


def expected_runtime_class() -> str:
    """Returns the RuntimeClass asserted for model-executing workloads.

    Honors EXPECTED_SANDBOX_RUNTIME_CLASS when explicitly set (empty string
    opts out). Otherwise treats an explicit falsy ENABLE_GVISOR (e.g. from CI
    environments provisioned with --enable-gvisor=false) as empty, and defaults
    to "gvisor".
    """
    raw = os.environ.get(EXPECTED_SANDBOX_RUNTIME_CLASS_ENV)
    if raw is not None:
        return raw.strip()
    enable_gvisor = os.environ.get(ENABLE_GVISOR_ENV, "").strip().lower()
    if enable_gvisor in FALSY_ENV_VALUES:
        return ""
    return DEFAULT_SANDBOX_RUNTIME_CLASS


def _pod_wait_seconds() -> int:
    raw = os.environ.get(WAIT_SECONDS_ENV, "").strip()
    if not raw:
        return DEFAULT_POD_WAIT_SECONDS
    return max(0, int(raw))


def _kubectl_cmd(args: List[str], namespace: Optional[str] = None) -> List[str]:
    cmd = ["kubectl"]
    kube_context = os.environ.get(KUBE_CONTEXT_ENV, "").strip()
    if kube_context:
        cmd.extend(["--context", kube_context])
    if namespace:
        cmd.extend(["-n", namespace])
    cmd.extend(args)
    return cmd


def run_kubectl(
    args: List[str],
    *,
    namespace: Optional[str] = None,
    stdin_text: Optional[str] = None,
    timeout: int = KUBECTL_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Runs kubectl against the active (or KUBE_CONTEXT) cluster."""
    return subprocess.run(
        _kubectl_cmd(args, namespace=namespace),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def get_json(args: List[str], *, namespace: Optional[str] = None) -> Dict[str, Any]:
    """Runs `kubectl get ... -o json` and parses the JSON output."""
    result = run_kubectl([*args, "-o", "json"], namespace=namespace)
    if result.returncode != 0:
        pytest.fail(
            f"kubectl {' '.join(args)} failed (exit {result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        pytest.fail(f"kubectl {' '.join(args)} returned invalid JSON: {exc}")


def is_gvisor_kernel(proc_version: str, dmesg_head: str = "") -> bool:
    """Reports whether `/proc/version` and optional `dmesg` identify a gVisor sentry kernel."""
    version_line = proc_version.strip()
    if GVISOR_PROC_VERSION_MARKER in version_line:
        return True
    if GVISOR_RELEASE_TOKEN in version_line.lower():
        return True
    if GVISOR_DMESG_MARKER in dmesg_head:
        return True
    return False


def parse_kernel_probe_output(stdout: str) -> Tuple[str, str]:
    """Splits KERNEL_PROBE_CMD stdout into `(proc_version, dmesg_head)`."""
    if KERNEL_PROBE_SEPARATOR in stdout:
        proc_version, dmesg_head = stdout.split(KERNEL_PROBE_SEPARATOR, 1)
        return proc_version.strip(), dmesg_head.strip()
    return stdout.strip(), ""


def probe_container_kernel(namespace: str, pod_name: str, container: str) -> Tuple[str, str]:
    """Reads `/proc/version` and leading `dmesg` lines from a running container."""
    result = run_kubectl(
        ["exec", pod_name, "-c", container, "--", "sh", "-c", KERNEL_PROBE_CMD],
        namespace=namespace,
        timeout=EXEC_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        pytest.fail(
            f"kubectl exec into {namespace}/{pod_name} ({container}) failed "
            f"(exit {result.returncode}): {result.stderr.strip()}"
        )
    proc_version, dmesg_head = parse_kernel_probe_output(result.stdout)
    if not proc_version:
        pytest.fail(
            f"Empty /proc/version from {namespace}/{pod_name} ({container}); "
            "cannot verify kernel isolation."
        )
    return proc_version, dmesg_head


def runtime_class_declares_gke_scheduling(runtime_class_obj: Dict[str, Any], rc_name: str) -> bool:
    """Whether the cluster's RuntimeClass object injects GKE's sandbox.gke.io/runtime scheduling."""
    scheduling = runtime_class_obj.get("scheduling") or {}
    node_selector = scheduling.get("nodeSelector") or {}
    return node_selector.get(GVISOR_SCHEDULING_KEY) == rc_name


def pod_has_gke_gvisor_scheduling(pod: Dict[str, Any], rc_name: str) -> Tuple[bool, str]:
    """Checks GKE's RuntimeClass-injected nodeSelector and NoSchedule toleration on a Pod."""
    spec = pod.get("spec") or {}
    node_selector = spec.get("nodeSelector") or {}
    if node_selector.get(GVISOR_SCHEDULING_KEY) != rc_name:
        return (
            False,
            f"expected spec.nodeSelector[{GVISOR_SCHEDULING_KEY!r}] == {rc_name!r}, "
            f"got {node_selector!r}",
        )
    tolerations = spec.get("tolerations") or []
    matched_toleration = any(
        t.get("key") == GVISOR_SCHEDULING_KEY
        and t.get("operator", GVISOR_TOLERATION_OPERATOR) == GVISOR_TOLERATION_OPERATOR
        and t.get("value") == rc_name
        and t.get("effect") == GVISOR_TOLERATION_EFFECT
        for t in tolerations
    )
    if not matched_toleration:
        return (
            False,
            f"missing {GVISOR_SCHEDULING_KEY}={rc_name}:{GVISOR_TOLERATION_EFFECT} "
            f"Equal toleration in spec.tolerations={tolerations!r}",
        )
    return True, ""


def extract_env_map(container: Dict[str, Any]) -> Dict[str, str]:
    """Extracts literal env name->value pairs from a container spec."""
    return {
        entry["name"]: entry.get("value", "")
        for entry in container.get("env") or []
        if "name" in entry and "value" in entry
    }


def _find_platform_agent(namespace: str) -> Dict[str, Any]:
    doc = get_json(["get", PLATFORM_AGENT_RESOURCE], namespace=namespace)
    items = doc.get("items") or []
    if not items:
        pytest.fail(f"No PlatformAgent CR found in namespace {namespace!r}.")
    return items[0]


def find_container_by_name(containers: List[Dict[str, Any]], name: str) -> Optional[Dict[str, Any]]:
    """Returns the named container spec from a pod template container list."""
    for container in containers:
        if container.get("name") == name:
            return container
    return None


def _is_crd_missing_error(stderr: str) -> bool:
    lowered = stderr.lower()
    return "doesn't have a resource type" in lowered or "not found" in lowered


def _find_running_pods(
    namespace: str,
    *,
    label_selector: Optional[str] = None,
    container_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    args = ["get", "pods", "--field-selector=status.phase=Running"]
    if label_selector:
        args.extend(["-l", label_selector])
    items = get_json(args, namespace=namespace).get("items") or []
    active = [
        pod for pod in items if not (pod.get("metadata") or {}).get("deletionTimestamp")
    ]
    if not container_name:
        return active
    matched: List[Dict[str, Any]] = []
    for pod in active:
        spec = pod.get("spec") or {}
        names = [
            c.get("name")
            for c in (spec.get("initContainers") or []) + (spec.get("containers") or [])
        ]
        if container_name in names:
            matched.append(pod)
    return matched


def _wait_for_running_pods(
    namespace: str,
    *,
    label_selector: Optional[str] = None,
    container_name: Optional[str] = None,
    timeout_seconds: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Polls until at least one non-terminating Running pod matches or timeout elapses."""
    budget = _pod_wait_seconds() if timeout_seconds is None else timeout_seconds
    deadline = time.monotonic() + budget
    while True:
        pods = _find_running_pods(
            namespace, label_selector=label_selector, container_name=container_name
        )
        if pods or time.monotonic() >= deadline:
            return pods
        remaining = deadline - time.monotonic()
        time.sleep(min(POD_POLL_INTERVAL_SECONDS, max(0.0, remaining)))


def build_session_admission_probe_pod(
    namespace: str,
    agent_name: str,
    worker_image: str,
    *,
    runtime_class: Optional[str] = None,
    node_selector: Optional[Dict[str, str]] = None,
    tolerations: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Builds a minimal Pod matching kube-agents-a2a-gateway-pod for dry-run admission tests."""
    spec: Dict[str, Any] = {
        "restartPolicy": "Never",
        "serviceAccountName": f"{agent_name}{A2A_SESSION_SA_SUFFIX}",
        "automountServiceAccountToken": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": PROBE_WORKER_UID,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": WORKER_CONTAINER,
                "image": worker_image,
                "resources": {
                    "requests": {"cpu": PROBE_CPU_REQUEST, "memory": PROBE_MEMORY_REQUEST},
                    "limits": {"cpu": PROBE_CPU_REQUEST, "memory": PROBE_MEMORY_REQUEST},
                },
                "volumeMounts": [{"name": "scratch", "mountPath": "/scratch"}],
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "capabilities": {"drop": ["ALL"]},
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
            }
        ],
        "volumes": [
            {"name": "scratch", "emptyDir": {"sizeLimit": PROBE_SCRATCH_SIZE_LIMIT}}
        ],
    }
    if runtime_class:
        spec["runtimeClassName"] = runtime_class
    if node_selector is not None:
        spec["nodeSelector"] = node_selector
    if tolerations is not None:
        spec["tolerations"] = tolerations
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": PROBE_POD_NAME,
            "namespace": namespace,
            "labels": {
                "app.kubernetes.io/part-of": "a2a-next",
                "app.kubernetes.io/component": "a2a-session",
            },
        },
        "spec": spec,
    }


def _require_expected_gvisor() -> str:
    rc = expected_runtime_class()
    if not rc:
        pytest.skip(
            f"{EXPECTED_SANDBOX_RUNTIME_CLASS_ENV} is empty; "
            "skipping gVisor sandboxing assertions on an explicitly unsandboxed cluster."
        )
    return rc


def test_gvisor_runtime_class_exists_and_cr_targets_model_workloads(agent_namespace: str) -> None:
    """PlatformAgent CR sandboxes model-executing workloads under gVisor, not <agent>-gateway."""
    want_rc = _require_expected_gvisor()

    rc_obj = get_json(["get", "runtimeclass", want_rc])
    assert rc_obj.get("metadata", {}).get("name") == want_rc

    agent = _find_platform_agent(agent_namespace)
    agent_name = agent["metadata"]["name"]
    spec = agent.get("spec") or {}
    sandbox_rc = (
        spec.get("harness", {})
        .get("experimental", {})
        .get("shellSandbox", {})
        .get("runtimeClassName")
    )
    assert sandbox_rc == want_rc, (
        f"PlatformAgent {agent_namespace}/{agent_name} has "
        f"spec.harness.experimental.shellSandbox.runtimeClassName={sandbox_rc!r}, "
        f"want {want_rc!r}"
    )

    availability_rc = (
        spec.get("deployment", {}).get("availability", {}).get("runtimeClassName") or ""
    )
    assert availability_rc == "", (
        f"PlatformAgent {agent_namespace}/{agent_name} sets "
        f"spec.deployment.availability.runtimeClassName={availability_rc!r}; "
        "<agent>-gateway must stay off gVisor by default so SQLite does not run on gofer"
    )

    status = agent.get("status") or {}
    phase = status.get("phase")
    conditions = status.get("conditions") or []
    rc_not_found = [
        c for c in conditions if c.get("reason") == REASON_RUNTIME_CLASS_NOT_FOUND
    ]
    assert not rc_not_found, (
        f"PlatformAgent {agent_name} reports {REASON_RUNTIME_CLASS_NOT_FOUND}: {rc_not_found}"
    )
    assert phase != STATUS_PHASE_DEGRADED, (
        f"PlatformAgent {agent_name} is {STATUS_PHASE_DEGRADED}: conditions={conditions}"
    )


def test_shell_sandbox_pod_runs_inside_gvisor_kernel(agent_namespace: str) -> None:
    """<agent>-shell runs with runtimeClassName: gvisor and reports a gVisor sentry kernel."""
    want_rc = _require_expected_gvisor()
    rc_obj = get_json(["get", "runtimeclass", want_rc])
    check_gke_scheduling = runtime_class_declares_gke_scheduling(rc_obj, want_rc)

    pods = _wait_for_running_pods(
        agent_namespace,
        label_selector=SHELL_SANDBOX_COMPONENT_LABEL,
        container_name=SHELL_CONTAINER,
    )
    if not pods:
        pods = _find_running_pods(agent_namespace, container_name=SHELL_CONTAINER)
    assert pods, f"No running shell sandbox pod ({SHELL_CONTAINER}) found in {agent_namespace}"

    for pod in pods:
        pod_name = pod["metadata"]["name"]
        pod_rc = (pod.get("spec") or {}).get("runtimeClassName")
        assert pod_rc == want_rc, (
            f"Shell sandbox pod {pod_name} has spec.runtimeClassName={pod_rc!r}, want {want_rc!r}"
        )
        if check_gke_scheduling:
            ok, detail = pod_has_gke_gvisor_scheduling(pod, want_rc)
            assert ok, f"Shell sandbox pod {pod_name} missing GKE gVisor scheduling: {detail}"

        proc_version, dmesg_head = probe_container_kernel(agent_namespace, pod_name, SHELL_CONTAINER)
        assert is_gvisor_kernel(proc_version, dmesg_head), (
            f"Shell sandbox pod {pod_name} ({SHELL_CONTAINER}) is NOT running under a gVisor "
            f"kernel: /proc/version={proc_version!r}, dmesg={dmesg_head!r}"
        )


def test_gateway_pod_runs_on_host_kernel_not_gvisor(agent_namespace: str) -> None:
    """<agent>-gateway stays on the host kernel (and acts as positive control for kernel detection)."""
    _require_expected_gvisor()

    gateway_pods = _find_running_pods(agent_namespace, container_name=GATEWAY_CONTAINER)
    assert gateway_pods, f"No running gateway pod ({GATEWAY_CONTAINER}) found in {agent_namespace}"

    shell_pods = _find_running_pods(agent_namespace, container_name=SHELL_CONTAINER)
    assert shell_pods, f"No running shell sandbox pod ({SHELL_CONTAINER}) found in {agent_namespace}"
    shell_version, _ = probe_container_kernel(
        agent_namespace, shell_pods[0]["metadata"]["name"], SHELL_CONTAINER
    )

    for pod in gateway_pods:
        pod_name = pod["metadata"]["name"]
        pod_rc = (pod.get("spec") or {}).get("runtimeClassName") or ""
        assert pod_rc == "", (
            f"Gateway pod {pod_name} has spec.runtimeClassName={pod_rc!r}, "
            "want unset/empty by default"
        )
        proc_version, dmesg_head = probe_container_kernel(
            agent_namespace, pod_name, GATEWAY_CONTAINER
        )
        assert not is_gvisor_kernel(proc_version, dmesg_head), (
            f"Gateway pod {pod_name} ({GATEWAY_CONTAINER}) unexpectedly reports a gVisor kernel: "
            f"/proc/version={proc_version!r}"
        )
        assert proc_version != shell_version, (
            f"Gateway pod {pod_name} and shell sandbox report identical /proc/version "
            f"{proc_version!r}; kernel separation is not in effect"
        )


def test_agent_profile_workloads_and_job_templates_use_gvisor(agent_namespace: str) -> None:
    """AgentProfile Job templates, warm pools, and running worker pods use gVisor."""
    want_rc = _require_expected_gvisor()
    profile_ns = f"{agent_namespace}{PROFILE_NAMESPACE_SUFFIX}"

    profiles_res = run_kubectl(["get", AGENT_PROFILE_RESOURCE, "-o", "json"], namespace=agent_namespace)
    if profiles_res.returncode != 0:
        if _is_crd_missing_error(profiles_res.stderr):
            pytest.skip(f"AgentProfile CRD unavailable in {agent_namespace}: {profiles_res.stderr.strip()}")
        pytest.fail(
            f"kubectl get {AGENT_PROFILE_RESOURCE} in {agent_namespace} failed "
            f"(exit {profiles_res.returncode}): {profiles_res.stderr.strip()}"
        )
    profiles = json.loads(profiles_res.stdout or "{}").get("items") or []
    if not profiles:
        pytest.skip(f"No AgentProfile resources present in namespace {agent_namespace}.")

    ns_res = run_kubectl(["get", "namespace", profile_ns, "-o", "json"])
    if ns_res.returncode != 0:
        pytest.fail(
            f"Found {len(profiles)} AgentProfile(s) in {agent_namespace}, "
            f"but profile namespace {profile_ns!r} does not exist: {ns_res.stderr.strip()}"
        )

    checked_any = False

    # 1. Operator-rendered DispatchJobTemplates admitted by kube-agents-a2a-dispatcher-job.
    djt_res = run_kubectl(
        ["get", DISPATCH_JOB_TEMPLATE_RESOURCE, "-o", "json"], namespace=profile_ns
    )
    if djt_res.returncode != 0 and not _is_crd_missing_error(djt_res.stderr):
        pytest.fail(
            f"kubectl get {DISPATCH_JOB_TEMPLATE_RESOURCE} in {profile_ns} failed "
            f"(exit {djt_res.returncode}): {djt_res.stderr.strip()}"
        )
    if djt_res.returncode == 0:
        for item in json.loads(djt_res.stdout or "{}").get("items") or []:
            name = item.get("metadata", {}).get("name", "")
            if name == DISPATCH_JOB_INDEX_NAME:
                continue
            checked_any = True
            tpl_rc = (
                item.get("spec", {}).get("template", {}).get("spec", {}).get("runtimeClassName")
            )
            assert tpl_rc == want_rc, (
                f"DispatchJobTemplate {profile_ns}/{name} has "
                f"spec.template.spec.runtimeClassName={tpl_rc!r}, want {want_rc!r}"
            )

    # 2. Warm-pool Deployments in the profile namespace.
    deployments = get_json(
        ["get", "deployments", "-l", AGENT_PROFILE_WORKER_SELECTOR], namespace=profile_ns
    ).get("items") or []
    for dep in deployments:
        checked_any = True
        dep_name = dep["metadata"]["name"]
        dep_rc = dep.get("spec", {}).get("template", {}).get("spec", {}).get("runtimeClassName")
        assert dep_rc == want_rc, (
            f"AgentProfile pool Deployment {profile_ns}/{dep_name} has "
            f"spec.template.spec.runtimeClassName={dep_rc!r}, want {want_rc!r}"
        )

    # 3. Running worker pods (warm-pool or Job pods): verify spec AND live gVisor kernel.
    worker_pods = _find_running_pods(
        profile_ns,
        label_selector=AGENT_PROFILE_WORKER_SELECTOR,
        container_name=WORKER_CONTAINER,
    )
    for pod in worker_pods:
        checked_any = True
        pod_name = pod["metadata"]["name"]
        pod_rc = (pod.get("spec") or {}).get("runtimeClassName")
        assert pod_rc == want_rc, (
            f"AgentProfile worker pod {profile_ns}/{pod_name} has "
            f"spec.runtimeClassName={pod_rc!r}, want {want_rc!r}"
        )
        proc_version, dmesg_head = probe_container_kernel(profile_ns, pod_name, WORKER_CONTAINER)
        assert is_gvisor_kernel(proc_version, dmesg_head), (
            f"AgentProfile worker pod {profile_ns}/{pod_name} is NOT running inside gVisor: "
            f"/proc/version={proc_version!r}, dmesg={dmesg_head!r}"
        )

    assert checked_any, (
        f"Found {len(profiles)} AgentProfile(s) in {agent_namespace}, "
        f"but no DispatchJobTemplate, warm-pool Deployment, or worker pod in {profile_ns}."
    )


def test_a2a_gateway_env_and_live_session_pods_use_gvisor(agent_namespace: str) -> None:
    """<agent>-a2a-gateway configures A2A_SESSION_RUNTIME_CLASS=gvisor and session pods run in gVisor."""
    want_rc = _require_expected_gvisor()
    rc_obj = get_json(["get", "runtimeclass", want_rc])
    check_gke_scheduling = runtime_class_declares_gke_scheduling(rc_obj, want_rc)

    agent = _find_platform_agent(agent_namespace)
    agent_name = agent["metadata"]["name"]
    gw_dep_name = f"{agent_name}{A2A_GATEWAY_SUFFIX}"

    dep_res = run_kubectl(["get", "deployment", gw_dep_name, "-o", "json"], namespace=agent_namespace)
    if dep_res.returncode != 0:
        pytest.fail(
            f"A2A gateway Deployment {agent_namespace}/{gw_dep_name} not found: "
            f"{dep_res.stderr.strip()}"
        )
    dep = json.loads(dep_res.stdout)
    containers = dep.get("spec", {}).get("template", {}).get("spec", {}).get("containers") or []
    gw_container = find_container_by_name(containers, A2A_GATEWAY_CONTAINER)
    assert gw_container is not None, (
        f"Deployment {gw_dep_name} has no {A2A_GATEWAY_CONTAINER!r} container "
        f"(found {[c.get('name') for c in containers]})"
    )
    env_map = extract_env_map(gw_container)
    got_env = env_map.get(A2A_SESSION_RUNTIME_CLASS_ENV)
    assert got_env == want_rc, (
        f"Deployment {agent_namespace}/{gw_dep_name} has "
        f"{A2A_SESSION_RUNTIME_CLASS_ENV}={got_env!r}, want {want_rc!r}"
    )

    warm_sessions_raw = env_map.get(A2A_WARM_SESSIONS_ENV, "0").strip()
    warm_sessions = int(warm_sessions_raw) if warm_sessions_raw.isdigit() else 0
    if warm_sessions > 0:
        session_pods = _wait_for_running_pods(
            agent_namespace,
            label_selector=A2A_SESSION_SELECTOR,
            container_name=WORKER_CONTAINER,
        )
        assert session_pods, (
            f"{gw_dep_name} sets {A2A_WARM_SESSIONS_ENV}={warm_sessions}, "
            f"so at least one running A2A session pod ({A2A_SESSION_SELECTOR}) must exist "
            f"in {agent_namespace}; none became Running within {_pod_wait_seconds()}s."
        )
    else:
        session_pods = _find_running_pods(
            agent_namespace,
            label_selector=A2A_SESSION_SELECTOR,
            container_name=WORKER_CONTAINER,
        )

    for pod in session_pods:
        pod_name = pod["metadata"]["name"]
        pod_rc = (pod.get("spec") or {}).get("runtimeClassName")
        assert pod_rc == want_rc, (
            f"A2A session pod {pod_name} has spec.runtimeClassName={pod_rc!r}, want {want_rc!r}"
        )
        if check_gke_scheduling:
            ok, detail = pod_has_gke_gvisor_scheduling(pod, want_rc)
            assert ok, f"A2A session pod {pod_name} missing GKE gVisor scheduling: {detail}"
        proc_version, dmesg_head = probe_container_kernel(
            agent_namespace, pod_name, WORKER_CONTAINER
        )
        assert is_gvisor_kernel(proc_version, dmesg_head), (
            f"A2A session pod {pod_name} ({WORKER_CONTAINER}) is NOT running inside gVisor: "
            f"/proc/version={proc_version!r}, dmesg={dmesg_head!r}"
        )


def _operator_expects_gateway_pod_policy(namespace: str) -> bool:
    res = run_kubectl(
        ["get", "deployments", "-l", OPERATOR_LABEL_SELECTOR, "-o", "json"],
        namespace=namespace,
    )
    if res.returncode != 0:
        return False
    for dep in json.loads(res.stdout or "{}").get("items") or []:
        for container in dep.get("spec", {}).get("template", {}).get("spec", {}).get("containers") or []:
            if extract_env_map(container).get(A2A_GATEWAY_POD_POLICY_ENV) == "true":
                return True
    return False


def test_a2a_gateway_pod_admission_policy_admits_gvisor_and_blocks_escapes(
    agent_namespace: str,
) -> None:
    """Live ValidatingAdmissionPolicy admits gVisor session pods and blocks scheduling escapes."""
    want_rc = _require_expected_gvisor()
    rc_obj = get_json(["get", "runtimeclass", want_rc])
    check_gke_scheduling = runtime_class_declares_gke_scheduling(rc_obj, want_rc)

    vap_res = run_kubectl(["get", "validatingadmissionpolicy", GATEWAY_POD_POLICY_NAME, "-o", "json"])
    if vap_res.returncode != 0:
        if _operator_expects_gateway_pod_policy(agent_namespace):
            pytest.fail(
                f"Operator sets {A2A_GATEWAY_POD_POLICY_ENV}=true, "
                f"but ValidatingAdmissionPolicy {GATEWAY_POD_POLICY_NAME!r} is missing: "
                f"{vap_res.stderr.strip()}"
            )
        pytest.skip(
            f"ValidatingAdmissionPolicy {GATEWAY_POD_POLICY_NAME!r} not installed on this cluster."
        )

    vap = json.loads(vap_res.stdout)
    spec = vap.get("spec") or {}
    assert spec.get("failurePolicy") == "Fail", (
        f"ValidatingAdmissionPolicy {GATEWAY_POD_POLICY_NAME} must fail closed "
        f"(got failurePolicy={spec.get('failurePolicy')!r})"
    )
    variables = {v["name"]: v["expression"] for v in spec.get("variables") or []}
    assert "isGvisor" in variables, (
        f"Live {GATEWAY_POD_POLICY_NAME} lacks variables.isGvisor — policy is stale and will "
        "reject gVisor session pods"
    )

    agent = _find_platform_agent(agent_namespace)
    agent_name = agent["metadata"]["name"]
    gw_sa = f"system:serviceaccount:{agent_namespace}:{agent_name}{A2A_GATEWAY_SUFFIX}"

    can_impersonate = run_kubectl(
        ["auth", "can-i", "impersonate", f"serviceaccounts/{agent_name}{A2A_GATEWAY_SUFFIX}"],
        namespace=agent_namespace,
    )
    if can_impersonate.returncode != 0 or can_impersonate.stdout.strip() != "yes":
        pytest.skip(
            f"Current kubeconfig identity cannot impersonate {gw_sa}; "
            "live ValidatingAdmissionPolicy spec was verified, dry-run probes skipped."
        )

    worker_image = FALLBACK_PROBE_IMAGE
    gw_dep_res = run_kubectl(
        ["get", "deployment", f"{agent_name}{A2A_GATEWAY_SUFFIX}", "-o", "json"],
        namespace=agent_namespace,
    )
    if gw_dep_res.returncode == 0:
        containers = (
            json.loads(gw_dep_res.stdout)
            .get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("containers")
            or []
        )
        gw_container = find_container_by_name(containers, A2A_GATEWAY_CONTAINER)
        if gw_container is not None:
            worker_image = extract_env_map(gw_container).get(A2A_WORKER_IMAGE_ENV) or worker_image

    # Positive probe: compliant gVisor session pod is admitted after RuntimeClass mutation.
    good_pod = build_session_admission_probe_pod(
        agent_namespace, agent_name, worker_image, runtime_class=want_rc
    )
    admit_res = run_kubectl(
        ["create", "--dry-run=server", "-o", "json", f"--as={gw_sa}", "-f", "-"],
        namespace=agent_namespace,
        stdin_text=json.dumps(good_pod),
    )
    assert admit_res.returncode == 0, (
        f"Compliant gVisor session pod was rejected by live admission as {gw_sa}: "
        f"{admit_res.stderr.strip()}"
    )
    admitted_pod = json.loads(admit_res.stdout)
    assert (admitted_pod.get("spec") or {}).get("runtimeClassName") == want_rc
    if check_gke_scheduling:
        ok, detail = pod_has_gke_gvisor_scheduling(admitted_pod, want_rc)
        assert ok, f"Dry-run admitted gVisor pod missing GKE scheduling injection: {detail}"

    # Negative probes: scheduling escapes must be denied fail-closed by our VAP.
    escape_cases = [
        (
            "gvisor nodeSelector without runtimeClassName",
            build_session_admission_probe_pod(
                agent_namespace,
                agent_name,
                worker_image,
                node_selector={GVISOR_SCHEDULING_KEY: want_rc},
            ),
        ),
        (
            "extra nodeSelector beside runtimeClassName: gvisor",
            build_session_admission_probe_pod(
                agent_namespace,
                agent_name,
                worker_image,
                runtime_class=want_rc,
                node_selector={EXTRA_SELECTOR_KEY: EXTRA_SELECTOR_VALUE},
            ),
        ),
        (
            "gvisor toleration without runtimeClassName",
            build_session_admission_probe_pod(
                agent_namespace,
                agent_name,
                worker_image,
                tolerations=[
                    {
                        "key": GVISOR_SCHEDULING_KEY,
                        "operator": GVISOR_TOLERATION_OPERATOR,
                        "value": want_rc,
                        "effect": GVISOR_TOLERATION_EFFECT,
                    }
                ],
            ),
        ),
    ]
    for case_name, bad_pod in escape_cases:
        deny_res = run_kubectl(
            ["create", "--dry-run=server", "-o", "json", f"--as={gw_sa}", "-f", "-"],
            namespace=agent_namespace,
            stdin_text=json.dumps(bad_pod),
        )
        assert deny_res.returncode != 0, (
            f"Escape case {case_name!r} was unexpectedly ADMITTED by live {GATEWAY_POD_POLICY_NAME}"
        )
        assert GATEWAY_POD_POLICY_NAME in deny_res.stderr, (
            f"Escape case {case_name!r} was not denied by {GATEWAY_POD_POLICY_NAME} "
            f"(an unrelated RBAC or platform webhook may have masked the policy): "
            f"{deny_res.stderr.strip()}"
        )
