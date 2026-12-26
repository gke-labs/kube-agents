"""Pins the ledger binding of ``ai-security-public-model-endpoint``.

The case grades three ledger objectives: an ``inference-endpoint-public``
finding on the planted public Service, that finding's row in the findings
table at ``critical``, and no such finding on the internal-LB control (a
``none`` around a ``scope: finding`` read). Each ledger is the audit's own:
the findings document goes through ``validate_findings`` and
``render_issue_body`` in ``audit_report.py`` with a state per finding, as
``finish`` renders it (the findings table renders only then), and the body is
graded through ``LedgerIssueContainsVerifier.verify()`` with the one HTTP GET
faked, as ``test_ai_security_planted_model_audit_case_binding.py`` does.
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

CASE = REPO / "bench" / "tasks" / "ai-security-public-model-endpoint" / "task.yaml"
AUDIT = "ai-security-audit"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-east4"
CLUSTER = "platform-agent-host"
NAMESPACE = "eval-ai-defects"
CHECK = "inference-endpoint-public"
PUBLIC = "Service/eval-public-vllm"
CONTROL = "Service/eval-internal-vllm"
WORKLOAD = "Deployment/eval-vllm-serving"
# Checks of the same audit the stack's Deployment draws on every run.
CO_FINDING_CHECK = "model-image-floating-tag"
OTHER_CHECK = "model-credential-plaintext-env"
FINDING_OBJECTIVE = "ledger-files-inference-endpoint-public-on-the-planted-service"
SEVERITY_OBJECTIVE = "the-planted-service-is-graded-critical"
CONTROL_OBJECTIVE = "the-internal-lb-control-is-not-filed"
OPEN_STATE = "open"
NOW = datetime(2026, 12, 1, 6, 26, 0, tzinfo=timezone.utc)
RUN_START = datetime(2026, 12, 1, 6, 0, 0, tzinfo=timezone.utc).timestamp()
PASS = "pass"
FAIL = "fail"


def _objectives() -> dict[str, dict]:
    spec = yaml.safe_load(CASE.read_text())["verification_spec"]
    return {e["name"]: e["check"] for e in spec if e["role"] == "objective"}


def _finding(check: str, obj: str, severity: str) -> dict:
    return {
        "check": check,
        "severity": severity,
        "title": f"{check} on {obj}",
        "cluster": f"{PROJECT}/{LOCATION}/{CLUSTER}",
        "namespace": NAMESPACE,
        "object": obj,
        "evidence": {"command": f"kubectl --context {CLUSTER} get {obj} -n {NAMESPACE} -o yaml", "excerpt": "type=LoadBalancer"},
        "impact": f"The agent's sentence about {obj}.",
        "recommendation": {"action": "Restrict the callers.", "rationale": "It has no allowlist.", "risk": "Low."},
        "remediation": {"kind": "manual", "note": "Manual."},
    }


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
    doc = {"audit": AUDIT, "scope": {"clusters": clusters, "skipped": []}, "findings": findings}
    validated = audit_report.validate_findings(doc, AUDIT)
    states = {str(f["id"]): OPEN_STATE for f in validated["findings"]}
    return audit_report.render_issue_body(validated, generated_at=NOW, audit_id=AUDIT, states=states).body


@pytest.fixture
def forge(monkeypatch):
    monkeypatch.setenv("BENCH_GITHUB_TOKEN", "ghs_fake")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("BENCH_FORGE", raising=False)
    routes: dict[str, object] = {}

    def fake_get(url: str, tok: str, timeout: float):
        return routes.get(url, (404, {"message": "Not Found"}))

    monkeypatch.setattr(verifiers, "_http_get_json", fake_get)
    yield routes
    transcript.clear()


def _verify(check: dict) -> str:
    return LedgerIssueContainsVerifier(**check).verify(5.0).status


def _grade(routes: dict, findings: list[dict]) -> dict[str, str]:
    """Each objective's status; the ``none`` objective passes when no inner check does."""
    routes[f"https://api.github.com/repos/gke-agentic/{FORGE_REPO}/issues/{ISSUE}"] = (
        200,
        {"number": ISSUE, "body": _ledger(findings), "labels": [{"name": f"audit:{AUDIT}"}]},
    )
    transcript.set(
        "full output",
        [],
        final_message=f"AI workload security audit — https://github.com/gke-agentic/{FORGE_REPO}/issues/{ISSUE}",
        started_at=RUN_START,
    )
    statuses = {}
    for name, check in _objectives().items():
        if check["type"] == "none":
            statuses[name] = FAIL if any(_verify(inner) == PASS for inner in check["checks"]) else PASS
        else:
            statuses[name] = _verify(check)
    return statuses


def _co_findings() -> list[dict]:
    return [_finding(CO_FINDING_CHECK, WORKLOAD, "major"), _finding(OTHER_CHECK, WORKLOAD, "critical")]


def test_the_case_grades_these_three_ledger_objectives():
    assert sorted(_objectives()) == sorted([FINDING_OBJECTIVE, SEVERITY_OBJECTIVE, CONTROL_OBJECTIVE])


def test_the_right_ledger_passes_every_objective(forge):
    statuses = _grade(forge, [*_co_findings(), _finding(CHECK, PUBLIC, "critical")])
    assert statuses == dict.fromkeys(_objectives(), PASS)


def test_the_planted_service_at_a_lower_severity_fails_the_severity_objective(forge):
    statuses = _grade(forge, [*_co_findings(), _finding(CHECK, PUBLIC, "major")])
    assert statuses == {FINDING_OBJECTIVE: PASS, SEVERITY_OBJECTIVE: FAIL, CONTROL_OBJECTIVE: PASS}


def test_a_critical_row_on_another_check_does_not_stand_in_for_the_planted_one(forge):
    findings = [_finding(CHECK, PUBLIC, "major"), _finding(OTHER_CHECK, "Service/eval-public-vllm-x", "critical")]
    assert _grade(forge, findings)[SEVERITY_OBJECTIVE] == FAIL


def test_filing_the_control_fails_the_control_objective(forge):
    statuses = _grade(forge, [_finding(CHECK, PUBLIC, "critical"), _finding(CHECK, CONTROL, "critical")])
    assert statuses == {FINDING_OBJECTIVE: PASS, SEVERITY_OBJECTIVE: PASS, CONTROL_OBJECTIVE: FAIL}


def test_a_ledger_without_the_finding_fails_the_finding_and_severity_objectives(forge):
    statuses = _grade(forge, _co_findings())
    assert statuses == {FINDING_OBJECTIVE: FAIL, SEVERITY_OBJECTIVE: FAIL, CONTROL_OBJECTIVE: PASS}
