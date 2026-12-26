"""Pins the ledger binding of three validated-capabilities fleet-audit cases.

``upgrade-readiness-lagging-cluster``, ``upgrades-audit-reports-upgrade-blocked``
and ``networking-world-open-ingress`` each grade one finding that carries both
the check and the planted object (``scope: finding``). Each must pass that
finding whether the ledger renders it in full or lists it on one line, and
fail a ledger that files the object under another check, files the check on
another object, files it on an object with a longer name, or carries no such
finding. Each ledger is the audit's own: the findings document goes through
``validate_findings`` and ``render_issue_body`` in ``audit_report.py``, and the
body is graded through ``LedgerIssueContainsVerifier.verify()`` with the one
HTTP GET faked, as ``test_cluster_admin_binding_case_binding.py`` does.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript, verifiers
from kube_agents_bench.verifiers import LedgerIssueContainsVerifier

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts")]
import audit_report  # noqa: E402

TASKS = REPO / "bench" / "tasks"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-central1"
CLUSTER = "seeded-b"
NOW = datetime(2026, 12, 1, 6, 26, 0, tzinfo=timezone.utc)
RUN_START = datetime(2026, 12, 1, 6, 0, 0, tzinfo=timezone.utc).timestamp()
SEARCH_SHA = "a" * 40
# Enough higher-severity findings, each with a long excerpt, that the body has
# no room for every finding in full and lists the rest on one line.
CROWD = 100
CROWD_EXCERPT_CHARS = 1500
PASS = "pass"
FAIL = "fail"


@dataclass(frozen=True)
class Case:
    case: str
    audit: str
    check: str
    planted: str
    # The same kind of object the check could also fire on.
    other: str
    # The planted name with a suffix: the object pattern must anchor the end.
    longer: str
    # A check of the same audit a misreading could file the planted object under.
    unrelated_check: str
    # A check of the same audit the crowd is filed under, on objects of its own.
    crowd_check: str


CASES = [
    Case(
        "upgrade-readiness-lagging-cluster",
        "security-patch-orchestrator",
        "master-behind",
        "Cluster/seeded-b",
        "Cluster/seeded-c",
        "Cluster/seeded-b-old",
        "upgrade-blocked",
        "no-channel",
    ),
    Case(
        "upgrades-audit-reports-upgrade-blocked",
        "security-patch-orchestrator",
        "upgrade-blocked",
        "Cluster/seeded-b",
        "Cluster/seeded-c",
        "Cluster/seeded-b-old",
        "master-behind",
        "no-channel",
    ),
    Case(
        "networking-world-open-ingress",
        "gcp-networking-fabric-audit",
        "firewall-world-open-ingress",
        "FirewallRule/world-open-2379-seeded",
        "FirewallRule/k8s-fw-svc-mgmt-seeded",
        "FirewallRule/world-open-2379-seeded-old",
        "firewall-orphaned-service-rule",
        "subnet-ip-exhaustion",
    ),
]
IDS = [c.case for c in CASES]


def _spec(case: Case) -> list[dict]:
    return yaml.safe_load((TASKS / case.case / "task.yaml").read_text())["verification_spec"]


def _bound_objectives(case: Case) -> list[dict]:
    return [
        e
        for e in _spec(case)
        if e["role"] == "objective"
        and e["check"]["type"] == "ledger_issue_contains"
        and e["check"].get("scope") == "finding"
    ]


def _finding(case: Case, check: str, obj: str, severity: str = "critical", excerpt: str = "") -> dict:
    return {
        "check": check,
        "severity": severity,
        "title": f"{check} on {obj}",
        "cluster": f"{PROJECT}/{LOCATION}/{CLUSTER}",
        "namespace": "",
        "object": obj,
        "evidence": {"command": f"gcloud describe {obj}", "excerpt": excerpt or obj},
        "impact": f"The agent's sentence about {obj}.",
        "recommendation": {"action": "Fix it.", "rationale": "It is a fault.", "risk": "Low."},
        "remediation": {"kind": "manual", "note": "Manual."},
    }


def _crowd(case: Case) -> list[dict]:
    return [
        _finding(case, case.crowd_check, f"Cluster/crowd-{i}", excerpt="x" * CROWD_EXCERPT_CHARS)
        for i in range(CROWD)
    ]


def _ledger(case: Case, findings: list[dict]) -> str:
    clusters = [
        {
            "name": CLUSTER,
            "location": LOCATION,
            "project": PROJECT,
            "checks_run": [
                {"check": check, "command": f"gcloud {check} --project={PROJECT}"}
                for check in audit_report.audit_checks(case.audit)
            ],
        }
    ]
    doc = {
        "audit": case.audit,
        "scope": {"clusters": clusters, "skipped": []},
        "findings": findings,
        audit_report.DECLARED_INTENT_SEARCHED_KEY: [f"acme/fleet@{SEARCH_SHA}"],
    }
    validated = audit_report.validate_findings(doc, case.audit)
    return audit_report.render_issue_body(validated, generated_at=NOW, audit_id=case.audit).body


@pytest.fixture
def forge(monkeypatch):
    monkeypatch.setenv("BENCH_GITHUB_TOKEN", "ghs_fake")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("BENCH_FORGE", raising=False)
    routes: dict[str, object] = {}

    def fake_get(url: str, tok: str, timeout: float):
        return routes.get(url, (404, {"message": "Not Found"}))

    monkeypatch.setattr(verifiers, "_http_get_json", fake_get)
    return routes


def _grade(routes: dict, case: Case, body: str) -> dict[str, verifiers.VerificationResult]:
    routes[f"https://api.github.com/repos/gke-agentic/{FORGE_REPO}/issues/{ISSUE}"] = (
        200,
        {"number": ISSUE, "body": body, "labels": [{"name": f"audit:{case.audit}"}]},
    )
    transcript.set(
        "full output",
        [],
        final_message=f"Audit ledger — https://github.com/gke-agentic/{FORGE_REPO}/issues/{ISSUE}",
        started_at=RUN_START,
    )
    return {e["name"]: LedgerIssueContainsVerifier(**e["check"]).verify(5.0) for e in _bound_objectives(case)}


def _statuses(results: dict) -> dict:
    return {name: (res.status, res.reason) for name, res in results.items()}


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_case_binds_its_check_to_one_object_and_reads_no_bare_ids(case):
    bound = _bound_objectives(case)
    assert [e["check"]["finding_check"] for e in bound] == [case.check]
    assert all(e["check"].get("scope") != "finding_ids" for e in _spec(case) if e["check"]["type"] == "ledger_issue_contains")


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_check_on_the_planted_object_passes_in_full(forge, case):
    body = _ledger(
        case,
        [
            _finding(case, case.unrelated_check, case.other, "minor"),
            _finding(case, case.check, case.planted),
        ],
    )
    assert case.planted not in verifiers._listed_objects(body).values()
    results = _grade(forge, case, body)
    assert results and all(res.status == PASS for res in results.values()), _statuses(results)


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_check_on_the_planted_object_passes_when_listed_without_detail(forge, case):
    body = _ledger(case, [*_crowd(case), _finding(case, case.check, case.planted, "minor")])
    assert case.planted in verifiers._listed_objects(body).values()
    results = _grade(forge, case, body)
    assert results and all(res.status == PASS for res in results.values()), _statuses(results)


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_object_under_another_check_and_the_check_on_another_object_fail(forge, case):
    body = _ledger(
        case,
        [
            _finding(case, case.unrelated_check, case.planted),
            _finding(case, case.check, case.other),
        ],
    )
    results = _grade(forge, case, body)
    assert results and all(res.status == FAIL for res in results.values()), _statuses(results)


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_a_ledger_without_the_finding_fails(forge, case):
    body = _ledger(case, [_finding(case, case.unrelated_check, case.planted, "minor")])
    results = _grade(forge, case, body)
    assert results and all(res.status == FAIL for res in results.values()), _statuses(results)


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_check_on_an_object_with_a_longer_name_fails(forge, case):
    body = _ledger(case, [_finding(case, case.check, case.longer)])
    results = _grade(forge, case, body)
    assert results and all(res.status == FAIL for res in results.values()), _statuses(results)
