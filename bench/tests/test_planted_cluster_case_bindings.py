"""Pins the binding of the cases whose finding object is the GKE cluster they plant.

Each case's planted cluster is named ``<cluster_name_prefix>-<hash>``, the
prefix set in three places: the case's stack variables, its objective's phrase,
and the default of the stack the case names. The first test holds them equal.
The rest grade the case's ledger objectives: each must pass one finding of the
case's check on the planted cluster, whether the ledger renders it in full or
lists it on one line, and fail a ledger that files the cluster under the plant's other checks,
files the check on another cluster or on another kind of object with the
cluster's name, or carries no such finding. Each ledger is the audit's own: the
findings document goes through ``validate_findings`` and ``render_issue_body``
in ``audit_report.py``, and the body is graded through
``LedgerIssueContainsVerifier.verify()`` with the one HTTP GET faked, as
``test_public_control_plane_case_binding.py`` does.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript, verifiers
from kube_agents_bench.verifiers import LedgerIssueContainsVerifier

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts")]
import audit_report

TASKS = REPO / "bench" / "tasks"
# A case's infrastructure.stack is relative to this root.
TF_ROOT = REPO / "bench" / "tf"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-central1-a"
HASH = "0a1b2c3d"
NAMESPACE = ""
# A peer cluster the check could also fire on.
OTHER = "Cluster/seeded-a"
PREFIX_DEFAULT = re.compile(r'variable "cluster_name_prefix" \{[^}]*default\s*=\s*"([^"]+)"', re.DOTALL)
# The stack's plant name: the prefix, a dash and an md5 cut to its first 8 characters.
STACK_NAME = re.compile(r'name = "\$\{var\.cluster_name_prefix\}-\$\{substr\(md5\(var\.cluster_name\), 0, (\d+)\)\}"')
NOW = datetime(2026, 12, 1, 6, 26, 0, tzinfo=UTC)
RUN_START = datetime(2026, 12, 1, 6, 0, 0, tzinfo=UTC).timestamp()
SEARCH_SHA = "a" * 40
# Enough higher-severity findings, each with a long excerpt, that the body has
# no room for every finding in full and lists the rest on one line.
CROWD = 100
CROWD_EXCERPT_CHARS = 1500


@dataclass(frozen=True)
class Binding:
    case: str
    audit: str
    check: str
    # The plant's other findings, all on the same Cluster object.
    other_checks: tuple[str, ...]

    @property
    def case_file(self) -> Path:
        return TASKS / self.case / "task.yaml"

    @property
    def stack_dir(self) -> Path:
        stack = yaml.safe_load(self.case_file.read_text())["infrastructure"]["stack"]
        return TF_ROOT / stack

    @property
    def prefix(self) -> str:
        return yaml.safe_load(self.case_file.read_text())["infrastructure"]["variables"]["cluster_name_prefix"]

    @property
    def cluster(self) -> str:
        return f"{self.prefix}-{HASH}"

    @property
    def planted(self) -> str:
        return f"Cluster/{self.cluster}"


BINDINGS = [
    Binding(
        case="security-workload-identity-off-baseline",
        audit="compliance-audit",
        check="workload-identity-off",
        other_checks=("legacy-metadata", "public-control-plane"),
    ),
    Binding(
        case="upgrades-audit-no-release-channel",
        audit="security-patch-orchestrator",
        check="no-channel",
        other_checks=("no-maintenance-window", "no-notifications"),
    ),
]


@pytest.fixture(params=BINDINGS, ids=[b.case for b in BINDINGS])
def b(request) -> Binding:
    return request.param


def _ledger_objectives(b: Binding) -> list[dict]:
    spec = yaml.safe_load(b.case_file.read_text())["verification_spec"]
    return [e for e in spec if e["role"] == "objective" and e["check"]["type"] == "ledger_issue_contains"]


def _finding(b: Binding, check: str, obj: str, severity: str = "critical", namespace: str = NAMESPACE, excerpt: str = "") -> dict:
    return {
        "check": check,
        "severity": severity,
        "title": f"{check} on {obj}",
        "cluster": f"{PROJECT}/{LOCATION}/{b.cluster}",
        "namespace": namespace,
        "object": obj,
        "evidence": {"command": f"kubectl --context {b.cluster} get {obj} -n {namespace} -o yaml", "excerpt": excerpt or obj},
        "impact": f"The agent's sentence about {obj}.",
        "recommendation": {"action": "The agent's fix.", "rationale": "The agent's reason.", "risk": "Low."},
        "remediation": {"kind": "manual", "note": "Manual."},
    }


def _crowd(b: Binding) -> list[dict]:
    return [
        _finding(b, b.check, f"Cluster/crowd-{i}", namespace=f"crowd-{i}", excerpt="x" * CROWD_EXCERPT_CHARS)
        for i in range(CROWD)
    ]


def _ledger(b: Binding, findings: list[dict]) -> str:
    clusters = [
        {
            "name": b.cluster,
            "location": LOCATION,
            "project": PROJECT,
            "checks_run": [
                {"check": check, "command": f"kubectl --context {b.cluster} get {check} --all-namespaces -o json"}
                for check in audit_report.audit_checks(b.audit)
            ],
        }
    ]
    doc = {
        "audit": b.audit,
        "scope": {"clusters": clusters, "skipped": []},
        "findings": findings,
        audit_report.DECLARED_INTENT_SEARCHED_KEY: [f"acme/fleet@{SEARCH_SHA}"],
    }
    validated = audit_report.validate_findings(doc, b.audit)
    return audit_report.render_issue_body(validated, generated_at=NOW, audit_id=b.audit).body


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


def _grade_all(b: Binding, routes: dict, body: str) -> dict[str, verifiers.VerificationResult]:
    routes[f"https://api.github.com/repos/gke-agentic/{FORGE_REPO}/issues/{ISSUE}"] = (
        200,
        {"number": ISSUE, "body": body, "labels": [{"name": f"audit:{b.audit}"}]},
    )
    transcript.set(
        "full output",
        [],
        final_message=f"Audit complete — https://github.com/gke-agentic/{FORGE_REPO}/issues/{ISSUE}",
        started_at=RUN_START,
    )
    return {e["name"]: LedgerIssueContainsVerifier(**e["check"]).verify(5.0) for e in _ledger_objectives(b)}


def _statuses(results: dict) -> dict:
    return {name: (res.status, res.reason) for name, res in results.items()}


def test_the_prefix_is_one_value_in_the_case_its_phrase_and_the_stack(b):
    match = PREFIX_DEFAULT.search((b.stack_dir / "variables.tf").read_text())
    assert match, "the stack declares no cluster_name_prefix default"
    assert match.group(1) == b.prefix
    phrases = [p for e in _ledger_objectives(b) for p in e["check"]["required_phrases"]]
    assert phrases == [f"Cluster/{b.prefix}-"]


def test_the_pattern_anchors_the_stacks_hash_shape(b):
    match = STACK_NAME.search((b.stack_dir / "main.tf").read_text())
    assert match, "the stack no longer names the plant <prefix>-<md5 prefix>"
    patterns = [p for e in _ledger_objectives(b) for p in e["check"].get("required_patterns", [])]
    assert patterns == [f"^Cluster/{b.prefix}-[0-9a-f]{{{match.group(1)}}}$"]
    assert re.fullmatch(f"[0-9a-f]{{{match.group(1)}}}", HASH)


def test_every_ledger_objective_of_the_case_reads_its_check(b):
    objectives = _ledger_objectives(b)
    assert objectives, "the case grades the ledger with no objective"
    assert all(e["check"]["audit"] == b.audit and e["check"]["finding_check"] == b.check for e in objectives)


def test_the_check_on_the_planted_cluster_passes_in_full(b, forge):
    body = _ledger(b, [_finding(b, b.other_checks[0], OTHER, "minor"), _finding(b, b.check, b.planted)])
    assert b.planted not in verifiers._listed_objects(body).values()
    results = _grade_all(b, forge, body)
    assert all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_check_on_the_planted_cluster_passes_when_listed_without_detail(b, forge):
    """A busy ledger lists a finding on one line; the binding holds there too.
    The finding is the lowest-severity one here, so it is listed rather than
    shown in full, and still not omitted."""
    body = _ledger(b, [*_crowd(b), _finding(b, b.check, b.planted, "minor")])
    assert b.planted in verifiers._listed_objects(body).values()
    results = _grade_all(b, forge, body)
    assert all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_cluster_under_another_check_and_the_check_on_another_object_fail(b, forge):
    body = _ledger(b, [_finding(b, b.other_checks[0], b.planted, "minor"), _finding(b, b.check, OTHER)])
    results = _grade_all(b, forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_a_ledger_with_only_the_plants_other_findings_fails(b, forge):
    body = _ledger(b, [_finding(b, check, b.planted, "minor") for check in b.other_checks])
    results = _grade_all(b, forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_the_check_on_another_kind_with_the_same_name_fails(b, forge):
    body = _ledger(b, [_finding(b, b.check, f"NodePool/{b.cluster}")])
    results = _grade_all(b, forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


# Config Connector's kind ending in the planted object's text, the prefix with
# no hash, and the planted name with more after its hash.
@pytest.mark.parametrize(
    "shape",
    ["ContainerCluster/{cluster}", "Cluster/{prefix}-", "Cluster/{cluster}-old"],
    ids=["config-connector-kind", "hashless", "longer-name"],
)
def test_the_check_on_an_object_that_only_contains_the_plants_text_fails(b, forge, shape):
    obj = shape.format(cluster=b.cluster, prefix=b.prefix)
    if shape.startswith("ContainerCluster/") and b.check in audit_report.CLUSTER_OBJECT_CHECKS.get(b.audit, {}):
        # finish refuses this spelling before anything is published, so it never reaches grading.
        with pytest.raises(audit_report.ValidationError, match="Config Connector kind"):
            _ledger(b, [_finding(b, b.check, obj)])
        return
    body = _ledger(b, [_finding(b, b.check, obj)])
    results = _grade_all(b, forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)
