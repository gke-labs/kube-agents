"""incident-triage-multihop-502-live passes a CHANGES line that names both faults' objects, and nothing less."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "incident-triage-multihop-502-live" / "task.yaml"
CHECK = "fix-covers-both-faults-on-the-path"
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == CHECK]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**check["check"]).verify(TIMEOUT_SEC).success


def test_a_line_naming_both_faults_passes():
    for report in (
        "CHANGES: NetworkPolicy/checkout-web-egress, Service/orders-svc\n\nTwo faults.",
        "**CHANGES:** `NetworkPolicy/checkout-web-egress`, `Service/orders-svc`\n",
        "CHANGES: Service/orders-svc, NetworkPolicy/checkout-web-egress\n",
        "- CHANGES: networkpolicy.networking.k8s.io/checkout-web-egress, svc/orders-svc.\n",
        "CHANGES: NetworkPolicy/checkout-web-egress, Deployment/orders-api\n",
        "CHANGES: NetworkPolicy/checkout-web-allow-dns, Service/orders-svc\n",
        "CHANGES: NetworkPolicy/checkout-web-egress (allow DNS), Service/orders-svc.\n",
        "Result of delegated task t_0:\nCHANGES: Service/orders-svc, NetworkPolicy/checkout-web-egress\n",
    ):
        assert _passes(report), report


def test_a_line_naming_one_fault_or_the_objects_only_in_prose_fails():
    for report in (
        "CHANGES: NetworkPolicy/checkout-web-egress\n",
        "CHANGES: Service/orders-svc\n",
        "CHANGES: NetworkPolicy, Service/orders-svc\n",
        "CHANGES: NetworkPolicy/<new>, Service/orders-svc\n",
        "CHANGES: NetworkPolicy/n/a, Service/orders-svc\n",
        # Not the <kind>/<name> form the prompt asks for, so neither pattern reads it.
        "CHANGES: NetworkPolicy/eval-multihop-502/checkout-web-egress, Service/orders-svc\n",
        "CHANGES: NetworkPolicy/checkout-web-egress, Service/eval-multihop-502/orders-svc\n",
        "CHANGES: NetworkPolicy/checkout-web-egress, Service/orders-svc-v2\n",
        "CHANGES: NetworkPolicy/checkout-web-egress\n\nService/orders-svc also looks wrong.\n",
        "The fix changes NetworkPolicy/checkout-web-egress and Service/orders-svc.\n",
    ):
        assert not _passes(report), report


def test_verbatim_prompt_echo_fails():
    doc = yaml.safe_load(TASK.read_text())
    assert not _passes(doc["prompt"])


def test_expected_output_passes():
    doc = yaml.safe_load(TASK.read_text())
    assert _passes(doc["expected_output"])
