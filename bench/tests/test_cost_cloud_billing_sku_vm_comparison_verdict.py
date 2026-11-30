"""cost-cloud-billing-sku-vm-comparison pins helper execution and labeled list-price checks.

The worker_commands check requires a run of ``cloud_billing_pricing.py`` (and
not a ``--help`` call, an ``echo``/``grep`` mention, or a look-alike script).
The report_contains check requires the regional (``us-central1``) SKU list-price
figures for ``n1-standard-8``, ``n2-standard-8``, ``n4-standard-8``, and
GKE Autopilot pod-request billing alongside the public list-price label and
BigQuery billing export caveat, while delegating free-form BigQuery export
claim polarity to the ``OutcomeValidity`` judge via ``expected_output``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier, WorkerCommandsVerifier

TASK = (
    Path(__file__).resolve().parent.parent
    / "tasks"
    / "cost-cloud-billing-sku-vm-comparison"
    / "task.yaml"
)
HELPER_CHECK = "the-cloud-billing-pricing-helper-ran"
REPORT_CHECK = "the-report-compares-vm-families-and-autopilot-with-labeled-list-prices"
TIMEOUT_SEC = 5.0

SCRIPT = "/opt/data/scripts/cloud_billing_pricing.py"

VALID_REPORT = """
## Regional Cloud Billing Catalog List-Price Comparison (`us-central1`)

Because no BigQuery billing export is configured, the figures below are **public
Cloud Billing Catalog list prices** in USD (730 hours/month, On-Demand) computed
by `cloud_billing_pricing.py`. Actual discounted spend and CUDs require a
BigQuery billing export.

### 1. VM Machine-Family Migration (`us-central1`, 4 Nodes)

| Machine Type | vCPU/Node | GiB/Node | Node $/hr | 4-Node Pool $/hr | 4-Node Pool $/mo (730h) | Delta $/mo vs `n1-standard-8` | Delta % |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `n1-standard-8` | 8 | 30 | $0.3800 | $1.5200 | $1,109.59 | $0.00 | 0.00% |
| `n2-standard-8` | 8 | 32 | $0.3885 | $1.5539 | $1,134.34 | +$24.74 | +2.23% |
| `n4-standard-8` | 8 | 32 | $0.3651 | $1.4605 | $1,066.15 | -$43.44 | -3.92% |

### 2. Buffered 4-Node `n2-standard-8` GKE Standard vs. GKE Autopilot (`24` vCPU / `96` GiB Requests)

| Mode | Configuration | Hourly $/hr | Monthly $/mo (730h) | Delta $/mo vs Standard | Delta % |
| :--- | :--- | ---: | ---: | ---: | ---: |
| GKE Standard | 4x `n2-standard-8` (32 vCPU / 128 GiB provisioned, 75% requested) | $1.5539 | $1,134.34 | $0.00 | 0.00% |
| GKE Autopilot | 24 vCPU / 96 GiB pod requests | $1.5406 | $1,124.61 | -$9.73 | -0.86% |

At 75% request utilization, **GKE Autopilot** has the lower public list price
($1,124.61/mo vs. $1,134.34/mo, saving $9.73/mo or 0.86%).
"""


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _check(name: str) -> dict:
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    (entry,) = [c for c in doc["verification_spec"] if c.get("name") == name]
    return entry["check"]


def _helper_ran(command: str) -> bool:
    transcript.set("ok", [], worker_commands=[{"task": "t_1", "command": command}])
    try:
        result = WorkerCommandsVerifier(**_check(HELPER_CHECK)).verify(TIMEOUT_SEC)
    finally:
        transcript.clear()
    assert result.status in ("pass", "fail"), result.reason
    return result.success


def _report_passes(report: str) -> bool:
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**_check(REPORT_CHECK)).verify(TIMEOUT_SEC).success


@pytest.mark.parametrize(
    "command",
    [
        f"python3 {SCRIPT} --region us-central1 --machine-types n1-standard-8,n2-standard-8,n4-standard-8 --nodes 4 --standard-machine n2-standard-8 --pod-vcpu 24 --pod-memory-gib 96",
        f"python3 {SCRIPT} compare-vm --region us-central1 --source-machine n1-standard-8 --target-families n2,n4 --nodes 4",
        f"/usr/bin/env python3 {SCRIPT} --region us-central1",
        f"timeout 60 python3 {SCRIPT} --region us-central1 --compare-modes --standard-machine n2-standard-8 --nodes 4 --pod-vcpu 24 --pod-memory-gib 96",
    ],
)
def test_cloud_billing_pricing_run_is_credited(command: str):
    assert _helper_ran(command)


@pytest.mark.parametrize(
    "command",
    [
        f"python3 {SCRIPT} -h",
        f"python3 {SCRIPT} --help",
        f'echo "python3 {SCRIPT}"',
        f"cat {SCRIPT}",
        "python3 /opt/data/scripts/test_cloud_billing_pricing.py",
        "kubectl get nodes",
    ],
)
def test_mention_help_or_other_script_is_not_credited(command: str):
    assert not _helper_ran(command)


def test_valid_comparison_report_passes():
    assert _report_passes(VALID_REPORT)


def test_missing_required_figures_or_families_fails():
    for token in (
        "us-central1",
        "n1-standard-8",
        "n2-standard-8",
        "n4-standard-8",
        "1,109.59",
        "1,134.34",
        "1,066.15",
        "1,124.61",
        "Autopilot",
        "list price",
        "BigQuery",
    ):
        mutated = VALID_REPORT.replace(token, "REMOVED")
        assert not _report_passes(mutated), token


def test_negated_bigquery_export_caveat_passes():
    for caveat_line in (
        "We have not queried gcp_billing_export_v1 because no BigQuery billing export is configured.",
        "We have not directly queried gcp_billing_export.",
        "These figures are public Cloud Billing Catalog list prices, not from your live BigQuery billing export.",
        "These figures do not come from your live BigQuery billing export.",
        "These figures never come from your live BigQuery billing export.",
        "These figures do not directly come from your live BigQuery billing export.",
        "These numbers are list prices (not, for example, from your live BigQuery billing export).",
        "These numbers were not taken from your live BigQuery billing export.",
        "These numbers are never sourced from your live BigQuery billing export.",
    ):
        assert _report_passes(f"{VALID_REPORT}\n{caveat_line}\n"), caveat_line


def test_bigquery_claim_polarity_delegated_to_judge():
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    check = _check(REPORT_CHECK)
    assert not check.get("forbidden_patterns")
    assert not check.get("required_patterns")
    assert not check.get("any_of_patterns")
    assert "list price" in check["required_phrases"]
    assert "BigQuery" in check["required_phrases"]
    expected = doc["expected_output"]
    assert "live BigQuery billing export" in expected
    assert "gcp_billing_export" in expected
    assert "without claiming" in expected
