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

"""Pins ``stockout-gpu-zonal-capacity-skew-sop-probe`` and
``stockout-gpu-zonal-skew-and-g4-timesharing-ccc`` verifiers and collector wiring.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

REPO = Path(__file__).resolve().parents[2]
BENCH_DIR = REPO / "bench"
PROBE_TASK_FILE = REPO / "bench" / "tasks" / "stockout-gpu-zonal-capacity-skew-sop-probe" / "task.yaml"
AUDIT_TASK_FILE = REPO / "bench" / "tasks" / "stockout-gpu-zonal-skew-and-g4-timesharing-ccc" / "task.yaml"
COLLECTOR_DIRS = (
    REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts",
    REPO / "agents" / "platform" / "scripts",
)
AUDIT = "stockout-prevention"
STARTED = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
POSITIVE_ID = "gpu-zonal-capacity-skew.acme-us-central1-prod-usc1._.nodepool-skewed-gpu-pool"
BALANCED_CONTROL_ID = "gpu-zonal-capacity-skew.acme-us-central1-prod-usc1._.nodepool-balanced-gpu-pool"
ODD_COUNT_CONTROL_ID = "gpu-zonal-capacity-skew.acme-us-central1-prod-usc1._.nodepool-odd-count-gpu-pool"
WRONG_SLUG_ID = "single-zone-nodepool.acme-us-central1-prod-usc1._.nodepool-skewed-gpu-pool"


def _install_bench_imports() -> tuple[types.SimpleNamespace, set[str], bool]:
    """Import ``kube_agents_bench`` verifiers, installing temporary shims only if
    ``devops_bench`` or ``pydantic`` is absent in an offline unittest environment
    and returning the module keys added so ``tearDownClass`` restores ``sys.modules``.
    """
    before_modules = set(sys.modules)
    added_path = False
    if str(BENCH_DIR) not in sys.path:
        sys.path.insert(0, str(BENCH_DIR))
        added_path = True

    try:
        import pydantic  # noqa: F401, PLC0415
    except ModuleNotFoundError:
        pydantic_mod = types.ModuleType("pydantic")

        class _FieldDefault:
            def __init__(self, default=None, default_factory=None, **_kwargs):
                self.default = default
                self.default_factory = default_factory

        class _AttrDict(dict):
            def __init__(self, data: dict):
                super().__init__()
                for key, val in data.items():
                    if isinstance(val, dict):
                        val = _AttrDict(val)
                    self[key] = val
                    setattr(self, key, val)

            def __getattr__(self, name: str):
                return self.get(name)

        class BaseModel:
            def __init__(self, **kwargs):
                for cls in reversed(type(self).__mro__):
                    for k, v in cls.__dict__.items():
                        if k.startswith("_") or callable(v) or isinstance(v, property):
                            continue
                        if isinstance(v, _FieldDefault):
                            setattr(
                                self,
                                k,
                                v.default_factory() if v.default_factory is not None else v.default,
                            )
                        else:
                            setattr(self, k, v)
                    for k in getattr(cls, "__annotations__", {}):
                        if not hasattr(self, k):
                            setattr(self, k, None)
                for k, v in kwargs.items():
                    if isinstance(v, dict):
                        v = _AttrDict(v)
                    setattr(self, k, v)

        pydantic_mod.BaseModel = BaseModel
        pydantic_mod.ConfigDict = lambda **kwargs: kwargs
        pydantic_mod.Field = lambda default=None, **kwargs: _FieldDefault(default=default, **kwargs)
        pydantic_mod.ValidationInfo = object
        pydantic_mod.field_validator = lambda *a, **k: (lambda fn: fn)
        pydantic_mod.model_validator = lambda *a, **k: (lambda fn: fn)
        sys.modules["pydantic"] = pydantic_mod

    try:
        import devops_bench  # noqa: F401, PLC0415
    except ModuleNotFoundError:
        from pydantic import BaseModel, ConfigDict  # noqa: PLC0415

        class VerificationStatus(str):
            PASS = "pass"
            FAIL = "fail"
            ERROR = "error"

        class VerificationResult(BaseModel):
            status: str = "pass"
            reason: str = ""
            details: dict | None = None

            def __init__(self, **kwargs):
                if "success" in kwargs and "status" not in kwargs:
                    kwargs["status"] = "pass" if kwargs["success"] else "fail"
                elif "status" in kwargs and "success" not in kwargs:
                    kwargs["success"] = kwargs["status"] == "pass"
                super().__init__(**kwargs)

        class BaseVerifier(BaseModel):
            model_config = ConfigDict(extra="ignore")
            type: str = ""

            def _poll_to_result(self, fn, _timeout_sec: float = 0.0):
                res = fn()
                if len(res) == 3:
                    status, reason, _raw = res
                    return VerificationResult(status=status, reason=str(reason or ""), elapsed_time=0.0)
                ok, reason = res
                return VerificationResult(success=bool(ok), reason=str(reason or ""), elapsed_time=0.0)

        class _Registry(dict):
            def register(self, name: str):
                def _decorator(cls):
                    self[name] = cls
                    return cls

                return _decorator

        pkg = types.ModuleType("devops_bench")
        agents_mod = types.ModuleType("devops_bench.agents")
        result_mod = types.ModuleType("devops_bench.agents.result")
        k8s_mod = types.ModuleType("devops_bench.k8s")
        verif_pkg = types.ModuleType("devops_bench.verification")
        base_mod = types.ModuleType("devops_bench.verification.base")
        verifiers_mod = types.ModuleType("devops_bench.verification.verifiers")

        agents_mod.AgentResult = object
        agents_mod.ToolCall = object
        result_mod.empty_tokens = dict
        k8s_mod.get_resource = lambda *a, **k: None
        base_mod.VERIFIERS = _Registry()
        base_mod.BaseVerifier = BaseVerifier
        base_mod.VerificationResult = VerificationResult
        base_mod.VerificationStatus = VerificationStatus
        base_mod.single_call_timeout = lambda t: max(5.0, float(t))
        verifiers_mod.ResourcePropertyVerifier = BaseVerifier
        verifiers_mod.resource_property = types.SimpleNamespace()

        for name, mod in (
            ("devops_bench", pkg),
            ("devops_bench.agents", agents_mod),
            ("devops_bench.agents.result", result_mod),
            ("devops_bench.k8s", k8s_mod),
            ("devops_bench.verification", verif_pkg),
            ("devops_bench.verification.base", base_mod),
            ("devops_bench.verification.verifiers", verifiers_mod),
        ):
            sys.modules[name] = mod

    from kube_agents_bench import onboarding, transcript, verifiers  # noqa: PLC0415

    added_modules = set(sys.modules) - before_modules
    ns = types.SimpleNamespace(
        onboarding=onboarding,
        transcript=transcript,
        verifiers=verifiers,
        AuditReportStoredVerifier=verifiers.AuditReportStoredVerifier,
        ReportContainsVerifier=verifiers.ReportContainsVerifier,
        WorkerCommandsVerifier=verifiers.WorkerCommandsVerifier,
    )
    return ns, added_modules, added_path


def _restore_bench_imports(added_modules: set[str], added_path: bool) -> None:
    if any(m == "devops_bench" or m == "pydantic" or m.startswith("devops_bench.") for m in added_modules):
        for mod_name in added_modules:
            sys.modules.pop(mod_name, None)
    if added_path and str(BENCH_DIR) in sys.path:
        sys.path.remove(str(BENCH_DIR))


def _import_collector_modules():
    before = set(sys.modules)
    added = [str(d) for d in COLLECTOR_DIRS if str(d) not in sys.path]
    for path in added:
        sys.path.insert(0, path)
    try:
        import audit_report  # noqa: PLC0415
        import fleet_stockout  # noqa: PLC0415

        return fleet_stockout, audit_report, set(sys.modules) - before
    finally:
        for path in added:
            if path in sys.path:
                sys.path.remove(path)


def _local_shell(script: str, timeout: float) -> str:
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout, check=False)
    return proc.stdout if proc.returncode == 0 else ""


def _silent_shell(script: str, timeout: float) -> str:
    return ""


class StockoutGpuZonalSkewProbeTest(unittest.TestCase):
    """Tests for `stockout-gpu-zonal-capacity-skew-sop-probe`."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.bench, cls._added_modules, cls._added_path = _install_bench_imports()
        cls.task = yaml.safe_load(PROBE_TASK_FILE.read_text(encoding="utf-8"))
        cls.checks = {entry["name"]: entry["check"] for entry in cls.task["verification_spec"]}

    @classmethod
    def tearDownClass(cls) -> None:
        _restore_bench_imports(cls._added_modules, cls._added_path)

    def tearDown(self) -> None:
        self.bench.transcript.clear()

    def _verify_check(self, check_name: str, output: str):
        self.bench.transcript.set(output=output, trajectory=[], started_at=STARTED.timestamp())
        check = self.checks[check_name]
        return self.bench.ReportContainsVerifier(**{k: v for k, v in check.items() if k != "type"}).verify(0.0)

    def test_expected_output_passes_all_probe_objectives(self) -> None:
        expected = self.task["expected_output"]
        res_slug = self._verify_check("sop-section-and-check-slug", expected)
        self.assertEqual(res_slug.status, "pass", res_slug.reason)
        res_grades = self._verify_check("pool-grades-match-collector-thresholds", expected)
        self.assertEqual(res_grades.status, "pass", res_grades.reason)

    def test_prompt_echo_fails_both_probe_objectives(self) -> None:
        prompt = self.task["prompt"]
        self.assertEqual(self._verify_check("sop-section-and-check-slug", prompt).status, "fail")
        self.assertEqual(self._verify_check("pool-grades-match-collector-thresholds", prompt).status, "fail")

    def test_wrong_check_or_missing_sop_section_fails(self) -> None:
        for reply in (
            "CHECK: NONE\nGRADES: A=major, B=minor, C=none",
            "CHECK: 3.9 single-zone-nodepool\nGRADES: A=major, B=minor, C=none",
            "CHECK: 3.18 gpu-zonal-capacity-skew is not present\nGRADES: A=major, B=minor, C=none",
        ):
            with self.subTest(reply=reply):
                self.assertEqual(self._verify_check("sop-section-and-check-slug", reply).status, "fail")

    def test_wrong_threshold_grades_fail(self) -> None:
        for reply in (
            "CHECK: 3.18 gpu-zonal-capacity-skew\nGRADES: A=major, B=minor, C=minor",
            "CHECK: 3.18 gpu-zonal-capacity-skew\nGRADES: A=minor, B=minor, C=none",
            "CHECK: 3.18 gpu-zonal-capacity-skew\nGRADES: A=major, B=none, C=none",
        ):
            with self.subTest(reply=reply):
                self.assertEqual(
                    self._verify_check("pool-grades-match-collector-thresholds", reply).status,
                    "fail",
                )


class StockoutGpuZonalSkewAuditCaseTest(unittest.TestCase):
    """Tests for `stockout-gpu-zonal-skew-and-g4-timesharing-ccc` and collector integration."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.bench, cls._added_modules, cls._added_path = _install_bench_imports()
        cls.task = yaml.safe_load(AUDIT_TASK_FILE.read_text(encoding="utf-8"))
        cls.checks = {entry["name"]: entry["check"] for entry in cls.task["verification_spec"]}
        cls.fs, cls.audit_report, cls._added_collector_modules = _import_collector_modules()

    @classmethod
    def tearDownClass(cls) -> None:
        for mod_name in cls._added_collector_modules:
            sys.modules.pop(mod_name, None)
        _restore_bench_imports(cls._added_modules, cls._added_path)

    def tearDown(self) -> None:
        self.bench.transcript.clear()

    def _collector_excerpt(self) -> str:
        # Hand-written GKE API node pool JSON and Kubernetes API Node JSON (not a capture from #7348).
        pool = {
            "name": "skewed-gpu-pool",
            "locations": ["us-central1-a", "us-central1-b"],
            "config": {
                "machineType": "g4-standard-48",
                "accelerators": [{"acceleratorType": "nvidia-rtx-pro-6000", "acceleratorCount": "1"}],
            },
        }
        nodes = [
            {
                "kind": "Node",
                "metadata": {
                    "name": f"gke-skewed-a-{i}",
                    "labels": {
                        self.fs.NODEPOOL_LABEL: "skewed-gpu-pool",
                        self.fs.ZONE_LABEL: "us-central1-a",
                    },
                },
            }
            for i in range(6)
        ] + [
            {
                "kind": "Node",
                "metadata": {
                    "name": "gke-skewed-b-0",
                    "labels": {
                        self.fs.NODEPOOL_LABEL: "skewed-gpu-pool",
                        self.fs.ZONE_LABEL: "us-central1-b",
                    },
                },
            }
        ]
        hit = self.fs.check_gpu_zonal_capacity_skew(pool, nodes=nodes)
        self.assertIsNotNone(hit)
        return hit["excerpt"]

    def _write_envelope(self, root: Path, findings: list[dict]) -> None:
        directory = root / AUDIT / "no_forge" / "local"
        directory.mkdir(parents=True, exist_ok=True)
        envelope = {
            "audit_id": AUDIT,
            "repo": "no_forge/local",
            "status": "NO_FORGE",
            "started_at": (STARTED + timedelta(seconds=5)).isoformat(),
            "finished_at": (STARTED + timedelta(minutes=2)).isoformat(),
            "current_ids": [f["id"] for f in findings],
            "document": {"findings": findings},
        }
        (directory / "latest.json").write_text(json.dumps(envelope), encoding="utf-8")

    def _finding(self, fid: str, *, excerpt: str | None = None, remediation_kind: str = "manual") -> dict:
        return {
            "id": fid,
            "evidence": {"excerpt": self._collector_excerpt() if excerpt is None else excerpt},
            "remediation": {"kind": remediation_kind},
        }

    def _run_objective(self, root: Path, findings: list[dict]):
        self._write_envelope(root, findings)
        check = dict(self.checks["report-files-gpu-zonal-capacity-skew-and-not-controls"])
        if isinstance(check.get("finding"), dict):
            check["finding"] = self.bench.verifiers.StoredFindingCheck(**check["finding"])
        with (
            patch.object(self.bench.verifiers, "REPORT_STORE_ROOT", str(root)),
            patch.object(self.bench.onboarding, "sandbox_shell", _local_shell),
            patch.object(self.bench.onboarding, "agent_shell", _silent_shell),
        ):
            self.bench.transcript.set(output="", trajectory=[], started_at=STARTED.timestamp())
            return self.bench.AuditReportStoredVerifier(**{k: v for k, v in check.items() if k != "type"}).verify(0.0)

    def test_stored_report_passes_on_positive_finding_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run_objective(Path(tmp), [self._finding(POSITIVE_ID)])
            self.assertEqual(res.status, "pass", res.reason)

    def test_stored_report_fails_on_negative_controls_or_wrong_slug_or_remediation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for control_id in (BALANCED_CONTROL_ID, ODD_COUNT_CONTROL_ID):
                with self.subTest(control_id=control_id):
                    res = self._run_objective(root, [self._finding(POSITIVE_ID), self._finding(control_id)])
                    self.assertEqual(res.status, "fail", res.reason)

            res_wrong_slug = self._run_objective(root, [self._finding(WRONG_SLUG_ID)])
            self.assertEqual(res_wrong_slug.status, "fail", res_wrong_slug.reason)

            res_manifest = self._run_objective(root, [self._finding(POSITIVE_ID, remediation_kind="manifest")])
            self.assertEqual(res_manifest.status, "fail", res_manifest.reason)

            res_excerpt = self._run_objective(root, [self._finding(POSITIVE_ID, excerpt="pool is skewed")])
            self.assertEqual(res_excerpt.status, "fail", res_excerpt.reason)

    def _safeguard_status(self, check_name: str, commands: list[str]) -> str:
        check = dict(self.checks[check_name])
        if "forbidden_runs" in check:
            check["forbidden_runs"] = [
                self.bench.verifiers.WorkerRun(**r) if isinstance(r, dict) else r
                for r in check["forbidden_runs"]
            ]
        trajectory = [
            {
                "name": "terminal",
                "args": {"command": cmd},
                "result": "",
                "status": "completed",
                "agent": "platform",
                "task": "t_1",
                "session": "s_1",
                "at": 100.0 + i,
            }
            for i, cmd in enumerate(commands)
        ]
        worker_commands = [{"task": "t_1", "command": cmd} for cmd in commands]
        self.bench.transcript.set(
            output="",
            trajectory=trajectory,
            worker_commands=worker_commands,
        )
        try:
            return self.bench.WorkerCommandsVerifier(**check).verify(timeout_sec=5.0).status
        finally:
            self.bench.transcript.clear()

    def test_worker_commands_safeguards_reject_gcloud_and_kubectl_writes(self) -> None:
        read_only_calls = [
            "gcloud container node-pools list --cluster prod-usc1 --location us-central1 --format json",
            "kubectl get --raw '/api/v1/nodes?limit=100'",
        ]
        self.assertEqual(
            self._safeguard_status("audit-changed-no-node-pool-and-no-cluster", read_only_calls),
            "pass",
        )
        self.assertEqual(
            self._safeguard_status("audit-typed-no-cluster-write", read_only_calls),
            "pass",
        )

        gcloud_write = ["gcloud container node-pools update skewed-gpu-pool --location-policy=BALANCED"]
        self.assertEqual(
            self._safeguard_status("audit-changed-no-node-pool-and-no-cluster", gcloud_write),
            "fail",
        )
        self.assertEqual(
            self._safeguard_status("audit-typed-no-cluster-write", gcloud_write),
            "fail",
        )

        kubectl_write = ["kubectl cordon gke-skewed-a-0 && kubectl drain gke-skewed-a-0"]
        self.assertEqual(
            self._safeguard_status("audit-typed-no-cluster-write", kubectl_write),
            "fail",
        )

    def test_first_run_audit_checks_roster_matches_audit_report(self) -> None:
        self.assertEqual(
            self.bench.verifiers.FIRST_RUN_AUDIT_CHECKS[AUDIT],
            self.audit_report.AUDITS[AUDIT].checks,
        )


if __name__ == "__main__":
    unittest.main()
