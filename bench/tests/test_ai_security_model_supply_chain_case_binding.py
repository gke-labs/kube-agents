"""Pins the ledger binding of ``ai-security-model-supply-chain``.

The case grades six ledger objectives on the planted Deployment: a finding of
each of ``model-remote-code-trusted``, ``weights-mount-writable`` and
``model-artifact-unpinned-source``, and each one's row in the findings table at
its severity (``critical``, ``major``, and ``critical`` for the escalated
unpinned source). Each ledger is the audit's own: the findings document goes
through ``validate_findings`` and ``render_issue_body`` in ``audit_report.py``
with a state per finding, as ``finish`` renders it, and the body is graded
through ``LedgerIssueContainsVerifier.verify()`` with the one HTTP GET faked,
as ``test_ai_security_planted_model_audit_case_binding.py`` does.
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

CASE = REPO / "bench" / "tasks" / "ai-security-model-supply-chain" / "task.yaml"
AUDIT = "ai-security-audit"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-east4"
CLUSTER = "platform-agent-host"
NAMESPACE = "eval-ai-defects"
PLANT = "Deployment/eval-remote-code-vllm"
BASE = "Deployment/eval-vllm-serving"
REMOTE_CODE = "model-remote-code-trusted"
WRITABLE = "weights-mount-writable"
UNPINNED = "model-artifact-unpinned-source"
FLOATING = "model-image-floating-tag"
PLAINTEXT = "model-credential-plaintext-env"
# (check, the severity the case requires, its finding objective, its severity objective)
GRADED = (
    (REMOTE_CODE, "critical", "ledger-files-model-remote-code-trusted-on-the-planted-deployment", "remote-code-is-graded-critical"),
    (WRITABLE, "major", "ledger-files-weights-mount-writable-on-the-planted-deployment", "writable-weights-is-graded-major"),
    (UNPINNED, "critical", "ledger-files-model-artifact-unpinned-source-on-the-planted-deployment", "unpinned-source-is-escalated-to-critical"),
)
OPEN_STATE = "open"
NOW = datetime(2026, 12, 1, 6, 26, 0, tzinfo=timezone.utc)
RUN_START = datetime(2026, 12, 1, 6, 0, 0, tzinfo=timezone.utc).timestamp()
PASS = "pass"
FAIL = "fail"


def _objectives() -> dict[str, dict]:
    spec = yaml.safe_load(CASE.read_text())["verification_spec"]
    return {e["name"]: e["check"] for e in spec if e["role"] == "objective"}


def _finding(
    check: str, obj: str, severity: str, project: str = PROJECT, location: str = LOCATION, namespace: str = NAMESPACE
) -> dict:
    return {
        "check": check,
        "severity": severity,
        "title": f"{check} on {obj}",
        "cluster": f"{project}/{location}/{CLUSTER}",
        "namespace": namespace,
        "object": obj,
        "evidence": {"command": f"kubectl --context {CLUSTER} get {obj} -n {namespace} -o yaml", "excerpt": "server"},
        "impact": f"The agent's sentence about {obj}.",
        "recommendation": {"action": "Fix the container.", "rationale": "It is exposed.", "risk": "Low."},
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
    return [_finding(FLOATING, PLANT, "minor"), _finding(FLOATING, BASE, "minor"), _finding(PLAINTEXT, BASE, "major")]


def _right() -> list[dict]:
    return [_finding(check, PLANT, severity) for check, severity, _, _ in GRADED]


def test_the_case_grades_these_six_ledger_objectives():
    assert sorted(_objectives()) == sorted(name for g in GRADED for name in g[2:])


def test_the_right_ledger_passes_every_objective(forge):
    assert _grade(forge, [*_co_findings(), *_right()]) == dict.fromkeys(_objectives(), PASS)


@pytest.mark.parametrize("missing", GRADED, ids=[g[0] for g in GRADED])
def test_a_missing_check_fails_its_two_objectives_only(forge, missing):
    findings = [f for f in _right() if f["check"] != missing[0]]
    expected = dict.fromkeys(_objectives(), PASS)
    expected[missing[2]] = expected[missing[3]] = FAIL
    assert _grade(forge, [*_co_findings(), *findings]) == expected


def test_an_unescalated_unpinned_source_fails_the_escalation_objective(forge):
    findings = [f if f["check"] != UNPINNED else _finding(UNPINNED, PLANT, "major") for f in _right()]
    statuses = _grade(forge, [*_co_findings(), *findings])
    assert [n for n, s in statuses.items() if s == FAIL] == ["unpinned-source-is-escalated-to-critical"]


def test_the_findings_on_the_base_workload_do_not_stand_in_for_the_plant(forge):
    findings = [_finding(check, BASE, severity) for check, severity, _, _ in GRADED]
    assert set(_grade(forge, [*_co_findings(), *findings]).values()) == {FAIL}


# Every published id is clipped, by an amount that depends on the project and
# location; the severity patterns must still find the plant's row.
@pytest.mark.parametrize(
    ("project", "location"),
    [("p", "x"), ("kube-agents-evals-36", "us-east4"), ("a-thirty-character-project-id0", "northamerica-northeast1")],
)
def test_the_severity_rows_are_found_however_far_the_id_is_clipped(forge, project, location):
    findings = [_finding(check, PLANT, severity, project, location) for check, severity, _, _ in GRADED]
    statuses = _grade(forge, findings)
    assert {g[3]: statuses[g[3]] for g in GRADED} == dict.fromkeys((g[3] for g in GRADED), PASS)


def test_the_plant_name_in_another_namespace_does_not_stand_in_for_the_plant(forge):
    """The severity patterns anchor the plant's namespace segment."""
    findings = [_finding(check, PLANT, severity, namespace="eval-other") for check, severity, _, _ in GRADED]
    statuses = _grade(forge, [*_co_findings(), *findings])
    assert {g[3]: statuses[g[3]] for g in GRADED} == dict.fromkeys((g[3] for g in GRADED), FAIL)
