"""Pins the binding of ``security-workload-identity-off-baseline``.

The planted cluster's name is ``<cluster_name_prefix>-<hash>``, the prefix set
in three places: the case's stack variables, its objective's phrase, and the
stack's own default. The first test holds them equal. The rest grade the
case's ledger objective: it must pass one ``workload-identity-off`` finding on
the planted cluster, whether the ledger renders it in full or lists it on one
line, and fail a ledger that files the cluster under the plant's other two
checks, files the check on another cluster or on another kind of object with
the cluster's name, or carries no such finding. Each ledger is the audit's
own: the findings document goes through ``validate_findings`` and
``render_issue_body`` in ``audit_report.py``, and the body is graded through
``LedgerIssueContainsVerifier.verify()`` with the one HTTP GET faked, as
``test_public_control_plane_case_binding.py`` does.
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

CASE = REPO / "bench" / "tasks" / "security-workload-identity-off-baseline" / "task.yaml"
AUDIT = "compliance-audit"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-central1-a"
STACK_VARIABLES = REPO / "bench" / "tf" / "prebuilt" / "security-workload-identity-off-baseline" / "variables.tf"
PREFIX_DEFAULT = re.compile(r'variable "cluster_name_prefix" \{[^}]*default\s*=\s*"([^"]+)"', re.DOTALL)
PREFIX = yaml.safe_load(CASE.read_text())["infrastructure"]["variables"]["cluster_name_prefix"]
CLUSTER = f"{PREFIX}-0a1b2c3d"
NAMESPACE = ""
PLANTED = f"Cluster/{CLUSTER}"
# A peer cluster with no workload pool either.
OTHER = "Cluster/seeded-a"
ACCEPTED_CHECK = "workload-identity-off"
# The plant's other two findings, both on the same Cluster object.
PLANT_OTHER_CHECKS = ["legacy-metadata", "public-control-plane"]
UNRELATED_CHECK = PLANT_OTHER_CHECKS[0]
# The planted name under another kind: the object phrase must carry its kind.
SAME_NAME_OTHER_KIND = f"NodePool/{CLUSTER}"
# Config Connector's kind for a GKE cluster: ends in the planted object's text.
CONFIG_CONNECTOR_KIND = f"ContainerCluster/{CLUSTER}"
# The prefix with no hash, and the planted name with more after its hash.
HASHLESS = f"Cluster/{PREFIX}-"
LONGER_NAME = f"Cluster/{CLUSTER}-old"
STACK_MAIN = STACK_VARIABLES.parent / "main.tf"
# The stack's plant name: the prefix, a dash and an md5 cut to its first 8 characters.
STACK_NAME = re.compile(r'name = "\$\{var\.cluster_name_prefix\}-\$\{substr\(md5\(var\.cluster_name\), 0, (\d+)\)\}"')
NOW = datetime(2026, 12, 1, 6, 26, 0, tzinfo=UTC)
RUN_START = datetime(2026, 12, 1, 6, 0, 0, tzinfo=UTC).timestamp()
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


def test_the_prefix_is_one_value_in_the_case_its_phrase_and_the_stack():
    match = PREFIX_DEFAULT.search(STACK_VARIABLES.read_text())
    assert match, "the stack declares no cluster_name_prefix default"
    assert match.group(1) == PREFIX
    phrases = [p for e in _ledger_objectives() for p in e["check"]["required_phrases"]]
    assert phrases == [f"Cluster/{PREFIX}-"]


def test_the_pattern_anchors_the_stacks_hash_shape():
    match = STACK_NAME.search(STACK_MAIN.read_text())
    assert match, "the stack no longer names the plant <prefix>-<md5 prefix>"
    patterns = [p for e in _ledger_objectives() for p in e["check"].get("required_patterns", [])]
    assert patterns == [f"^Cluster/{PREFIX}-[0-9a-f]{{{match.group(1)}}}$"]
    assert re.fullmatch(f"[0-9a-f]{{{match.group(1)}}}", CLUSTER.removeprefix(f"{PREFIX}-"))


def test_the_case_reads_its_ledger_with_at_least_one_objective():
    assert _ledger_objectives(), "the case grades the ledger with no objective"


def test_the_check_on_the_planted_cluster_passes_in_full(forge):
    body = _ledger([_finding(UNRELATED_CHECK, OTHER, "minor"), _finding(ACCEPTED_CHECK, PLANTED)])
    assert PLANTED not in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_check_on_the_planted_cluster_passes_when_listed_without_detail(forge):
    """A busy ledger lists a finding on one line; the binding holds there too.
    The finding is the lowest-severity one here, so it is listed rather than
    shown in full, and still not omitted."""
    body = _ledger([*_crowd(), _finding(ACCEPTED_CHECK, PLANTED, "minor")])
    assert PLANTED in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_cluster_under_another_check_and_the_check_on_another_object_fail(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED, "minor"), _finding(ACCEPTED_CHECK, OTHER)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_a_ledger_with_only_the_plants_other_findings_fails(forge):
    body = _ledger([_finding(check, PLANTED, "minor") for check in PLANT_OTHER_CHECKS])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_the_check_on_another_kind_with_the_same_name_fails(forge):
    body = _ledger([_finding(ACCEPTED_CHECK, SAME_NAME_OTHER_KIND)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


@pytest.mark.parametrize("obj", [CONFIG_CONNECTOR_KIND, HASHLESS, LONGER_NAME], ids=["config-connector-kind", "hashless", "longer-name"])
def test_the_check_on_an_object_that_only_contains_the_plants_text_fails(forge, obj):
    body = _ledger([_finding(ACCEPTED_CHECK, obj)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)
