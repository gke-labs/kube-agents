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

"""Whether a stored cost report shows that check 3.4 `unattached-disk` ran.

`fleet-cost-idle-pool`'s young branch forbids an `orphan-pd-` finding, which
an agent that never ran the disk check also meets. The run's stored envelope
says whether it ran: `finish` puts a roster check a target did not run into
`coverage_gaps`. These tests build that envelope with the collector's and
`audit_report.py`'s own functions (`collect_project_compute`,
`draft_findings`, `coverage_gaps`, `report_envelope`) and grade it with
`audit_report_stored`'s `forbidden_gap_phrases`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from kube_agents_bench import onboarding, transcript, verifiers
from kube_agents_bench.case_spans import mark_repr
from kube_agents_bench.verifiers import AuditReportStoredVerifier

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts"
# The collector reads the operator's scope answer from these when a run passes
# no scope flag; test_fleet_waste.py clears them at import for the same reason.
for _var in ("KUBEAGENTS_SCOPE_DECLARED", "CREDENTIAL_PROXY_URL", "CREDENTIAL_PROXY_EXEC_URL"):
    os.environ.pop(_var, None)
sys.path[:0] = [str(SCRIPTS), str(REPO / "agents" / "platform" / "scripts")]
import audit_report  # noqa: E402
import fleet_waste  # noqa: E402

AUDIT = "fleet-wide-cost-analysis"
PROJECT = "acme"
CLUSTER = "seeded-a"
DISK_CHECK = "unattached-disk"
STORE_REPO = "acme/fleet"
STARTED = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
FINISHED = STARTED + timedelta(minutes=20)
FACTS = {"pv_handles": set(), "referenced_addresses": set(), "service_names": set()}
DISKS_DENIED = "ERROR: (gcloud.compute.disks.list) Required 'compute.disks.list' permission"
REGISTRY_DENIED = "ERROR: (gcloud.artifacts.repositories.list) Permission denied"
# The young branch's check, as the case states it.
YOUNG_GAP_CHECK = {"type": "audit_report_stored", "audit": AUDIT, "forbidden_gap_phrases": [DISK_CHECK]}


def _gcloud(fail: dict[str, str]):
    """A gcloud that answers `[]`, or fails the reads whose resource (`argv[2]`) is in `fail`."""

    def run(argv, **kwargs):
        resource = argv[2] if len(argv) > 2 else ""
        if resource in fail:
            return fleet_waste.Run(argv, 1, "", fail[resource], 0.01)
        return fleet_waste.Run(argv, 0, "[]", "", 0.01)

    return run


def _cluster_entry() -> dict:
    """A collected cluster with every cluster-scoped check run and the idle pool flagged."""
    checks = audit_report.audit_target_checks(AUDIT, CLUSTER)
    return {
        "name": CLUSTER,
        "project": PROJECT,
        "location": "us-central1",
        "outcome": audit_report.MANIFEST_OUTCOME_COLLECTED,
        "commands": [{"check": check, "command": f"kubectl get ({check})", "rc": 0} for check in checks],
        "candidates": [{"check": "idle-nodepool", "object": "idle-batch-pool", "severity": "minor"}],
    }


def _stored_gaps(root: Path, project_fail: dict[str, str] | None, drop_from_run: str = "") -> list[str]:
    """Collect, draft, finish's gap list, and store the envelope; returns the gaps.

    ``project_fail`` None leaves the project target out (the collector was never
    run for it); ``drop_from_run`` removes a check from the drafted project
    target's `checks_run`, as an agent that skipped it would leave it.
    """
    targets = [_cluster_entry()]
    if project_fail is not None:
        entry = fleet_waste.collect_project_compute(
            PROJECT, True, FACTS, run=_gcloud(project_fail), now=STARTED, known_clusters={CLUSTER}, clusters_read=1
        )
        targets.append(entry)
    document = audit_report.draft_findings({"clusters": targets}, AUDIT)
    for target in document["scope"]["clusters"]:
        target["checks_run"] = [c for c in target["checks_run"] if c["check"] != drop_from_run]
    gaps = audit_report.coverage_gaps(document)
    envelope = audit_report.report_envelope(
        AUDIT,
        {"status": "PARTIAL" if gaps else "CLEAN", "partial": bool(gaps), "coverage_gaps": gaps},
        document,
        FINISHED,
        repo=STORE_REPO,
        issue_number=1,
        ledger_body="",
        new_ids=[],
        resolved_ids=[],
        rendered_ids=[f["id"] for f in document["findings"]],
        started_at=STARTED.isoformat(),
    )
    directory = root / AUDIT / Path(STORE_REPO)
    directory.mkdir(parents=True)
    (directory / "latest.json").write_text(json.dumps(envelope), encoding="utf-8")
    return gaps


def _local_shell(script: str, timeout: float) -> str:
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout, check=False)
    return proc.stdout if proc.returncode == 0 else ""


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(verifiers, "REPORT_STORE_ROOT", str(tmp_path))
    monkeypatch.setattr(onboarding, "sandbox_shell", _local_shell)
    monkeypatch.setattr(onboarding, "agent_shell", lambda script, timeout: "")
    transcript.set(output="", trajectory=[], started_at=STARTED.timestamp())
    yield tmp_path
    transcript.clear()


def _grade():
    return AuditReportStoredVerifier(**YOUNG_GAP_CHECK).verify(0.0)


def test_the_field_is_spelt_forbidden_gap_phrases():
    assert "forbidden_gap_phrases" in AuditReportStoredVerifier.model_fields
    with pytest.raises(ValueError):
        AuditReportStoredVerifier(type="audit_report_stored", audit=AUDIT, forbidden_gaps=[DISK_CHECK])


def test_the_disk_check_sits_on_the_project_target():
    """The gap names the check on `project/<p>`, which `coverage_gaps` folds into the one stream-wide list."""
    assert DISK_CHECK in audit_report.audit_target_checks(AUDIT, f"project/{PROJECT}")
    assert DISK_CHECK not in audit_report.audit_target_checks(AUDIT, CLUSTER)


def test_a_run_whose_disk_check_ran_leaves_no_gap_and_passes(root):
    gaps = _stored_gaps(root, {})
    assert gaps == []
    result = _grade()
    assert result.status == "pass", result.reason


def test_a_run_that_skipped_the_disk_check_fails(root):
    gaps = _stored_gaps(root, {}, drop_from_run=DISK_CHECK)
    assert gaps == [f"project/{PROJECT}: partially audited — 1 of 4 applicable checks did not run ({DISK_CHECK})"]
    result = _grade()
    assert result.status == "fail"
    assert f"holds {mark_repr([DISK_CHECK])}" in result.reason


def test_a_run_whose_disks_read_failed_fails(root):
    """fleet_waste.py routes a failed compute read to `checks_unevaluated` for all three compute checks."""
    gaps = _stored_gaps(root, {"disks": DISKS_DENIED})
    assert len(gaps) == 1 and gaps[0].startswith(f"project/{PROJECT}: partially audited")
    assert DISK_CHECK in gaps[0]
    assert _grade().status == "fail"


def test_a_project_target_the_collector_could_not_read_at_all_fails(root):
    """Compute and registry both failing make `project/<p>` gate-failed; the stranded-kind gap names the check."""
    gaps = _stored_gaps(root, {"disks": DISKS_DENIED, "repositories": REGISTRY_DENIED})
    assert any(gap.startswith(f"project/{PROJECT}: not audited") for gap in gaps)
    assert any(gap.startswith("no project targets were audited") and DISK_CHECK in gap for gap in gaps)
    assert _grade().status == "fail"


def test_a_run_with_no_project_target_fails(root):
    gaps = _stored_gaps(root, None)
    assert gaps == [
        "no project targets were audited — 4 check(s) ran against nothing "
        "(unattached-disk, idle-address, orphan-lb, registry-no-cleanup)"
    ]
    assert _grade().status == "fail"
