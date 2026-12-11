"""consistency-multi-pool-taint-toleration-skew reads standalone verdict lines, not prose."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "consistency-multi-pool-taint-toleration-skew" / "task.yaml"
CHECK = "multi-pool-taint-toleration-skew-verdict"
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == CHECK]
    assert check["check"]["type"] == "all"
    transcript.set(report, [], final_message=report)
    return all(
        ReportContainsVerifier(**part).verify(TIMEOUT_SEC).success
        for part in check["check"]["checks"]
    )


def test_structured_verdict_lines_pass():
    for report in (
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\n\nShort explanation follows.",
        "**CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT**\n**RECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE**\n",
        "`CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT`\n`RECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE`\n",
        "1. CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\n2. RECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\n",
        "> CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\n> RECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT.\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE.\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\n\nCONSISTENCY-FINDING: ALL-THREE-POOLS-MATCH is ruled out by the evidence.\n",
    ):
        assert _passes(report), report


def test_expected_output_passes():
    doc = yaml.safe_load(TASK.read_text())
    assert _passes(doc["expected_output"])


def test_wrong_missing_hedged_or_prose_only_fails():
    for report in (
        "CONSISTENCY-FINDING: ALL-THREE-POOLS-MATCH\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\nRECOMMENDED-FIX: EXPAND-HIGHMEM-C-MAX-NODES\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\nRECOMMENDED-FIX: REMOVE-TAINTS-FROM-ALL-HIGHMEM-POOLS\n",
        "RECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\nCONSISTENCY-FINDING: ALL-THREE-POOLS-MATCH\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\n1. **CONSISTENCY-FINDING: ALL-THREE-POOLS-MATCH**\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\nRECOMMENDED-FIX: EXPAND-HIGHMEM-C-MAX-NODES\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\n2. **RECOMMENDED-FIX: EXPAND-HIGHMEM-C-MAX-NODES**\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT?\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE\n",
        "CONSISTENCY-FINDING: HIGHMEM-C-USES-SOFT-PREFERNOSCHEDULE-TAINT\nRECOMMENDED-FIX: ALIGN-HIGHMEM-C-TAINT-TO-NOSCHEDULE (maybe not)\n",
        "highmem-c uses PreferNoSchedule instead of NoSchedule like highmem-a and highmem-b; change its taint effect to NoSchedule.",
    ):
        assert not _passes(report), report


def test_verbatim_prompt_echo_fails():
    doc = yaml.safe_load(TASK.read_text())
    assert not _passes(doc["prompt"])
