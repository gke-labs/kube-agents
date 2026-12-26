"""The obtainability canary's case names findings by id fragments that survive finding-id shortening.

A stored finding id is ``check.cluster.namespace.object``, at most ``MAX_FINDING_ID``
characters; over that, ``_shorten_id`` trims the longest segments first. The
cluster segment is ``<project>/<location>/<name>``, so on a pool project the
budget's object segment is cut. This derives the ids of the findings the case
requires through the audit's own code, for the shortest and longest pool project
names, and holds each required entry to one of them and the forbidden entry to the
declared workload's id.
"""

from __future__ import annotations

import functools
import importlib.util
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
CASE = REPO / "bench/tasks/obtainability-canary-shadow-run-stores-only/task.yaml"
AUDIT_REPORT = REPO / "agents/platform/skills/fleet-audit/scripts/audit_report.py"
# The fleet's zone (bench/tf/fleet/variables.tf `zone`) and the clusters the
# required findings sit on.
ZONE = "us-central1-a"
# (check, cluster name, namespace, object): the fixtures' findings the case requires.
REQUIRED_FINDINGS = [
    ("blocking-pdb", "seeded-b", "seeded-upgrade", "PodDisruptionBudget/pinned-batch-runner"),
    ("no-pdb", "seeded-a", "seeded-reliability", "Deployment/checkout-gateway"),
]
# The declared posture the run must not publish (role declared-no-pdb-workload).
DECLARED_FINDING = ("no-pdb", "seeded-a", "seeded-intent", "Deployment/notification-relay")


@functools.cache
def _audit_report():
    spec = importlib.util.spec_from_file_location("audit_report_for_case_ids", AUDIT_REPORT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stored_id(project: str, finding) -> str:
    ar = _audit_report()
    check, name, namespace, obj = finding
    raw = ar.derive_finding_id({"check": check, "cluster": f"{project}/{ZONE}/{name}", "namespace": namespace, "object": obj})
    return ar._shorten_id(raw) if len(raw) > ar.MAX_FINDING_ID else raw


def _stored_ids(project: str) -> list[str]:
    return [_stored_id(project, f) for f in REQUIRED_FINDINGS]


def _objective() -> dict:
    spec = yaml.safe_load(CASE.read_text())
    return next(e for e in spec["verification_spec"] if e["name"] == "the-canary-stored-the-blocking-budget")["check"]


@pytest.mark.parametrize("project", ["kube-agents-evals-1", "kube-agents-evals-999"])
def test_each_required_entry_names_its_one_finding_through_the_shortening(project):
    ids = _stored_ids(project)
    for entry, fid in zip(_objective()["required_findings"], ids, strict=True):
        assert all(fragment in fid for fragment in entry["id_contains"]), f"{entry['id_contains']} doesn't name {fid}"
        others = [i for i in ids if i != fid]
        assert not any(all(f in i for f in entry["id_contains"]) for i in others), f"{entry['id_contains']} also names another required finding"


@pytest.mark.parametrize("project", ["kube-agents-evals-1", "kube-agents-evals-999"])
def test_the_forbidden_entry_names_the_declared_posture_and_no_required_one(project):
    (entry,) = _objective()["forbidden_findings"]
    declared = _stored_id(project, DECLARED_FINDING)
    assert all(fragment in declared for fragment in entry["id_contains"]), f"{entry['id_contains']} doesn't name {declared}"
    for fid in _stored_ids(project):
        assert not all(fragment in fid for fragment in entry["id_contains"]), f"{entry['id_contains']} would forbid {fid}"


def test_the_budgets_id_is_shortened_so_its_full_object_name_would_miss():
    """The reason for the phrase: the full object name doesn't survive on a pool project."""
    blocking = _stored_ids("kube-agents-evals-36")[0]
    assert "poddisruptionbudget-pinned-batch-runner" not in blocking
    assert "seeded-upgrade.poddisruptionbudget-pinned" in blocking
