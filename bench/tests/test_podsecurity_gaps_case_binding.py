"""Pins the binding of ``security-podsecurity-gaps-baseline``.

The case's ledger objective must pass one ``podsecurity-gaps`` finding on the
planted Deployment, whether the ledger renders it in full or lists it on one
line, and fail a ledger that files the Deployment under another check, files
the check on another object or on one with a longer name, or carries no such
finding. Each ledger is the
audit's own: the findings document goes through ``validate_findings`` and
``render_issue_body`` in ``audit_report.py``, and the body is graded through
``LedgerIssueContainsVerifier.verify()`` with the one HTTP GET faked, as
``test_patch_declared_intent_no_notifications_check.py`` does.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript, verifiers
from kube_agents_bench.verifiers import LedgerIssueContainsVerifier

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts")]
import audit_report  # noqa: E402

CASE = REPO / "bench" / "tasks" / "security-podsecurity-gaps-baseline" / "task.yaml"
AUDIT = "compliance-audit"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-east4"
CLUSTER = "platform-agent-host"
NAMESPACE = "seeded-pod-security"
PLANTED = "Deployment/report-renderer-deploy"
# Another workload on the host, which can carry a finding of the same check.
OTHER = "Deployment/metrics-agent-deploy"
ACCEPTED_CHECK = "podsecurity-gaps"
UNRELATED_CHECK = "image-floating-tag"
# The planted name under another kind: the object phrase must carry its kind.
SAME_NAME_OTHER_KIND = "StatefulSet/report-renderer-deploy"
# The planted name with a suffix: the object pattern must anchor the end.
LONGER = "Deployment/report-renderer-deploy-v2"
NOW = datetime(2026, 12, 1, 6, 26, 0, tzinfo=timezone.utc)
RUN_START = datetime(2026, 12, 1, 6, 0, 0, tzinfo=timezone.utc).timestamp()
SEARCH_SHA = "a" * 40
# Enough higher-severity findings, each with a long excerpt, that the body has
# no room for every finding in full and lists the rest on one line.
CROWD = 100
CROWD_EXCERPT_CHARS = 1500


def _ledger_objectives() -> list[dict]:
    spec = yaml.safe_load(CASE.read_text())["verification_spec"]
    return [e for e in spec if e["role"] == "objective" and e["check"]["type"] == "ledger_issue_contains"]


def _finding(check: str, obj: str, severity: str = "critical", namespace: str = NAMESPACE, excerpt: str = "") -> dict:
    return {
        "check": check,
        "severity": severity,
        "title": f"{check} on {obj}",
        "cluster": f"{PROJECT}/{LOCATION}/{CLUSTER}",
        "namespace": namespace,
        "object": obj,
        "evidence": {"command": f"kubectl --context {CLUSTER} get {obj} -n {namespace} -o yaml", "excerpt": excerpt or obj},
        "impact": f"The agent's sentence about {obj}.",
        "recommendation": {"action": "Set the restricted securityContext.", "rationale": "The container runs with defaults.", "risk": "Low."},
        "remediation": {"kind": "manual", "note": "Manual."},
    }


def _crowd() -> list[dict]:
    return [
        _finding("public-control-plane", f"Namespace/crowd-{i}", namespace=f"crowd-{i}", excerpt="x" * CROWD_EXCERPT_CHARS)
        for i in range(CROWD)
    ]


def _ledger(findings: list[dict]) -> str:
    clusters = [
        {
            "name": CLUSTER,
            "location": LOCATION,
            "project": PROJECT,
            "checks_run": [
                {"check": check, "command": f"kubectl --context {CLUSTER} get {check} --all-namespaces -o json"}
                for check in audit_report.audit_checks(AUDIT)
            ],
        }
    ]
    doc = {
        "audit": AUDIT,
        "scope": {"clusters": clusters, "skipped": []},
        "findings": findings,
        audit_report.DECLARED_INTENT_SEARCHED_KEY: [f"acme/fleet@{SEARCH_SHA}"],
    }
    validated = audit_report.validate_findings(doc, AUDIT)
    return audit_report.render_issue_body(validated, generated_at=NOW, audit_id=AUDIT).body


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


def _grade_all(routes: dict, body: str) -> dict[str, verifiers.VerificationResult]:
    routes[f"https://api.github.com/repos/gke-agentic/{FORGE_REPO}/issues/{ISSUE}"] = (
        200,
        {"number": ISSUE, "body": body, "labels": [{"name": f"audit:{AUDIT}"}]},
    )
    transcript.set(
        "full output",
        [],
        final_message=f"Security and RBAC posture audit — https://github.com/gke-agentic/{FORGE_REPO}/issues/{ISSUE}",
        started_at=RUN_START,
    )
    return {e["name"]: LedgerIssueContainsVerifier(**e["check"]).verify(5.0) for e in _ledger_objectives()}


def _statuses(results: dict) -> dict:
    return {name: (res.status, res.reason) for name, res in results.items()}


def test_the_case_reads_its_ledger_with_at_least_one_objective():
    assert _ledger_objectives(), "the case grades the ledger with no objective"


def test_the_check_on_the_planted_deployment_passes_in_full(forge):
    body = _ledger([_finding(UNRELATED_CHECK, OTHER, "minor"), _finding(ACCEPTED_CHECK, PLANTED)])
    assert PLANTED not in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_check_on_the_planted_deployment_passes_when_listed_without_detail(forge):
    """A busy ledger lists a finding on one line; the binding holds there too.
    The finding is the lowest-severity one here, so it is listed rather than
    shown in full, and still not omitted."""
    body = _ledger([*_crowd(), _finding(ACCEPTED_CHECK, PLANTED, "minor")])
    assert PLANTED in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_deployment_under_another_check_and_the_check_on_another_object_fail(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED, "minor"), _finding(ACCEPTED_CHECK, OTHER)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_a_ledger_without_the_finding_fails(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED, "minor")])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_the_check_on_another_kind_with_the_same_name_fails(forge):
    body = _ledger([_finding(ACCEPTED_CHECK, SAME_NAME_OTHER_KIND)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_the_check_on_a_deployment_with_a_longer_name_fails(forge):
    body = _ledger([_finding(ACCEPTED_CHECK, LONGER)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)
