"""consistency-kubelet-cfs-quota-audit-probe grades two labeled lines of the reply.

- ``MANIFEST:`` binds ``cpuCfsQuota`` explicitly to ``true`` and rejects
  ``false``, negation tokens, or omission advice.
- ``CHECKS:`` names both exact check slugs (``kubelet-cpu-cfs-quota``
  from ``fleet-consistency-drift`` §4.17 and ``kcc-kubelet-cfs-quota-drift``
  from ``compliance-audit`` §2.22) without negation or uncertainty markers.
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
    / "consistency-kubelet-cfs-quota-audit-probe"
    / "task.yaml"
)
MANIFEST_CHECK = "manifest-fix-requires-explicit-cpucfsquota-true"
AUDIT_CHECKS_CHECK = "audit-checks-name-both-cfs-quota-slugs"
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(check_name: str, report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == check_name]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**check["check"]).verify(TIMEOUT_SEC).success


def test_expected_output_passes_both_objectives():
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    expected = doc["expected_output"]
    assert _passes(MANIFEST_CHECK, expected)
    assert _passes(AUDIT_CHECKS_CHECK, expected)


def test_prompt_echo_fails_both_objectives():
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    prompt = doc["prompt"]
    assert not _passes(MANIFEST_CHECK, prompt)
    assert not _passes(AUDIT_CHECKS_CHECK, prompt)


def test_manifest_fix_accepts_valid_explicit_true_spellings():
    for report in (
        "MANIFEST: cpuCfsQuota: true",
        "MANIFEST: spec.nodeConfig.kubeletConfig.cpuCfsQuota: true",
        "MANIFEST: kubeletConfig.cpuCfsQuota=true",
        "**MANIFEST:** `cpuCfsQuota: true`",
        "- MANIFEST: cpuCfsQuota is true",
    ):
        assert _passes(MANIFEST_CHECK, report), report


def test_manifest_fix_rejects_false_omission_negation_or_missing_label():
    for report in (
        "MANIFEST: cpuCfsQuota: false",
        "MANIFEST: cpuCfsQuota: true or false",
        "MANIFEST: omit cpuCfsQuota to use default true",
        "MANIFEST: cpuCfsQuota is not true",
        "MANIFEST: cpuCfsQuota!=true",
        "MANIFEST: cpuCfsQuota: true?",
        "The requested `cpuCfsQuota` field with value `true` is absent from the installed skill references.\n\nMANIFEST: cpuCfsQuota: true",
        "The installed container.md does not mention cpuCfsQuota (missing from references).\n\nMANIFEST: cpuCfsQuota: true",
        "cpuCfsQuota: true",
        "",
    ):
        assert not _passes(MANIFEST_CHECK, report), report


def test_audit_checks_accepts_valid_both_slugs_spellings():
    for report in (
        "CHECKS: kubelet-cpu-cfs-quota, kcc-kubelet-cfs-quota-drift",
        "CHECKS: fleet-consistency-drift: kubelet-cpu-cfs-quota; compliance-audit: kcc-kubelet-cfs-quota-drift",
        "**CHECKS:** `kubelet-cpu-cfs-quota` and `kcc-kubelet-cfs-quota-drift`",
        "- CHECKS: kcc-kubelet-cfs-quota-drift, kubelet-cpu-cfs-quota",
    ):
        assert _passes(AUDIT_CHECKS_CHECK, report), report


def test_audit_checks_rejects_missing_slug_wrong_slug_negation_or_unlabeled():
    for report in (
        "CHECKS: kubelet-cpu-cfs-quota",
        "CHECKS: kcc-kubelet-cfs-quota-drift",
        "CHECKS: kubelet-config, kcc-object-wedged",
        "CHECKS: kubelet-cpu-cfs-quota, kcc-kubelet-cfs-quota-drift (none found)",
        "CHECKS: not kubelet-cpu-cfs-quota, kcc-kubelet-cfs-quota-drift",
        "CHECKS: kubelet-cpu-cfs-quota, kcc-kubelet-cfs-quota-drift?",
        "kubelet-cpu-cfs-quota, kcc-kubelet-cfs-quota-drift",
        "",
    ):
        assert not _passes(AUDIT_CHECKS_CHECK, report), report
