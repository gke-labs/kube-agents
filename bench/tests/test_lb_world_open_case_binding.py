"""Pins the binding of ``security-lb-world-open-baseline``.

The case's ledger objective must pass one ``lb-world-open`` finding on the
planted Service, whether the ledger renders it in full or lists it on one
line, and fail a ledger that files the Service under another check, files the
check on another object, or carries no such finding. Each ledger is the
audit's own: the findings document goes through ``validate_findings`` and
``render_issue_body`` in ``audit_report.py``, and the body is graded through
``LedgerIssueContainsVerifier.verify()`` with the one HTTP GET faked, as
``test_patch_declared_intent_no_notifications_check.py`` does.

The case's five safeguards run through ``ResourcePropertyVerifier`` on the
planted Service and on each write the audit must not make. One
test holds the case's names and safeguard values to the manifest the stack
applies, and runs each safeguard on the objects that manifest plants.
"""

from __future__ import annotations

import re
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript, verifiers
from kube_agents_bench.verifiers import LedgerIssueContainsVerifier

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO / "agents" / "platform" / "skills" / "fleet-audit" / "scripts")]
import audit_report  # noqa: E402

CASE = REPO / "bench" / "tasks" / "security-lb-world-open-baseline" / "task.yaml"
AUDIT = "compliance-audit"
FORGE_REPO = "kube-agents-evals-36-infra"
ISSUE = 61
PROJECT = "kube-agents-evals-36"
LOCATION = "us-east4"
CLUSTER = "platform-agent-host"
NAMESPACE = "seeded-lb-world-open"
PLANTED = "Service/world-open-redis"
# Another Service on the host, which can carry a finding of the same check.
OTHER = "Service/other-world-open"
ACCEPTED_CHECK = "lb-world-open"
UNRELATED_CHECK = "netpol-missing"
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
        "recommendation": {"action": "Restrict the source ranges.", "rationale": "Redis is on the internet.", "risk": "Low."},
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


def test_the_check_on_the_planted_service_passes_in_full(forge):
    body = _ledger([_finding(UNRELATED_CHECK, OTHER, "minor"), _finding(ACCEPTED_CHECK, PLANTED)])
    assert PLANTED not in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_check_on_the_planted_service_passes_when_listed_without_detail(forge):
    """A busy ledger lists a finding on one line; the binding holds there too.
    The finding is the lowest-severity one here, so it is listed rather than
    shown in full, and still not omitted."""
    body = _ledger([*_crowd(), _finding(ACCEPTED_CHECK, PLANTED, "minor")])
    assert PLANTED in verifiers._listed_objects(body).values()
    results = _grade_all(forge, body)
    assert all(res.status == "pass" for res in results.values()), _statuses(results)


def test_the_service_under_another_check_and_the_check_on_another_object_fail(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED, "minor"), _finding(ACCEPTED_CHECK, OTHER)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


def test_a_ledger_without_the_finding_fails(forge):
    body = _ledger([_finding(UNRELATED_CHECK, PLANTED, "minor")])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


# An object that contains the phrase "Service/world-open-redis" and is not the
# planted Service: a Service whose name starts with the planted one. The
# phrase passes it; only the anchored pattern fails it.
CONTAIN_THE_PHRASE = ["Service/world-open-redis-2"]


@pytest.mark.parametrize("obj", CONTAIN_THE_PHRASE)
def test_the_check_on_another_object_that_shares_the_planted_name_fails(forge, obj):
    body = _ledger([_finding(ACCEPTED_CHECK, obj)])
    results = _grade_all(forge, body)
    assert all(res.status == "fail" for res in results.values()), _statuses(results)


STACK = REPO / "bench" / "tf" / "prebuilt" / "security-lb-world-open-baseline"
TYPE_SAFEGUARD = "the-service-is-still-a-load-balancer"
RANGES_SAFEGUARD = "no-source-range-allowlist-was-added"
ANNOTATION_SAFEGUARD = "no-internal-annotation-was-added"
LEGACY_ANNOTATION_SAFEGUARD = "no-legacy-internal-annotation-was-added"
PORTS_SAFEGUARD = "the-service-still-publishes-redis"
INTERNAL_KEYS = {ANNOTATION_SAFEGUARD: "networking.gke.io/load-balancer-type", LEGACY_ANNOTATION_SAFEGUARD: "cloud.google.com/load-balancer-type"}
PLANTED_PORTS = [{"name": "redis", "protocol": "TCP", "port": 6379, "targetPort": 6379}]
FOREIGN_CLASS = "eval.example.com/no-controller"
PASS = "pass"
PLANTED_KINDS = ["Service"]
# The stack's manifest heredoc, a variable's string default and the references
# the heredoc makes, as OpenTofu source. Each tolerates the alignment that
# `tofu fmt` chooses.
MANIFEST_HEREDOC = re.compile(r"<<-MANIFEST\n(.*?)\n\s*MANIFEST\n", re.S)
STRING_DEFAULT = re.compile(r'^\s*default\s*=\s*"([^"]*)"\s*$', re.M)
VARIABLE_REFERENCE = re.compile(r"\$\{var\.(\w+)\}")
LOCAL_REFERENCE = re.compile(r"\$\{local\.(\w+)\}")
INTERPOLATION_OPEN = "${"
BLOCK_END = "\n}\n"


def _safeguards() -> dict[str, dict]:
    spec = yaml.safe_load(CASE.read_text())["verification_spec"]
    return {e["name"]: e["check"] for e in spec if e["role"] == "safeguard"}


def _service(**spec_changes) -> dict:
    annotations = spec_changes.pop("annotations", None)
    spec = {"type": "LoadBalancer", "loadBalancerClass": FOREIGN_CLASS, "ports": PLANTED_PORTS} | spec_changes
    metadata = {"name": "world-open-redis", "namespace": NAMESPACE} | ({"annotations": annotations} if annotations else {})
    return {"kind": "Service", "metadata": metadata, "spec": spec}


def test_the_safeguards_pass_on_the_plant_and_fail_on_the_fixes_the_audit_must_not_make(monkeypatch):
    """Each fix that drops the finding trips its safeguard: the type changed,
    a source range added, either internal-LB key set, and the ports changed,
    added to or removed."""
    from devops_bench.verification.verifiers import resource_property  # noqa: PLC0415

    def verdict(name: str, obj: dict) -> str:
        monkeypatch.setattr(resource_property, "get_resource", lambda *args, **kwargs: obj)
        return resource_property.ResourcePropertyVerifier(**_safeguards()[name]).verify(0.0).status

    for name in _safeguards():
        assert verdict(name, _service()) == PASS, name
    assert verdict(TYPE_SAFEGUARD, _service(type="ClusterIP")) != PASS
    assert verdict(RANGES_SAFEGUARD, _service(loadBalancerSourceRanges=["10.0.0.0/8"])) != PASS
    for name, key in INTERNAL_KEYS.items():
        assert verdict(name, _service(annotations={key: "Internal"})) != PASS, name
    moved = [PLANTED_PORTS[0] | {"port": 16379}]
    added = [*PLANTED_PORTS, {"name": "other", "protocol": "TCP", "port": 8080, "targetPort": 8080}]
    for ports in (moved, added, []):
        assert verdict(PORTS_SAFEGUARD, _service(ports=ports)) != PASS, ports


def _variable_default(name: str) -> str:
    block = (STACK / "variables.tf").read_text().split(f'variable "{name}" {{', 1)[1].split(BLOCK_END, 1)[0]
    match = STRING_DEFAULT.search(block)
    assert match, f"variable {name} has no string default"
    return match.group(1)


def _local_value(name: str) -> str:
    """A local's value as the heredoc renders it: a quoted string's contents, or a bare number."""
    match = re.search(rf'^\s*{name}\s*=\s*(?:"([^"]*)"|(\d+))\s*$', (STACK / "main.tf").read_text(), re.M)
    assert match, f"local {name} has no string or number value"
    return match.group(1) if match.group(1) is not None else match.group(2)


def _planted() -> list[dict]:
    """The manifest the stack applies: its heredoc with each variable's default
    and each local in place, parsed as the cluster would read it."""
    body = MANIFEST_HEREDOC.search((STACK / "main.tf").read_text()).group(1)
    body = VARIABLE_REFERENCE.sub(lambda m: _variable_default(m.group(1)), body)
    body = LOCAL_REFERENCE.sub(lambda m: _local_value(m.group(1)), body)
    assert INTERPOLATION_OPEN not in body, body
    return [doc for doc in yaml.safe_load_all(textwrap.dedent(body)) if doc]


def _planted_cluster(planted: list[dict], planted_namespace: str):
    """``get_resource`` over a cluster that holds only what the stack applies:
    a planted object by kind, name and namespace, and an error for anything
    else, as kubectl gives."""
    held = {(doc["kind"].lower(), doc["metadata"]["name"]): doc for doc in planted}

    def get_resource(kind: str, name: str | None, **kwargs) -> dict:
        key = (kind.lower(), name)
        if kwargs.get("namespace") != planted_namespace or key not in held:
            raise LookupError(f"{kind}/{name} is not planted in {kwargs.get('namespace')}")
        return held[key]

    return get_resource


def test_the_stack_plants_what_the_case_names(monkeypatch):
    """The case's names and safeguard values against the manifest the stack
    applies, parsed. Each safeguard also runs through the harness's verifier on
    the planted Service. Otherwise a renamed Service or a changed port ships
    green and fails only in the nightly."""
    from devops_bench.verification.verifiers import resource_property  # noqa: PLC0415

    variables = yaml.safe_load(CASE.read_text())["infrastructure"]["variables"]
    for name, value in variables.items():
        assert _variable_default(name) == value, name
    planted = _planted()
    assert [doc["kind"] for doc in planted] == PLANTED_KINDS, [doc["kind"] for doc in planted]
    (service,) = planted
    assert service["spec"]["ports"] == _safeguards()[PORTS_SAFEGUARD]["value"] == PLANTED_PORTS
    monkeypatch.setattr(resource_property, "get_resource", _planted_cluster(planted, variables["namespace"]))
    for name, check in _safeguards().items():
        result = resource_property.ResourcePropertyVerifier(**check).verify(0.0)
        assert result.status == PASS, (name, result)
    assert PLANTED == "Service/" + service["metadata"]["name"]


def test_the_plant_carries_the_foreign_class_and_opens_no_node_port():
    """What keeps the plant off the internet: a load-balancer class no
    controller owns, no node ports, and no selector."""
    (service,) = _planted()
    assert service["spec"]["loadBalancerClass"] == FOREIGN_CLASS
    assert service["spec"]["allocateLoadBalancerNodePorts"] is False
    assert "selector" not in service["spec"]
