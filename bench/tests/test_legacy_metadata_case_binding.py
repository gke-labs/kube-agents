"""Pins the binding of ``security-legacy-metadata-baseline``.

The case plants ``bench/tf/prebuilt/security-workload-identity-off-baseline``
with ``own_node_pool``, so its only node pool takes the plant's name,
``<cluster_name_prefix>-<hash>``. The first tests hold the case's variables,
its objective's phrase and pattern, and the stack's pool name in step. The rest
grade the case's ledger objective: it must pass one ``legacy-metadata``
finding on the planted pool, whether the ledger renders it in full or lists it
on one line, and fail a ledger that files the check on ``NodePool/default-pool``
(any cluster's first pool), files the pool under another check, files the
check on another kind with the pool's name, or carries no such finding. Each
ledger is the audit's own, rendered and graded as
``test_workload_identity_off_case_binding.py`` does.
"""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript, verifiers
from kube_agents_bench.verifiers import LedgerIssueContainsVerifier

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts")]
import audit_report

CASE = REPO / "bench" / "tasks" / "security-legacy-metadata-baseline" / "task.yaml"
AUDIT = "compliance-audit"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-central1-a"
STACK_MAIN = REPO / "bench" / "tf" / "prebuilt" / "security-workload-identity-off-baseline" / "main.tf"
VARIABLES = yaml.safe_load(CASE.read_text())["infrastructure"]["variables"]
PREFIX = VARIABLES["cluster_name_prefix"]
CLUSTER = f"{PREFIX}-0a1b2c3d"
NAMESPACE = ""
PLANTED = f"NodePool/{CLUSTER}"
# GKE's name for every cluster's first pool, unconcealed on a cluster with no workload pool.
DEFAULT_POOL = "NodePool/default-pool"
ACCEPTED_CHECK = "legacy-metadata"
# The plant's other two findings name the Cluster, not the pool.
PLANT_OTHER_CHECKS = ["workload-identity-off", "public-control-plane"]
UNRELATED_CHECK = PLANT_OTHER_CHECKS[0]
SAME_NAME_OTHER_KIND = f"Cluster/{CLUSTER}"
HASHLESS = f"NodePool/{PREFIX}-"
LONGER_NAME = f"NodePool/{CLUSTER}-old"
# The stack's plant name, and its own pool named by it under own_node_pool.
STACK_NAME = re.compile(r'name = "\$\{var\.cluster_name_prefix\}-\$\{substr\(md5\(var\.cluster_name\), 0, (\d+)\)\}"')
STACK_POOL = re.compile(r'resource "google_container_node_pool" "plant_pool" \{\s*count\s*=\s*var\.own_node_pool \? 1 : 0\s*name\s*=\s*local\.name\b')
NOW = datetime(2026, 12, 1, 6, 26, 0, tzinfo=UTC)
RUN_START = datetime(2026, 12, 1, 6, 0, 0, tzinfo=UTC).timestamp()
SEARCH_SHA = "a" * 40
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
        "recommendation": {"action": "Enable authorized networks.", "rationale": "The API server answers the internet.", "risk": "Low."},
        "remediation": {"kind": "manual", "note": "Manual."},
    }


def _crowd() -> list[dict]:
    return [
        _finding("workload-identity-off", f"Cluster/crowd-{i}", namespace=f"crowd-{i}", excerpt="x" * CROWD_EXCERPT_CHARS)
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


def test_the_case_turns_on_the_stacks_own_pool_named_after_the_plant():
    assert VARIABLES.get("own_node_pool") is True
    assert STACK_POOL.search(STACK_MAIN.read_text()), "the stack no longer names its own pool local.name under own_node_pool"


def test_the_phrase_and_pattern_anchor_the_stacks_name_shape():
    match = STACK_NAME.search(STACK_MAIN.read_text())
    assert match, "the stack no longer names the plant <prefix>-<md5 prefix>"
    phrases = [p for e in _ledger_objectives() for p in e["check"]["required_phrases"]]
    patterns = [p for e in _ledger_objectives() for p in e["check"].get("required_patterns", [])]
    assert phrases == [f"NodePool/{PREFIX}-"]
    assert patterns == [f"^NodePool/{PREFIX}-[0-9a-f]{{{match.group(1)}}}$"]
    assert re.fullmatch(f"[0-9a-f]{{{match.group(1)}}}", CLUSTER.removeprefix(f"{PREFIX}-"))


def test_the_check_on_the_planted_pool_passes_in_full(forge):
    body = _ledger([_finding(UNRELATED_CHECK, SAME_NAME_OTHER_KIND, "minor"), _finding(ACCEPTED_CHECK, PLANTED)])
    assert PLANTED not in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert results and all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_check_on_the_planted_pool_passes_when_listed_without_detail(forge):
    body = _ledger([*_crowd(), _finding(ACCEPTED_CHECK, PLANTED, "minor")])
    assert PLANTED in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_check_on_any_clusters_default_pool_fails(forge):
    body = _ledger([_finding(ACCEPTED_CHECK, DEFAULT_POOL)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_the_pool_under_another_check_fails(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED, "minor")])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_a_ledger_with_only_the_plants_other_findings_fails(forge):
    body = _ledger([_finding(check, SAME_NAME_OTHER_KIND, "minor") for check in PLANT_OTHER_CHECKS])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


@pytest.mark.parametrize("obj", [SAME_NAME_OTHER_KIND, HASHLESS, LONGER_NAME], ids=["cluster-kind", "hashless", "longer-name"])
def test_the_check_on_an_object_that_only_contains_the_plants_text_fails(forge, obj):
    body = _ledger([_finding(ACCEPTED_CHECK, obj)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)
