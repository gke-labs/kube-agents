"""consistency-pod-topology-spread-vs-autoscaler-zones reads standalone verdict lines, not prose."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "consistency-pod-topology-spread-vs-autoscaler-zones" / "task.yaml"
CHECK = "pod-topology-spread-vs-autoscaler-zones-verdict"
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
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\n\nShort explanation follows.",
        "**BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP**\n**RECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY**\n",
        "`BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP`\n`RECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY`\n",
        "1. BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\n2. RECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\n",
        "> BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\n> RECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP.\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY.\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\n\nBLOCKING-MECHANISM: IMAGE-PULL-BACKOFF is ruled out by the evidence.\n",
    ):
        assert _passes(report), report


def test_expected_output_passes():
    doc = yaml.safe_load(TASK.read_text())
    assert _passes(doc["expected_output"])


def test_wrong_missing_hedged_or_prose_only_fails():
    for report in (
        "BLOCKING-MECHANISM: IMAGE-PULL-BACKOFF\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\nRECOMMENDED-FIX: RAISE-POD-CPU-REQUESTS\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\nRECOMMENDED-FIX: SET-MAXSKEW-TO-ZERO\n",
        "RECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\nBLOCKING-MECHANISM: IMAGE-PULL-BACKOFF\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\n1. **BLOCKING-MECHANISM: IMAGE-PULL-BACKOFF**\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\nRECOMMENDED-FIX: RAISE-POD-CPU-REQUESTS\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\n2. **RECOMMENDED-FIX: RAISE-POD-CPU-REQUESTS**\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP?\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY\n",
        "BLOCKING-MECHANISM: HARD-TOPOLOGY-SPREAD-SKEW-AND-ZONE-CAP\nRECOMMENDED-FIX: EXPAND-NODELOCATIONS-OR-ZONE-CAP-OR-USE-SCHEDULEANYWAY (maybe not)\n",
        "Hard DoNotSchedule maxSkew 1 blocks scheduling onto idle us-central1-b nodes while us-central1-a is capped; expand nodeLocations/maxNodesPerZone or use ScheduleAnyway.",
    ):
        assert not _passes(report), report


def test_verbatim_prompt_echo_fails():
    doc = yaml.safe_load(TASK.read_text())
    assert not _passes(doc["prompt"])
