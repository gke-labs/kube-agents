"""Offline unit tests for tests/e2e/test_gvisor_sandboxing.py.

Runs on every PR under `make test-python` with no live cluster. Drives the
live-cluster gVisor E2E test functions against stubbed `kubectl` responses to
pin both happy-path assertions and Issue #7417 regression detection.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import types
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_GVISOR_E2E_FILE = _REPO_ROOT / "tests" / "e2e" / "test_gvisor_sandboxing.py"
_MODULE_NAME = "e2e_gvisor_sandboxing_test"
_TEST_NAMESPACE = "kubeagents-system"
_TEST_PROFILE_NAMESPACE = "kubeagents-system-profiles"
_TEST_AGENT_NAME = "platform-agent"
_TEST_WORKER_IMAGE = "ghcr.io/gke-labs/kube-agents/a2a-worker:test"
_GVISOR_OLD_PROC_VERSION = (
    "Linux version 4.4.0 #1 SMP Sun Jan 10 15:06:54 PST 2016"
)
_GVISOR_NEW_PROC_VERSION = (
    "Linux version 4.19.0-gvisor #1 SMP Sun Jan 10 15:06:54 PST 2016"
)
_HOST_COS_PROC_VERSION = (
    "Linux version 6.6.72+ (builder@cos) #1 SMP PREEMPT_DYNAMIC Thu Feb 6 00:00:00 UTC 2026"
)


class _Skipped(Exception):
    pass


class _Failed(Exception):
    pass


def _raise(exc_type):
    def raiser(reason: str = "") -> None:
        raise exc_type(reason)

    return raiser


def _load_e2e_module():
    stub = types.ModuleType("pytest")
    stub.fixture = lambda *a, **k: (lambda f: f)
    stub.skip = _raise(_Skipped)
    stub.fail = _raise(_Failed)
    with mock.patch.dict(sys.modules, {"pytest": stub}):
        spec = importlib.util.spec_from_file_location(_MODULE_NAME, _GVISOR_E2E_FILE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


MOD = _load_e2e_module()


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["kubectl"], returncode=returncode, stdout=stdout, stderr=stderr)


def _gke_gvisor_runtime_class() -> Dict[str, Any]:
    return {
        "apiVersion": "node.k8s.io/v1",
        "kind": "RuntimeClass",
        "metadata": {"name": "gvisor"},
        "handler": "runsc",
        "scheduling": {
            "nodeSelector": {"sandbox.gke.io/runtime": "gvisor"},
            "tolerations": [
                {
                    "key": "sandbox.gke.io/runtime",
                    "operator": "Equal",
                    "value": "gvisor",
                    "effect": "NoSchedule",
                }
            ],
        },
    }


def _pod(
    name: str,
    container: str,
    *,
    runtime_class: Optional[str] = None,
    with_gke_scheduling: bool = False,
) -> Dict[str, Any]:
    spec: Dict[str, Any] = {"containers": [{"name": container, "image": "img"}]}
    if runtime_class is not None:
        spec["runtimeClassName"] = runtime_class
    if with_gke_scheduling:
        spec["nodeSelector"] = {"sandbox.gke.io/runtime": "gvisor"}
        spec["tolerations"] = [
            {
                "key": "sandbox.gke.io/runtime",
                "operator": "Equal",
                "value": "gvisor",
                "effect": "NoSchedule",
            }
        ]
    return {"metadata": {"name": name}, "spec": spec}


class KernelDetectionTest(unittest.TestCase):
    def test_detects_legacy_and_current_gvisor_proc_version(self) -> None:
        self.assertTrue(MOD.is_gvisor_kernel(_GVISOR_OLD_PROC_VERSION))
        self.assertTrue(MOD.is_gvisor_kernel(_GVISOR_NEW_PROC_VERSION))
        self.assertTrue(MOD.is_gvisor_kernel("Linux version 5.15.0-gvisor #1 SMP"))
        self.assertTrue(MOD.is_gvisor_kernel("Linux version 5.15.0", "[ 0.000000] Starting gVisor..."))

    def test_rejects_host_cos_kernel(self) -> None:
        self.assertFalse(MOD.is_gvisor_kernel(_HOST_COS_PROC_VERSION))
        self.assertFalse(MOD.is_gvisor_kernel(_HOST_COS_PROC_VERSION, "dmesg: Operation not permitted"))

    def test_parses_combined_kernel_probe_output(self) -> None:
        raw = f"{_GVISOR_NEW_PROC_VERSION}\n{MOD.KERNEL_PROBE_SEPARATOR}\n[    0.000000] Starting gVisor...\n"
        proc_ver, dmesg = MOD.parse_kernel_probe_output(raw)
        self.assertEqual(proc_ver, _GVISOR_NEW_PROC_VERSION)
        self.assertIn("Starting gVisor", dmesg)


class PlatformAgentCRCheckTest(unittest.TestCase):
    def test_passes_when_shell_sandbox_is_gvisor_and_gateway_is_empty(self) -> None:
        cr_list = {
            "items": [
                {
                    "metadata": {"name": _TEST_AGENT_NAME},
                    "spec": {
                        "harness": {"experimental": {"shellSandbox": {"runtimeClassName": "gvisor"}}},
                    },
                    "status": {"phase": "Ready", "conditions": []},
                }
            ]
        }

        def fake_kubectl(args: List[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            if args[:2] == ["get", "runtimeclass"]:
                return _completed(json.dumps(_gke_gvisor_runtime_class()))
            if args[:2] == ["get", MOD.PLATFORM_AGENT_RESOURCE]:
                return _completed(json.dumps(cr_list))
            raise AssertionError(f"unexpected kubectl args: {args}")

        with mock.patch.object(MOD, "run_kubectl", side_effect=fake_kubectl):
            MOD.test_gvisor_runtime_class_exists_and_cr_targets_model_workloads(_TEST_NAMESPACE)

    def test_fails_on_legacy_gateway_only_gvisor_bug(self) -> None:
        """Catches the exact Issue #7417 misconfiguration: gVisor on availability, unset on shellSandbox."""
        cr_list = {
            "items": [
                {
                    "metadata": {"name": _TEST_AGENT_NAME},
                    "spec": {
                        "deployment": {"availability": {"runtimeClassName": "gvisor"}},
                    },
                    "status": {"phase": "Ready", "conditions": []},
                }
            ]
        }

        def fake_kubectl(args: List[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            if args[:2] == ["get", "runtimeclass"]:
                return _completed(json.dumps(_gke_gvisor_runtime_class()))
            if args[:2] == ["get", MOD.PLATFORM_AGENT_RESOURCE]:
                return _completed(json.dumps(cr_list))
            raise AssertionError(f"unexpected kubectl args: {args}")

        with mock.patch.object(MOD, "run_kubectl", side_effect=fake_kubectl):
            with self.assertRaises(AssertionError) as ctx:
                MOD.test_gvisor_runtime_class_exists_and_cr_targets_model_workloads(_TEST_NAMESPACE)
            self.assertIn("shellSandbox.runtimeClassName", str(ctx.exception))


class ShellAndGatewayKernelCheckTest(unittest.TestCase):
    def test_shell_sandbox_and_gateway_kernel_separation_passes(self) -> None:
        shell_pod = _pod("platform-agent-shell-0", "shell", runtime_class="gvisor", with_gke_scheduling=True)
        gw_pod = _pod("platform-agent-gateway-abc", "platform-agent")

        def fake_kubectl(args: List[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            if args[:2] == ["get", "runtimeclass"]:
                return _completed(json.dumps(_gke_gvisor_runtime_class()))
            if args[:2] == ["get", "pods"]:
                return _completed(json.dumps({"items": [shell_pod, gw_pod]}))
            if args[0] == "exec" and args[1] == "platform-agent-shell-0":
                return _completed(f"{_GVISOR_NEW_PROC_VERSION}\n{MOD.KERNEL_PROBE_SEPARATOR}\nStarting gVisor...")
            if args[0] == "exec" and args[1] == "platform-agent-gateway-abc":
                return _completed(f"{_HOST_COS_PROC_VERSION}\n{MOD.KERNEL_PROBE_SEPARATOR}\n")
            raise AssertionError(f"unexpected kubectl args: {args}")

        with mock.patch.object(MOD, "run_kubectl", side_effect=fake_kubectl):
            MOD.test_shell_sandbox_pod_runs_inside_gvisor_kernel(_TEST_NAMESPACE)
            MOD.test_gateway_pod_runs_on_host_kernel_not_gvisor(_TEST_NAMESPACE)

    def test_shell_sandbox_fails_when_running_on_host_kernel(self) -> None:
        shell_pod = _pod("platform-agent-shell-0", "shell", runtime_class="gvisor", with_gke_scheduling=True)

        def fake_kubectl(args: List[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            if args[:2] == ["get", "runtimeclass"]:
                return _completed(json.dumps(_gke_gvisor_runtime_class()))
            if args[:2] == ["get", "pods"]:
                return _completed(json.dumps({"items": [shell_pod]}))
            if args[0] == "exec":
                return _completed(f"{_HOST_COS_PROC_VERSION}\n{MOD.KERNEL_PROBE_SEPARATOR}\n")
            raise AssertionError(f"unexpected kubectl args: {args}")

        with mock.patch.object(MOD, "run_kubectl", side_effect=fake_kubectl):
            with self.assertRaises(AssertionError) as ctx:
                MOD.test_shell_sandbox_pod_runs_inside_gvisor_kernel(_TEST_NAMESPACE)
            self.assertIn("NOT running under a gVisor kernel", str(ctx.exception))


class AgentProfileAndA2ASessionCheckTest(unittest.TestCase):
    def test_agent_profile_templates_pools_and_pods_verified(self) -> None:
        worker_pod = _pod("cluster-worker-0", "worker", runtime_class="gvisor", with_gke_scheduling=True)
        djts = {
            "items": [
                {"metadata": {"name": MOD.DISPATCH_JOB_INDEX_NAME}, "spec": {}},
                {
                    "metadata": {"name": "profile-cluster"},
                    "spec": {"template": {"spec": {"runtimeClassName": "gvisor"}}},
                },
            ]
        }
        deps = {
            "items": [
                {
                    "metadata": {"name": "pool-cluster"},
                    "spec": {"template": {"spec": {"runtimeClassName": "gvisor"}}},
                }
            ]
        }

        def fake_kubectl(args: List[str], namespace: Optional[str] = None, **_kwargs):
            if args[:2] == ["get", MOD.AGENT_PROFILE_RESOURCE]:
                return _completed(json.dumps({"items": [{"metadata": {"name": "cluster"}}]}))
            if args[:2] == ["get", "namespace"]:
                return _completed(json.dumps({"metadata": {"name": _TEST_PROFILE_NAMESPACE}}))
            if args[:2] == ["get", MOD.DISPATCH_JOB_TEMPLATE_RESOURCE] and namespace == _TEST_PROFILE_NAMESPACE:
                return _completed(json.dumps(djts))
            if args[:2] == ["get", "deployments"] and namespace == _TEST_PROFILE_NAMESPACE:
                self.assertIn("-l", args)
                self.assertEqual(args[args.index("-l") + 1], "kubeagents.x-k8s.io/a2a-component=agentprofile-worker")
                return _completed(json.dumps(deps))
            if args[:2] == ["get", "pods"] and namespace == _TEST_PROFILE_NAMESPACE:
                self.assertIn("-l", args)
                self.assertEqual(args[args.index("-l") + 1], "kubeagents.x-k8s.io/a2a-component=agentprofile-worker")
                return _completed(json.dumps({"items": [worker_pod]}))
            if args[0] == "exec" and namespace == _TEST_PROFILE_NAMESPACE:
                return _completed(f"{_GVISOR_NEW_PROC_VERSION}\n{MOD.KERNEL_PROBE_SEPARATOR}\n")
            raise AssertionError(f"unexpected kubectl args={args} ns={namespace}")

        with mock.patch.object(MOD, "run_kubectl", side_effect=fake_kubectl):
            MOD.test_agent_profile_workloads_and_job_templates_use_gvisor(_TEST_NAMESPACE)

    def test_agent_profile_rbac_error_fails_loudly_while_missing_crd_skips(self) -> None:
        rbac_err = _completed(
            stdout="",
            stderr="Error from server (Forbidden): agentprofiles.kubeagents.x-k8s.io is forbidden",
            returncode=1,
        )
        with mock.patch.object(MOD, "run_kubectl", return_value=rbac_err):
            with self.assertRaises(_Failed) as ctx:
                MOD.test_agent_profile_workloads_and_job_templates_use_gvisor(_TEST_NAMESPACE)
            self.assertIn("Forbidden", str(ctx.exception))

        missing_crd = _completed(
            stdout="",
            stderr='error: the server doesn\'t have a resource type "agentprofiles"',
            returncode=1,
        )
        with mock.patch.object(MOD, "run_kubectl", return_value=missing_crd):
            with self.assertRaises(_Skipped):
                MOD.test_agent_profile_workloads_and_job_templates_use_gvisor(_TEST_NAMESPACE)

    def test_a2a_session_warm_pool_missing_fails_loudly(self) -> None:
        gw_dep = {
            "metadata": {"name": f"{_TEST_AGENT_NAME}-a2a-gateway"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "injected-sidecar", "env": []},
                            {
                                "name": MOD.A2A_GATEWAY_CONTAINER,
                                "env": [
                                    {"name": MOD.A2A_SESSION_RUNTIME_CLASS_ENV, "value": "gvisor"},
                                    {"name": MOD.A2A_WARM_SESSIONS_ENV, "value": "1"},
                                ],
                            },
                        ]
                    }
                }
            },
        }
        terminating_pod = _pod("warm-terminating", "worker", runtime_class="gvisor", with_gke_scheduling=True)
        terminating_pod["metadata"]["deletionTimestamp"] = "2026-11-27T19:00:00Z"

        def fake_kubectl(args: List[str], **_kwargs):
            if args[:2] == ["get", "runtimeclass"]:
                return _completed(json.dumps(_gke_gvisor_runtime_class()))
            if args[:2] == ["get", MOD.PLATFORM_AGENT_RESOURCE]:
                return _completed(json.dumps({"items": [{"metadata": {"name": _TEST_AGENT_NAME}}]}))
            if args[:2] == ["get", "deployment"]:
                return _completed(json.dumps(gw_dep))
            if args[:2] == ["get", "pods"]:
                # Only a terminating pod exists -> must be ignored and fail loudly.
                return _completed(json.dumps({"items": [terminating_pod]}))
            raise AssertionError(f"unexpected kubectl args: {args}")

        with mock.patch.dict(os.environ, {MOD.WAIT_SECONDS_ENV: "0"}), mock.patch.object(
            MOD, "run_kubectl", side_effect=fake_kubectl
        ):
            with self.assertRaises(AssertionError) as ctx:
                MOD.test_a2a_gateway_env_and_live_session_pods_use_gvisor(_TEST_NAMESPACE)
            self.assertIn("A2A_WARM_SESSIONS=1", str(ctx.exception))

    def test_a2a_session_warm_pool_polls_until_ready(self) -> None:
        gw_dep = {
            "metadata": {"name": f"{_TEST_AGENT_NAME}-a2a-gateway"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": MOD.A2A_GATEWAY_CONTAINER,
                                "env": [
                                    {"name": MOD.A2A_SESSION_RUNTIME_CLASS_ENV, "value": "gvisor"},
                                    {"name": MOD.A2A_WARM_SESSIONS_ENV, "value": "1"},
                                ],
                            }
                        ]
                    }
                }
            },
        }
        warm_pod = _pod("warm-ready-1", "worker", runtime_class="gvisor", with_gke_scheduling=True)
        pod_calls = 0

        def fake_kubectl(args: List[str], **_kwargs):
            nonlocal pod_calls
            if args[:2] == ["get", "runtimeclass"]:
                return _completed(json.dumps(_gke_gvisor_runtime_class()))
            if args[:2] == ["get", MOD.PLATFORM_AGENT_RESOURCE]:
                return _completed(json.dumps({"items": [{"metadata": {"name": _TEST_AGENT_NAME}}]}))
            if args[:2] == ["get", "deployment"]:
                return _completed(json.dumps(gw_dep))
            if args[:2] == ["get", "pods"]:
                pod_calls += 1
                return _completed(json.dumps({"items": [] if pod_calls == 1 else [warm_pod]}))
            if args[0] == "exec":
                return _completed(f"{_GVISOR_NEW_PROC_VERSION}\n{MOD.KERNEL_PROBE_SEPARATOR}\n")
            raise AssertionError(f"unexpected kubectl args: {args}")

        with mock.patch.dict(os.environ, {MOD.WAIT_SECONDS_ENV: "10"}), mock.patch.object(
            MOD.time, "sleep"
        ), mock.patch.object(MOD, "run_kubectl", side_effect=fake_kubectl):
            MOD.test_a2a_gateway_env_and_live_session_pods_use_gvisor(_TEST_NAMESPACE)
        self.assertEqual(pod_calls, 2)


class AdmissionDryRunProbeTest(unittest.TestCase):
    def test_dry_run_admits_gvisor_and_denies_all_escapes(self) -> None:
        vap = {
            "spec": {
                "failurePolicy": "Fail",
                "variables": [
                    {"name": "isGvisor", "expression": "has(object.spec.runtimeClassName) && object.spec.runtimeClassName == 'gvisor'"}
                ],
            }
        }
        gw_dep = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": MOD.A2A_GATEWAY_CONTAINER,
                                "env": [{"name": MOD.A2A_WORKER_IMAGE_ENV, "value": _TEST_WORKER_IMAGE}],
                            }
                        ]
                    }
                }
            }
        }

        def fake_kubectl(args: List[str], stdin_text: Optional[str] = None, **_kwargs):
            if args[:2] == ["get", "runtimeclass"]:
                return _completed(json.dumps(_gke_gvisor_runtime_class()))
            if args[:2] == ["get", "validatingadmissionpolicy"]:
                return _completed(json.dumps(vap))
            if args[:2] == ["get", MOD.PLATFORM_AGENT_RESOURCE]:
                return _completed(json.dumps({"items": [{"metadata": {"name": _TEST_AGENT_NAME}}]}))
            if args[:2] == ["auth", "can-i"]:
                return _completed("yes\n")
            if args[:2] == ["get", "deployment"]:
                return _completed(json.dumps(gw_dep))
            if args[:2] == ["create", "--dry-run=server"]:
                submitted = json.loads(stdin_text or "{}")
                spec = submitted["spec"]
                # Positive probe has runtimeClassName=gvisor and no extra nodeSelector/tolerations.
                if (
                    spec.get("runtimeClassName") == "gvisor"
                    and "nodeSelector" not in spec
                    and "tolerations" not in spec
                ):
                    mutated = dict(submitted)
                    mutated["spec"] = dict(spec)
                    mutated["spec"]["nodeSelector"] = {"sandbox.gke.io/runtime": "gvisor"}
                    mutated["spec"]["tolerations"] = [
                        {
                            "key": "sandbox.gke.io/runtime",
                            "operator": "Equal",
                            "value": "gvisor",
                            "effect": "NoSchedule",
                        }
                    ]
                    return _completed(json.dumps(mutated))
                return _completed(
                    stderr=(
                        "Error from server (Forbidden): ValidatingAdmissionPolicy "
                        f"'{MOD.GATEWAY_POD_POLICY_NAME}' denied the request"
                    ),
                    returncode=1,
                )
            raise AssertionError(f"unexpected kubectl args: {args}")

        with mock.patch.object(MOD, "run_kubectl", side_effect=fake_kubectl):
            MOD.test_a2a_gateway_pod_admission_policy_admits_gvisor_and_blocks_escapes(_TEST_NAMESPACE)

    def test_empty_expected_runtime_class_or_falsy_enable_gvisor_skips(self) -> None:
        with mock.patch.dict(os.environ, {MOD.EXPECTED_SANDBOX_RUNTIME_CLASS_ENV: ""}):
            with self.assertRaises(_Skipped):
                MOD.test_gvisor_runtime_class_exists_and_cr_targets_model_workloads(_TEST_NAMESPACE)
        with mock.patch.dict(os.environ, {MOD.ENABLE_GVISOR_ENV: "false"}):
            os.environ.pop(MOD.EXPECTED_SANDBOX_RUNTIME_CLASS_ENV, None)
            with self.assertRaises(_Skipped):
                MOD.test_gvisor_runtime_class_exists_and_cr_targets_model_workloads(_TEST_NAMESPACE)


if __name__ == "__main__":
    unittest.main()
