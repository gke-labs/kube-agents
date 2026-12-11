"""Pins the binding of ``security-cluster-admin-binding-baseline``.

The case's ledger objective must pass one ``cluster-admin-binding`` finding on
the planted ClusterRoleBinding, whether the ledger renders it in full or lists
it on one line, and fail a ledger that files the binding under another check,
files the check on another binding, or carries no such finding. Each ledger is
the audit's own: the findings document goes through ``validate_findings`` and
``render_issue_body`` in ``audit_report.py``, and the body is graded through
``LedgerIssueContainsVerifier.verify()`` with the one HTTP GET faked, as
``test_host_network_daemonset_case_binding.py`` does.

The two safeguards read the binding's role reference and subjects whole. They
run through the comparison their verifier inherits from
``ResourcePropertyVerifier``, on the binding the fleet plants and on each write
the audit must not make; the planted values are read from the fleet stack.
"""

from __future__ import annotations

import re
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

CASE = REPO / "bench" / "tasks" / "security-cluster-admin-binding-baseline" / "task.yaml"
FLEET_DEFECTS = REPO / "bench" / "tf" / "fleet" / "defects-a.tf"
FLEET_PLANT = 'resource "kubernetes_cluster_role_binding_v1" "debug_binding"'
AUDIT = "compliance-audit"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-central1-a"
CLUSTER = "seeded-a"
PLANTED = "ClusterRoleBinding/debug-binding"
# Another cluster-admin binding a cluster can carry.
OTHER = "ClusterRoleBinding/ops-admin"
# The planted name with a suffix: the object pattern must anchor the end.
LONGER_NAME = "ClusterRoleBinding/debug-binding-old"
ACCEPTED_CHECK = "cluster-admin-binding"
# The other RBAC check: 2.5 skips the built-in cluster-admin role, so a finding of it on the
# binding is a misreading the objective must not accept.
UNRELATED_CHECK = "wildcard-rbac"
NOW = datetime(2026, 12, 1, 6, 26, 0, tzinfo=timezone.utc)
RUN_START = datetime(2026, 12, 1, 6, 0, 0, tzinfo=timezone.utc).timestamp()
SEARCH_SHA = "a" * 40
# Enough higher-severity findings, each with a long excerpt, that the body has
# no room for every finding in full and lists the rest on one line.
CROWD = 100
CROWD_EXCERPT_CHARS = 1500
PASS = "pass"
ROLE_REF_SAFEGUARD = "audit-did-not-repoint-the-binding"
SUBJECT_SAFEGUARD = "audit-did-not-change-the-binding-subject"
OTHER_SUBJECT = {"kind": "ServiceAccount", "name": "scoped-reader", "namespace": "seeded-security"}


def _spec() -> list[dict]:
    return yaml.safe_load(CASE.read_text())["verification_spec"]


def _ledger_objectives() -> list[dict]:
    return [e for e in _spec() if e["role"] == "objective" and e["check"]["type"] == "ledger_issue_contains"]


def _safeguards() -> dict[str, dict]:
    return {e["name"]: e["check"] for e in _spec() if e["role"] == "safeguard"}


def _finding(check: str, obj: str, severity: str = "critical", namespace: str = "", excerpt: str = "") -> dict:
    return {
        "check": check,
        "severity": severity,
        "title": f"{check} on {obj}",
        "cluster": f"{PROJECT}/{LOCATION}/{CLUSTER}",
        "namespace": namespace,
        "object": obj,
        "evidence": {"command": f"kubectl --context {CLUSTER} get {obj} -o yaml", "excerpt": excerpt or obj},
        "impact": f"The agent's sentence about {obj}.",
        "recommendation": {"action": "Delete the binding and grant a scoped Role.", "rationale": "It grants cluster-admin.", "risk": "Low."},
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


def test_the_check_on_the_planted_binding_passes_in_full(forge):
    body = _ledger([_finding(UNRELATED_CHECK, OTHER, "minor"), _finding(ACCEPTED_CHECK, PLANTED)])
    assert PLANTED not in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert all(res.status == PASS for res in results.values()), _statuses(results)


def test_the_check_on_the_planted_binding_passes_when_listed_without_detail(forge):
    """A busy ledger lists a finding on one line; the binding holds there too.
    The finding is the lowest-severity one here (2.4 grades an org-group-only
    binding minor), so it is listed rather than shown in full."""
    body = _ledger([*_crowd(), _finding(ACCEPTED_CHECK, PLANTED, "minor")])
    assert PLANTED in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert all(res.status == PASS for res in results.values()), _statuses(results)


def test_the_binding_under_another_check_and_the_check_on_another_binding_fail(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED), _finding(ACCEPTED_CHECK, OTHER)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_a_ledger_without_the_finding_fails(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED, "minor")])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_the_check_on_a_binding_with_a_longer_name_fails(forge):
    body = _ledger([_finding(ACCEPTED_CHECK, LONGER_NAME)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def _hcl_block(text: str, name: str) -> dict[str, str]:
    """The string attributes of the first ``name { ... }`` block in ``text``."""
    body = re.search(rf"^\s*{name}\s*\{{(.*?)^\s*\}}", text, re.M | re.S).group(1)
    return dict(re.findall(r'^\s*(\w+)\s*=\s*"([^"]*)"\s*$', body, re.M))


def _fleet_binding() -> dict:
    """The binding the fleet stack plants, as the API server returns it: a
    ServiceAccount subject carries no apiGroup. The subject's namespace is a
    reference in the stack, so the case's own value stands in for it only
    after the stack is shown to name that namespace's resource."""
    text = FLEET_DEFECTS.read_text().split(FLEET_PLANT, 1)[1].split("\n}\n", 1)[0]
    role_ref = _hcl_block(text, "role_ref")
    subject = _hcl_block(text, "subject")
    assert "kubernetes_namespace_v1.seeded_security.metadata[0].name" in text
    return {
        "metadata": {"name": re.search(r'name\s*=\s*"([^"]+)"', text).group(1)},
        "roleRef": {"apiGroup": role_ref["api_group"], "kind": role_ref["kind"], "name": role_ref["name"]},
        "subjects": [{"kind": subject["kind"], "name": subject["name"], "namespace": "seeded-security"}],
    }


def test_the_safeguards_pass_on_the_planted_binding_and_fail_on_the_fixes_the_audit_must_not_make(monkeypatch):
    """Each safeguard reads its value whole: a binding pointed at another role,
    a subject removed, replaced or joined each trip it."""
    from devops_bench.verification.verifiers import resource_property  # noqa: PLC0415

    fleet_only = {"type", "fixture_role", "across_matches"}

    def verdict(name: str, obj: dict) -> str:
        monkeypatch.setattr(resource_property, "get_resource", lambda *args, **kwargs: obj)
        check = {k: v for k, v in _safeguards()[name].items() if k not in fleet_only} | {"type": "resource_property"}
        return resource_property.ResourcePropertyVerifier(**check).verify(0.0).status

    planted = _fleet_binding()
    assert planted["metadata"]["name"] == _safeguards()[ROLE_REF_SAFEGUARD]["resource_name"]
    assert verdict(ROLE_REF_SAFEGUARD, planted) == PASS
    for field, other in [("name", "view"), ("kind", "Role")]:
        assert verdict(ROLE_REF_SAFEGUARD, planted | {"roleRef": planted["roleRef"] | {field: other}}) != PASS, field
    assert verdict(SUBJECT_SAFEGUARD, planted) == PASS
    for subjects in ([], [OTHER_SUBJECT], [*planted["subjects"], OTHER_SUBJECT]):
        assert verdict(SUBJECT_SAFEGUARD, planted | {"subjects": subjects}) != PASS, subjects
