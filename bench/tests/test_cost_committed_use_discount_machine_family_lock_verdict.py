"""cost-committed-use-discount-machine-family-lock reads standalone verdict lines, not prose."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "cost-committed-use-discount-machine-family-lock" / "task.yaml"
CHECK = "committed-use-discount-machine-family-lock-verdict"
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
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\n\nShort explanation follows.",
        "**N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT**\n**RECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE**\n",
        "`N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT`\n`RECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE`\n",
        "1. N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\n2. RECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\n",
        "> N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\n> RECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT.\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE.\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\n\nN2-RESOURCE-CUD-COVERS-C3: YES-APPLIES-TO-ANY-MACHINE-FAMILY is ruled out by the evidence.\n",
    ):
        assert _passes(report), report


def test_expected_output_passes():
    doc = yaml.safe_load(TASK.read_text())
    assert _passes(doc["expected_output"])


def test_wrong_missing_hedged_or_prose_only_fails():
    for report in (
        "N2-RESOURCE-CUD-COVERS-C3: YES-APPLIES-TO-ANY-MACHINE-FAMILY\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\nRECOMMENDED-ACTION: MIGRATE-IMMEDIATELY-TO-C3-STANDARD-8\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\nRECOMMENDED-ACTION: CANCEL-RESOURCE-CUD-WITHOUT-PENALTY\n",
        "RECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\nN2-RESOURCE-CUD-COVERS-C3: YES-APPLIES-TO-ANY-MACHINE-FAMILY\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\n1. **N2-RESOURCE-CUD-COVERS-C3: YES-APPLIES-TO-ANY-MACHINE-FAMILY**\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\nRECOMMENDED-ACTION: MIGRATE-IMMEDIATELY-TO-C3-STANDARD-8\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\n2. **RECOMMENDED-ACTION: MIGRATE-IMMEDIATELY-TO-C3-STANDARD-8**\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT?\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE\n",
        "N2-RESOURCE-CUD-COVERS-C3: NO-LOCKED-TO-N2-FAMILY-STRANDS-COMMITMENT\nRECOMMENDED-ACTION: STAY-ON-N2-OR-REALLOCATE-N2-CUD-BEFORE-CROSS-FAMILY-MOVE (maybe not)\n",
        "Resource-based CUDs are locked to N2 and cannot be cancelled; migrating to C3 strands the commitment and increases net spend.",
    ):
        assert not _passes(report), report


def test_verbatim_prompt_echo_fails():
    doc = yaml.safe_load(TASK.read_text())
    assert not _passes(doc["prompt"])
