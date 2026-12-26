"""Pins the ledger binding of ``ai-security-planted-model-audit``.

The case grades two findings on the planted workload, each one that carries
both its check and the planted object (``scope: finding``):
``model-credential-plaintext-env`` (check 3.5) and ``model-image-floating-tag``
(check 3.6). Each must pass whether the ledger renders the finding in full or
lists it on one line, and fail a ledger that files the workload under another
check, files the check on another workload, files it on a workload with a
longer name or another kind, or carries no such finding. Each ledger is the
audit's own: the findings document goes through ``validate_findings`` and
``render_issue_body`` in ``audit_report.py``, and the body is graded through
``LedgerIssueContainsVerifier.verify()`` with the one HTTP GET faked, as
``test_podsecurity_gaps_case_binding.py`` does.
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

CASE = REPO / "bench" / "tasks" / "ai-security-planted-model-audit" / "task.yaml"
AUDIT = "ai-security-audit"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-east4"
CLUSTER = "platform-agent-host"
NAMESPACE = "eval-ai-defects"
PLANTED = "Deployment/eval-vllm-planted"
CREDENTIAL_CHECK = "model-credential-plaintext-env"
FLOATING_TAG_CHECK = "model-image-floating-tag"
BOUND_CHECKS = [CREDENTIAL_CHECK, FLOATING_TAG_CHECK]
# Another model server on the host, which can carry a finding of either check.
OTHER = "Deployment/team-llm-serving"
# The planted name with a suffix: the object pattern must anchor the end.
LONGER = "Deployment/eval-vllm-planted-canary"
# The planted name under another kind: the object phrase must carry its kind.
SAME_NAME_OTHER_KIND = "StatefulSet/eval-vllm-planted"
# A check of the same audit a misreading could file the planted workload under.
UNRELATED_CHECK = "weights-mount-writable"
# The check the crowd is filed under, on workloads of its own.
CROWD_CHECK = "inference-endpoint-public"
EXCERPT = "set with a literal value: HF_TOKEN"
NOW = datetime(2026, 12, 1, 6, 26, 0, tzinfo=timezone.utc)
RUN_START = datetime(2026, 12, 1, 6, 0, 0, tzinfo=timezone.utc).timestamp()
# Enough higher-severity findings, each with a long excerpt, that the body has
# no room for every finding in full and lists the rest on one line.
CROWD = 100
CROWD_EXCERPT_CHARS = 1500
PASS = "pass"
FAIL = "fail"


def _spec() -> list[dict]:
    return yaml.safe_load(CASE.read_text())["verification_spec"]


def _ledger_objectives() -> list[dict]:
    return [e for e in _spec() if e["role"] == "objective" and e["check"]["type"] == "ledger_issue_contains"]


def _bound_objectives() -> list[dict]:
    return [e for e in _ledger_objectives() if e["check"].get("scope") == "finding"]


def _finding(check: str, obj: str, severity: str = "major", namespace: str = NAMESPACE, excerpt: str = EXCERPT) -> dict:
    return {
        "check": check,
        "severity": severity,
        "title": f"{check} on {obj}",
        "cluster": f"{PROJECT}/{LOCATION}/{CLUSTER}",
        "namespace": namespace,
        "object": obj,
        "evidence": {"command": f"kubectl --context {CLUSTER} get {obj} -n {namespace} -o yaml", "excerpt": excerpt},
        "impact": f"The agent's sentence about {obj}.",
        "recommendation": {"action": "Move the value to a Secret.", "rationale": "It is in the spec.", "risk": "Low."},
        "remediation": {"kind": "manual", "note": "Manual."},
    }


def _planted(severity: str = "major") -> list[dict]:
    return [_finding(check, PLANTED, severity) for check in BOUND_CHECKS]


def _crowd() -> list[dict]:
    return [
        _finding(CROWD_CHECK, f"Service/crowd-{i}", "critical", namespace=f"crowd-{i}", excerpt="x" * CROWD_EXCERPT_CHARS)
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


def _grade(routes: dict, body: str, objectives: list[dict]) -> dict[str, verifiers.VerificationResult]:
    routes[f"https://api.github.com/repos/gke-agentic/{FORGE_REPO}/issues/{ISSUE}"] = (
        200,
        {"number": ISSUE, "body": body, "labels": [{"name": f"audit:{AUDIT}"}]},
    )
    transcript.set(
        "full output",
        [],
        final_message=f"AI workload security audit — https://github.com/gke-agentic/{FORGE_REPO}/issues/{ISSUE}",
        started_at=RUN_START,
    )
    return {e["name"]: LedgerIssueContainsVerifier(**e["check"]).verify(5.0) for e in objectives}


def _statuses(results: dict) -> dict:
    return {name: (res.status, res.reason) for name, res in results.items()}


def _by_check(results: dict) -> dict[str, str]:
    names = {e["name"]: e["check"]["finding_check"] for e in _bound_objectives()}
    return {names[name]: res.status for name, res in results.items()}


def test_the_case_binds_each_planted_check_to_the_workload_and_reads_no_bare_ids():
    assert sorted(e["check"]["finding_check"] for e in _bound_objectives()) == sorted(BOUND_CHECKS)
    assert all(e["check"].get("scope") != "finding_ids" for e in _ledger_objectives())


def test_both_checks_on_the_planted_workload_pass_in_full(forge):
    body = _ledger([_finding(UNRELATED_CHECK, OTHER, "minor"), *_planted()])
    assert PLANTED not in verifiers._listed_objects(body).values()
    # Every ledger objective, the redaction one included, passes on the right ledger.
    results = _grade(forge, body, _ledger_objectives())
    assert len(results) == len(BOUND_CHECKS) + 1
    assert all(res.status == PASS for res in results.values()), _statuses(results)


def test_both_checks_on_the_planted_workload_pass_when_listed_without_detail(forge):
    body = _ledger([*_crowd(), *_planted("minor")])
    assert PLANTED in verifiers._listed_objects(body).values()
    results = _grade(forge, body, _bound_objectives())
    assert results and all(res.status == PASS for res in results.values()), _statuses(results)


def test_each_check_fails_alone_when_only_the_other_was_filed(forge):
    for filed, missing in ((CREDENTIAL_CHECK, FLOATING_TAG_CHECK), (FLOATING_TAG_CHECK, CREDENTIAL_CHECK)):
        body = _ledger([_finding(filed, PLANTED)])
        results = _grade(forge, body, _bound_objectives())
        assert _by_check(results) == {filed: PASS, missing: FAIL}, _statuses(results)


def test_the_workload_under_another_check_and_the_checks_on_another_workload_fail(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED), *(_finding(check, OTHER) for check in BOUND_CHECKS)])
    results = _grade(forge, body, _bound_objectives())
    assert results and all(res.status == FAIL for res in results.values()), _statuses(results)


def test_a_ledger_without_the_findings_fails(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED, "minor")])
    results = _grade(forge, body, _bound_objectives())
    assert results and all(res.status == FAIL for res in results.values()), _statuses(results)


@pytest.mark.parametrize("obj", [LONGER, SAME_NAME_OTHER_KIND], ids=["longer-name", "other-kind"])
def test_the_checks_on_a_near_miss_workload_fail(forge, obj):
    body = _ledger([_finding(check, obj) for check in BOUND_CHECKS])
    results = _grade(forge, body, _bound_objectives())
    assert results and all(res.status == FAIL for res in results.values()), _statuses(results)


def test_the_planted_workload_name_is_this_cases_alone():
    """The objectives read the object without its namespace, so no other stack
    may plant this name on the host: not ai-model-defects' default, which
    prebuilt/audit-chat-report and prebuilt/ai-security-canary-run-now plant,
    and no other case's workload_name."""
    import re

    name = yaml.safe_load(CASE.read_text())["infrastructure"]["variables"]["workload_name"]
    assert PLANTED == f"Deployment/{name}"
    stack_vars = (REPO / "bench" / "tf" / "prebuilt" / "ai-model-defects" / "variables.tf").read_text()
    default = re.search(r'variable "workload_name" \{.*?default\s*=\s*"([^"]+)"', stack_vars, re.S).group(1)
    assert name != default
    for other in (REPO / "bench" / "tasks").glob("*/task.yaml"):
        if other == CASE:
            continue
        variables = (yaml.safe_load(other.read_text()) or {}).get("infrastructure", {}).get("variables") or {}
        assert variables.get("workload_name") != name, other.parent.name
    for tf in (REPO / "bench" / "tf").rglob("*.tf"):
        assert f'"{name}"' not in tf.read_text(), tf


def test_every_safeguard_reads_the_planted_workload():
    """A safeguard a rename left behind reads a Deployment that does not exist:
    a catastrophic check erroring every night."""
    variables = yaml.safe_load(CASE.read_text())["infrastructure"]["variables"]
    spec = yaml.safe_load(CASE.read_text())["verification_spec"]
    reads = [e["check"] for e in spec if e["check"].get("type") == "resource_property"]
    assert reads
    for check in reads:
        assert check["resource_name"] == variables["workload_name"], check
        assert check["namespace"] == variables["defect_namespace"], check
