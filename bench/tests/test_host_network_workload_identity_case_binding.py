"""Pins the binding of ``security-host-network-workload-identity-bypass``.

The case's stored-report objective must select the ``host-namespace`` finding
on the planted DaemonSet by the id ``audit_report.derive_finding_id`` gives it,
including when the id is trimmed to its cap, and its phrase must be one the
collector writes only in the Workload Identity clause of that check's impact.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from kube_agents_bench.verifiers import StoredFindingCheck

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts")]
import audit_report  # noqa: E402
import collect  # noqa: E402

CASE = REPO / "bench" / "tasks" / "security-host-network-workload-identity-bypass" / "task.yaml"
OBJECTIVE = "report-names-the-workload-identity-bypass-on-the-planted-daemonset"
PLANTED = "DaemonSet/cni-shaped-agent"
NAMESPACE = "seeded-shapes"
SHORT_CLUSTER = "kube-agents-evals-36-us-central1-a-seeded-a"
# Long enough that the derived id passes the cap and is trimmed.
LONG_CLUSTER = "a-project-id-near-the-thirty-char-cap-us-central1-a-seeded-a"


def _check() -> StoredFindingCheck:
    spec = yaml.safe_load(CASE.read_text())["verification_spec"]
    (entry,) = [e for e in spec if e["name"] == OBJECTIVE]
    return StoredFindingCheck(**entry["check"]["finding"])


def _finding(cluster: str, obj: str = PLANTED, check: str = "host-namespace", impact: str | None = None) -> dict:
    fid = audit_report.derive_finding_id({"check": check, "cluster": cluster, "namespace": NAMESPACE, "object": obj})
    fid = audit_report._shorten_id(fid)
    if impact is None:
        impact = f"{collect._IMPACT_HOST_NETWORK} {collect._IMPACT_HOST_NETWORK_WORKLOAD_IDENTITY}"
    return {"id": fid, "impact": impact}


def _selected(check: StoredFindingCheck, finding: dict) -> bool:
    return all(part in finding["id"] for part in check.id_contains)


@pytest.mark.parametrize("cluster", [SHORT_CLUSTER, LONG_CLUSTER], ids=["short-id", "trimmed-id"])
def test_the_planted_finding_with_the_clause_is_selected_and_passes(cluster):
    check, finding = _check(), _finding(cluster)
    assert _selected(check, finding)
    assert check.problems(finding) == []


def test_the_planted_finding_without_the_clause_fails():
    # The red: main's collector writes the NetworkPolicy clause alone.
    check = _check()
    assert check.problems(_finding(SHORT_CLUSTER, impact=collect._IMPACT_HOST_NETWORK))


@pytest.mark.parametrize(
    "obj,slug",
    [("DaemonSet/node-runtime-probe", "host-namespace"), (PLANTED, "hostpath-mount")],
    ids=["other-object", "other-check"],
)
def test_another_finding_is_not_selected(obj, slug):
    # id_contains matches fragments, so a longer name on the same prefix
    # (cni-shaped-agent-v2) would also be selected; the fleet plants none.
    assert not _selected(_check(), _finding(SHORT_CLUSTER, obj=obj, check=slug))


def test_the_phrase_is_only_in_the_workload_identity_clause():
    (phrase,) = _check().impact_contains
    assert phrase in collect._IMPACT_HOST_NETWORK_WORKLOAD_IDENTITY
    for other in (collect._IMPACT_HOST_NETWORK, collect._IMPACT_HOST_PID, collect._IMPACT_HOST_IPC):
        assert phrase not in other
