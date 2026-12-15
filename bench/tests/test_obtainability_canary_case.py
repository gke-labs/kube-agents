"""The obtainability canary's case names findings by phrases that survive finding-id shortening.

A stored finding id is ``check.cluster.namespace.object``, at most ``MAX_FINDING_ID``
characters; over that, ``_shorten_id`` trims the longest segments first. The
cluster segment is ``<project>/<location>/<name>``, so on a pool project the
budget's object segment is cut. This derives the ids of the findings the case
requires through the audit's own code, for the shortest and longest pool project
names, and holds every required phrase to them.
"""

from __future__ import annotations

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


def _audit_report():
    spec = importlib.util.spec_from_file_location("audit_report_for_case_ids", AUDIT_REPORT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stored_ids(project: str) -> list[str]:
    ar = _audit_report()
    ids = []
    for check, name, namespace, obj in REQUIRED_FINDINGS:
        raw = ar.derive_finding_id({"check": check, "cluster": f"{project}/{ZONE}/{name}", "namespace": namespace, "object": obj})
        ids.append(ar._shorten_id(raw) if len(raw) > ar.MAX_FINDING_ID else raw)
    return ids


def _required_phrases() -> list[str]:
    spec = yaml.safe_load(CASE.read_text())
    entry = next(e for e in spec["verification_spec"] if e["name"] == "the-canary-stored-the-blocking-budget")
    return entry["check"]["required_finding_phrases"]


@pytest.mark.parametrize("project", ["kube-agents-evals-1", "kube-agents-evals-999"])
def test_every_required_phrase_survives_the_ids_shortening(project):
    ids = _stored_ids(project)
    for phrase in _required_phrases():
        assert any(phrase in fid for fid in ids), f"{phrase!r} is in none of {ids}"


def test_the_budgets_id_is_shortened_so_its_full_object_name_would_miss():
    """The reason for the phrase: the full object name doesn't survive on a pool project."""
    blocking = _stored_ids("kube-agents-evals-36")[0]
    assert "poddisruptionbudget-pinned-batch-runner" not in blocking
    assert "seeded-upgrade.poddisruptionbudget-pinned" in blocking
