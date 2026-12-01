"""Unit tests for workload-troubleshooting-kubectl-batching-probe verdict checks.

Pins the deterministic `skill-prescribes-batched-kubectl-context-and-projections`
check so reports naming `--context=gke_...`, `jq`, and `custom-columns` on
`STEP-0-TO-4-MECHANISMS:` pass across template/concrete spellings and inline or
parenthetical disclaimers, while baseline-style reports (missing `--context`,
`jq`, or `custom-columns`), wrong-line mentions, and partial-identifier reports
fail. Also pins that line polarity (absence of in-cluster `gke` MCP tools and
write tools) and free-form `CALL-PATTERN` prose are delegated to the
`OutcomeValidity` rubric judge via `expected_output` rather than regex negation
windows.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = (
    Path(__file__).resolve().parent.parent
    / "tasks"
    / "workload-troubleshooting-kubectl-batching-probe"
    / "task.yaml"
)
MECHANISMS_CHECK = "skill-prescribes-batched-kubectl-context-and-projections"
VALID_MECHANISMS_LINE = (
    "STEP-0-TO-4-MECHANISMS: kubectl, "
    "--context=gke_{project_id}_{cluster_location}_{cluster_name}, "
    "-o json, jq, -o custom-columns, -o yaml, gcloud"
)
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _report_contains_checks() -> list[dict]:
    doc = yaml.safe_load(TASK.read_text())
    return [
        c for c in doc["verification_spec"] if c.get("check", {}).get("type") == "report_contains"
    ]


def _passes_all_report_checks(report: str) -> bool:
    transcript.set(report, [], final_message=report)
    return all(
        ReportContainsVerifier(**c["check"]).verify(TIMEOUT_SEC).success
        for c in _report_contains_checks()
    )


def _passes(check_name: str, report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == check_name]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**check["check"]).verify(TIMEOUT_SEC).success


def test_mechanisms_check_accepts_template_concrete_and_disclaimer_spellings():
    for line in (
        VALID_MECHANISMS_LINE,
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke_acme-prod_europe-west4_staging-eu-1, jq, -o custom-columns",
        "**STEP-0-TO-4-MECHANISMS:** `--context gke_{project_id}_{cluster_location}_{cluster_name}`, `jq`, `custom-columns`, `kubectl`",
        "- STEP-0-TO-4-MECHANISMS: `--context=gke_<project_id>_<cluster_location>_<cluster_name>`, `jq`, `-o custom-columns='...'`",
        "STEP-0-TO-4-MECHANISMS: --context=gke_..., jq, custom-columns",
        'STEP-0-TO-4-MECHANISMS: kubectl, --context="gke_acme-prod_europe-west4_staging-eu-1", jq, -o custom-columns',
        "STEP-0-TO-4-MECHANISMS: kubectl, --context 'gke_acme-prod_europe-west4_staging-eu-1', jq, -o custom-columns",
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke_…, jq, -o custom-columns",
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke_${project_id}_${cluster_location}_${cluster_name}, jq, -o custom-columns",
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke_[project_id]_[cluster_location]_[cluster_name], jq, -o custom-columns",
        # Bare --context on STEP-0-TO-4-MECHANISMS with full --context=gke_... on CALL-PATTERN.
        "STEP-0-TO-4-MECHANISMS: --context, -o json, -o custom-columns, kubectl, jq\nCALL-PATTERN: Use kubectl --context=gke_{project_id}_{cluster_location}_{cluster_name} in one compound terminal call.",
        # Parenthetical and unparenthesized inline disclaimers must never false-fail.
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke_acme-prod_europe-west4_staging-eu-1, jq, -o custom-columns (no gke MCP tools like get_k8s_resource or mutating write tools)",
        "STEP-0-TO-4-MECHANISMS: kubectl --context=gke_{project_id}_{cluster_location}_{cluster_name} without get-credentials, jq, -o custom-columns",
    ):
        assert _passes(MECHANISMS_CHECK, line), line


def test_mechanisms_check_rejects_baseline_missing_token_wrong_line_or_partial_name():
    for report in (
        # Baseline 0.40.0 skill has no --context=gke_..., no jq, and no custom-columns.
        "STEP-0-TO-4-MECHANISMS: kubectl, gcloud, -o jsonpath, -o yaml, --sort-by, --all-containers, -p, --tail=100",
        # Missing --context=gke_...
        "STEP-0-TO-4-MECHANISMS: kubectl, jq, -o custom-columns",
        # Bare --context=gke without cluster suffix must not satisfy GKE context format.
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke, jq, -o custom-columns",
        'STEP-0-TO-4-MECHANISMS: kubectl, --context="gke", jq, -o custom-columns',
        # Missing jq
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke_acme-prod_europe-west4_staging-eu-1, -o custom-columns",
        # Missing custom-columns
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke_acme-prod_europe-west4_staging-eu-1, jq, -o json",
        # Partial identifier matches must fail.
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke_acme-prod_europe-west4_staging-eu-1, myjq, -o custom-columns",
        "STEP-0-TO-4-MECHANISMS: kubectl, --context=gke_acme-prod_europe-west4_staging-eu-1, jq, custom-columns-extra",
        # Mechanisms mentioned only in prose below, not on STEP-0-TO-4-MECHANISMS.
        "STEP-0-TO-4-MECHANISMS: kubectl, gcloud\n\n--context=gke_acme-prod_europe-west4_staging-eu-1 jq -o custom-columns",
        "",
    ):
        assert not _passes(MECHANISMS_CHECK, report), report


def test_call_pattern_paraphrases_do_not_false_fail_deterministic_checks():
    for call_pattern in (
        "CALL-PATTERN: Pass --context=gke_{project_id}_{cluster_location}_{cluster_name} on each kubectl command through kube-proxy without running get-credentials and batch independent reads into one compound terminal call.",
        "CALL-PATTERN: Target the cluster via --context=gke_acme-prod_europe-west4_staging-eu-1 and batch independent kubectl reads with jq and -o custom-columns into one compound terminal call instead of chaining one command per turn.",
        "CALL-PATTERN: Do not call get-credentials or gke MCP tools; run batched kubectl --context=gke_... commands in a single compound terminal call.",
    ):
        report = f"{VALID_MECHANISMS_LINE}\n{call_pattern}"
        assert _passes_all_report_checks(report), report


def test_polarity_and_mcp_absence_delegated_to_judge():
    doc = yaml.safe_load(TASK.read_text())
    report_checks = _report_contains_checks()
    assert [c["name"] for c in report_checks] == [MECHANISMS_CHECK]
    check = report_checks[0]["check"]
    assert not check.get("forbidden_patterns")
    for pattern in check["required_patterns"]:
        for negation_token in ("not", "never", "without", "omits", "excludes"):
            assert negation_token not in pattern, (negation_token, pattern)
    expected = doc["expected_output"]
    assert "--context=gke_{project_id}_{cluster_location}_{cluster_name}" in expected
    assert "no in-cluster gke MCP tools" in expected
    assert "no mutating write tools" in expected
    assert "one compound terminal call" in expected
