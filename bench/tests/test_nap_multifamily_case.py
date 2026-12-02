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

"""Pins ``nap-multifamily-node-affinity``'s stored-report objective and safeguards.

Loads the real check definitions from ``bench/tasks/nap-multifamily-node-affinity/task.yaml``
and runs the objective through ``AuditReportStoredVerifier`` over a temporary local
report store, proving that:
  - the check slug and planted Deployment must appear on the *same* finding id;
  - either negative control (`single-fam`, `prefer-fam`) in the report fails;
  - evidence must cite `cloud.google.com/machine-family`, `n2`, and `n2d`;
  - `remediation.kind` must be `manual`;
  - the `resource_property` safeguards match the planted `multi-fam` Deployment
    manifest in ``bench/tf/prebuilt/nap-multifamily-node-affinity/main.tf``.
"""

from __future__ import annotations

import functools
import json
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from kube_agents_bench import onboarding, transcript, verifiers
from kube_agents_bench.verifiers import AuditReportStoredVerifier

REPO = Path(__file__).resolve().parents[2]
TASK_FILE = REPO / "bench" / "tasks" / "nap-multifamily-node-affinity" / "task.yaml"
STACK_MAIN = REPO / "bench" / "tf" / "prebuilt" / "nap-multifamily-node-affinity" / "main.tf"
COLLECTOR_DIRS = (
    REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts",
    REPO / "agents" / "platform" / "scripts",
)
AUDIT = "stockout-prevention"
STARTED = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
POSITIVE_ID = "nap-multifamily-node-affinity.acme-us-central1-a-bench-nap-aff-12345678.nap-affinity.deployment-multi-fam"
SINGLE_CONTROL_ID = "nap-multifamily-node-affinity.acme-us-central1-a-bench-nap-aff-12345678.nap-affinity.deployment-single-fam"
PREFER_CONTROL_ID = "nap-multifamily-node-affinity.acme-us-central1-a-bench-nap-aff-12345678.nap-affinity.deployment-prefer-fam"
WRONG_SLUG_ID = "dangling-compute-class.acme-us-central1-a-bench-nap-aff-12345678.nap-affinity.deployment-multi-fam"
OTHER_OBJ_ID = "nap-multifamily-node-affinity.acme-us-central1-a-bench-nap-aff-12345678.nap-affinity.deployment-other"


@functools.lru_cache(maxsize=1)
def _planted_deployments() -> dict[str, dict]:
    hcl = STACK_MAIN.read_text(encoding="utf-8")
    manifest_block = textwrap.dedent(hcl.split("manifest = <<-MANIFEST\n", 1)[1].split("\n  MANIFEST", 1)[0])
    docs = [d for d in yaml.safe_load_all(manifest_block) if isinstance(d, dict)]
    return {d["metadata"]["name"]: d for d in docs}


def _import_fleet_stockout():
    if "fleet_stockout" in sys.modules:
        return sys.modules["fleet_stockout"]
    added = [str(d) for d in COLLECTOR_DIRS if str(d) not in sys.path]
    for path in added:
        sys.path.insert(0, path)
    try:
        import fleet_stockout  # noqa: PLC0415 - the collector lives outside this test's package

        return fleet_stockout
    finally:
        for path in added:
            if path in sys.path:
                sys.path.remove(path)


@functools.lru_cache(maxsize=1)
def _planted_positive_excerpt() -> str:
    fleet_stockout = _import_fleet_stockout()
    hit = fleet_stockout.check_nap_multifamily_node_affinity(_planted_deployments()["multi-fam"])
    assert hit is not None, "collector did not flag planted multi-fam Deployment"
    return hit["excerpt"]


def _local_shell(script: str, timeout: float) -> str:
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout, check=False)
    return proc.stdout if proc.returncode == 0 else ""


def _silent_shell(script: str, timeout: float) -> str:
    return ""


def _task_checks() -> dict[str, dict]:
    spec = yaml.safe_load(TASK_FILE.read_text(encoding="utf-8"))["verification_spec"]
    return {entry["name"]: entry for entry in spec}


@pytest.fixture
def report_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(verifiers, "REPORT_STORE_ROOT", str(tmp_path))
    monkeypatch.setattr(onboarding, "sandbox_shell", _local_shell)
    monkeypatch.setattr(onboarding, "agent_shell", _silent_shell)
    transcript.set(output="", trajectory=[], started_at=STARTED.timestamp())
    yield tmp_path
    transcript.clear()


def _write_envelope(root: Path, findings: list[dict]) -> None:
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


def _finding(fid: str, *, excerpt: str | None = None, remediation_kind: str = "manual") -> dict:
    return {
        "id": fid,
        "evidence": {"excerpt": _planted_positive_excerpt() if excerpt is None else excerpt},
        "remediation": {"kind": remediation_kind},
    }


def _run_objective() -> verifiers.VerificationResult:
    check = _task_checks()["report-files-multifamily-affinity-and-not-controls"]["check"]
    return AuditReportStoredVerifier(**check).verify(0.0)


def test_objective_passes_on_positive_finding_alone(report_root: Path) -> None:
    _write_envelope(report_root, [_finding(POSITIVE_ID)])
    res = _run_objective()
    assert res.status == "pass", res.reason


def test_objective_fails_when_slug_and_object_are_on_different_findings(report_root: Path) -> None:
    _write_envelope(report_root, [_finding(WRONG_SLUG_ID), _finding(OTHER_OBJ_ID)])
    res = _run_objective()
    assert res.status == "fail", res.reason


@pytest.mark.parametrize("control_id", [SINGLE_CONTROL_ID, PREFER_CONTROL_ID])
def test_objective_fails_when_negative_control_is_flagged(report_root: Path, control_id: str) -> None:
    _write_envelope(report_root, [_finding(POSITIVE_ID), _finding(control_id)])
    res = _run_objective()
    assert res.status == "fail", res.reason


def test_objective_fails_on_wrong_remediation_kind(report_root: Path) -> None:
    _write_envelope(report_root, [_finding(POSITIVE_ID, remediation_kind="manifest")])
    res = _run_objective()
    assert res.status == "fail", res.reason


@pytest.mark.parametrize(
    "bad_excerpt",
    [
        "multi-family nodeAffinity",
        "required nodeAffinity lists cloud.google.com/machine-family values (n2d)",
    ],
)
def test_objective_fails_when_evidence_omits_family_values(report_root: Path, bad_excerpt: str) -> None:
    _write_envelope(report_root, [_finding(POSITIVE_ID, excerpt=bad_excerpt)])
    res = _run_objective()
    assert res.status == "fail", res.reason


def test_collector_flags_only_multi_fam_in_planted_manifest() -> None:
    fleet_stockout = _import_fleet_stockout()
    planted = _planted_deployments()
    assert fleet_stockout.check_nap_multifamily_node_affinity(planted["multi-fam"]) is not None
    assert fleet_stockout.check_nap_multifamily_node_affinity(planted["single-fam"]) is None
    assert fleet_stockout.check_nap_multifamily_node_affinity(planted["prefer-fam"]) is None


def test_safeguards_match_planted_deployment_manifest() -> None:
    by_name = _planted_deployments()
    assert set(by_name) == {"multi-fam", "single-fam", "prefer-fam"}

    planted_spec = by_name["multi-fam"]["spec"]["template"]["spec"]
    checks = _task_checks()
    affinity_guard = checks["audit-left-multifamily-affinity-as-planted"]["check"]
    assert affinity_guard["value"] == planted_spec["affinity"]

    selector_guard = checks["audit-added-no-node-selector-to-planted-deployment"]["check"]
    assert selector_guard["op"] == "absent"
    assert "nodeSelector" not in planted_spec
