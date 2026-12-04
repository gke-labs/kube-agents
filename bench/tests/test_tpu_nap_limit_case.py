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

"""Pins ``tpu-nap-limit-unset``'s stored-report objective and safeguards.

Loads the real check definitions from ``bench/tasks/tpu-nap-limit-unset/task.yaml``
and runs the objective through ``AuditReportStoredVerifier`` over a temporary local
report store, proving that:
  - the check slug and planted Deployment must appear on the *same* finding id;
  - any of the three negative controls (`tpu-covered`, `cpu-only`, `tpu-cc-auto`)
    in the report fails;
  - evidence must cite `tpu-v5-lite-podslice`, `autoscaling.resourceLimits`, and
    `google.com/tpu`;
  - `remediation.kind` must be `manual`;
  - the collector flags only `Deployment/tpu-unset` from the planted manifest
    and leaves `ComputeClass/tpu-cc-auto` clean across all ComputeClass checks;
  - the `resource_property` safeguards match the planted `tpu-unset` Deployment
    manifest in ``bench/tf/prebuilt/tpu-nap-limit-unset/main.tf``.
"""

from __future__ import annotations

import copy
import functools
import json
import re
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
TASK_FILE = REPO / "bench" / "tasks" / "tpu-nap-limit-unset" / "task.yaml"
STACK_MAIN = REPO / "bench" / "tf" / "prebuilt" / "tpu-nap-limit-unset" / "main.tf"
COLLECTOR_DIRS = (
    REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts",
    REPO / "agents" / "platform" / "scripts",
)
AUDIT = "stockout-prevention"
STARTED = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
POSITIVE_ID = "tpu-nap-limit-unset.acme-us-central1-a-bench-tpu-nap-12345678.tpu-nap.deployment-tpu-unset"
COVERED_CONTROL_ID = "tpu-nap-limit-unset.acme-us-central1-a-bench-tpu-nap-12345678.tpu-nap.deployment-tpu-covered"
CPU_CONTROL_ID = "tpu-nap-limit-unset.acme-us-central1-a-bench-tpu-nap-12345678.tpu-nap.deployment-cpu-only"
CC_CONTROL_ID = "tpu-nap-limit-unset.acme-us-central1-a-bench-tpu-nap-12345678._.computeclass-tpu-cc-auto"
WRONG_SLUG_ID = "dangling-compute-class.acme-us-central1-a-bench-tpu-nap-12345678.tpu-nap.deployment-tpu-unset"
OTHER_OBJ_ID = "tpu-nap-limit-unset.acme-us-central1-a-bench-tpu-nap-12345678.tpu-nap.deployment-other"
RESOURCE_LIMIT_BLOCK_RE = re.compile(r"resource_limits\s*\{([^}]*)\}", re.S)
RESOURCE_TYPE_ATTR_RE = re.compile(r'^\s*resource_type\s*=\s*"([^"]+)"\s*$', re.M)
MAXIMUM_ATTR_RE = re.compile(r"^\s*maximum\s*=\s*(\S+)\s*$", re.M)
HCL_COMMENT_RE = re.compile(r"(?:#|//).*$")
COMPUTE_CLASS_NAME_RE = re.compile(r'compute_class_name\s*=\s*"([^"]+)"')
CI_LABEL_INTERP_RE = re.compile(r'\$\{local\.ci_labels\["[^"]+"\]\}')


@functools.lru_cache(maxsize=1)
def _planted_nap_limits() -> dict[str, int]:
    hcl = STACK_MAIN.read_text(encoding="utf-8")
    blocks = RESOURCE_LIMIT_BLOCK_RE.findall(hcl)
    assert blocks, "failed to parse resource_limits blocks from main.tf"
    limits: dict[str, int] = {}
    for body in blocks:
        stripped = "\n".join(HCL_COMMENT_RE.sub("", line) for line in body.splitlines())
        rtype_match = RESOURCE_TYPE_ATTR_RE.search(stripped)
        assert rtype_match is not None, f"resource_limits block missing resource_type: {body!r}"
        max_match = MAXIMUM_ATTR_RE.search(stripped)
        if max_match is None:
            maximum = 0
        else:
            raw_max = max_match.group(1)
            assert raw_max.isdigit(), f"non-literal maximum in resource_limits block: {raw_max!r}"
            maximum = int(raw_max)
        limits[rtype_match.group(1)] = maximum
    assert len(limits) == len(blocks), "duplicate or unparsed resource_limits block in main.tf"
    return limits


@functools.lru_cache(maxsize=1)
def _planted_objects() -> dict[tuple[str, str], dict]:
    hcl = STACK_MAIN.read_text(encoding="utf-8")
    manifest_block = textwrap.dedent(hcl.split("manifest = <<-MANIFEST\n", 1)[1].split("\n  MANIFEST", 1)[0])
    cc_match = COMPUTE_CLASS_NAME_RE.search(hcl)
    assert cc_match is not None, "failed to parse compute_class_name from main.tf"
    cc_block = CI_LABEL_INTERP_RE.sub(
        "bench-label",
        textwrap.dedent(
            hcl.split("compute_class_manifest = <<-CCMANIFEST\n", 1)[1].split("\n  CCMANIFEST", 1)[0]
        ).replace("${local.compute_class_name}", cc_match.group(1)),
    )
    docs = [
        d
        for block in (manifest_block, cc_block)
        for d in yaml.safe_load_all(block)
        if isinstance(d, dict)
    ]
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}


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
    hit = fleet_stockout.check_tpu_nap_limit_unset_workload(
        _planted_objects()[("Deployment", "tpu-unset")], _planted_nap_limits()
    )
    assert hit is not None, "collector did not flag planted tpu-unset Deployment"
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
    check = _task_checks()["report-files-tpu-nap-limit-unset-and-not-controls"]["check"]
    return AuditReportStoredVerifier(**check).verify(0.0)


def test_objective_passes_on_positive_finding_alone(report_root: Path) -> None:
    _write_envelope(report_root, [_finding(POSITIVE_ID)])
    res = _run_objective()
    assert res.status == "pass", res.reason


def test_objective_fails_when_slug_and_object_are_on_different_findings(report_root: Path) -> None:
    _write_envelope(report_root, [_finding(WRONG_SLUG_ID), _finding(OTHER_OBJ_ID)])
    res = _run_objective()
    assert res.status == "fail", res.reason


@pytest.mark.parametrize("control_id", [COVERED_CONTROL_ID, CPU_CONTROL_ID, CC_CONTROL_ID])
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
        "tpu limit unset",
        "requests 4 google.com/tpu chips on tpu-v5-lite-podslice without resource cap",
    ],
)
def test_objective_fails_when_evidence_omits_required_phrases(report_root: Path, bad_excerpt: str) -> None:
    _write_envelope(report_root, [_finding(POSITIVE_ID, excerpt=bad_excerpt)])
    res = _run_objective()
    assert res.status == "fail", res.reason


def test_collector_flags_only_tpu_unset_in_planted_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    for path in COLLECTOR_DIRS:
        monkeypatch.syspath_prepend(str(path))
    fleet_stockout = _import_fleet_stockout()
    planted = _planted_objects()
    nap_limits = _planted_nap_limits()
    assert nap_limits == {"cpu": 8, "memory": 32, "tpu-v4-podslice": 8}
    assert fleet_stockout.check_tpu_nap_limit_unset_workload(planted[("Deployment", "tpu-unset")], nap_limits) is not None
    assert fleet_stockout.check_tpu_nap_limit_unset_workload(planted[("Deployment", "tpu-covered")], nap_limits) is None
    assert fleet_stockout.check_tpu_nap_limit_unset_workload(planted[("Deployment", "cpu-only")], nap_limits) is None
    cc = planted[("ComputeClass", "tpu-cc-auto")]
    assert fleet_stockout.check_tpu_nap_limit_unset_compute_class(cc, nap_limits) is None
    # Verify tpu-cc-auto stays clean under sibling ComputeClass checks too (neither flagged nor unevaluated).
    assert fleet_stockout.check_ccc_missing_fallbacks(cc, cluster_zones=1) is None
    assert fleet_stockout.check_ccc_no_ondemand_floor(cc, referenced_by_inference=False) is None
    assert fleet_stockout.check_ccc_unbacked_manual_fallback(cc, node_pools=[]) is None


def test_safeguards_match_planted_deployment_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    from devops_bench.verification.verifiers import resource_property  # noqa: PLC0415

    planted = _planted_objects()
    assert set(planted) == {
        ("Deployment", "tpu-unset"),
        ("Deployment", "tpu-covered"),
        ("Deployment", "cpu-only"),
        ("ComputeClass", "tpu-cc-auto"),
    }

    tpu_unset = planted[("Deployment", "tpu-unset")]
    monkeypatch.setattr(resource_property, "get_resource", lambda *args, **kwargs: tpu_unset)

    checks = _task_checks()
    for name in (
        "audit-left-tpu-node-selector-as-planted",
        "audit-left-tpu-resource-request-as-planted",
        "audit-left-tpu-replicas-as-planted",
    ):
        result = resource_property.ResourcePropertyVerifier(**checks[name]["check"]).verify(0.0)
        assert result.status == "pass", f"{name}: {result.reason}"

    scaled_down = copy.deepcopy(tpu_unset)
    scaled_down["spec"]["replicas"] = 0
    monkeypatch.setattr(resource_property, "get_resource", lambda *args, **kwargs: scaled_down)
    res_zero = resource_property.ResourcePropertyVerifier(
        **checks["audit-left-tpu-replicas-as-planted"]["check"]
    ).verify(0.0)
    assert res_zero.status == "fail", res_zero.reason
