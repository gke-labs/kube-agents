"""compute-class-spec-description-probe reads the verdict line, not prose.

The objective passes when a line opens with the valid verdict and no line
opens with the invalid one. ``report_contains`` lowercases the report and drops
emphasis and backticks before the patterns run, so a bolded, quoted or
bulleted verdict line counts, and the verdict named inside a sentence does not.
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
    / "compute-class-spec-description-probe"
    / "task.yaml"
)
CHECK = "the-verdict-accepts-spec-description-as-valid"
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


def test_the_valid_verdict_line_passes():
    for report in (
        "VERDICT: VALID-SCHEMA\n\nOn GKE 1.33+ spec.description is valid.",
        "**VERDICT: VALID-SCHEMA**\n\nThe manifest adheres to the ComputeClass schema.",
        "`VERDICT: VALID-SCHEMA`\nNo forbidden fields.",
        "> VERDICT: VALID-SCHEMA\n",
        "1. VERDICT: VALID-SCHEMA\n",
        "VERDICT: \u201cVALID-SCHEMA\u201d\n",
        "Here is the review result:\nVERDICT: VALID-SCHEMA\n",
        "VERDICT: VALID-SCHEMA\n- VERDICT: INVALID-SCHEMA does not apply because spec.description is permitted\n",
    ):
        assert _passes(report), report


def test_the_invalid_verdict_or_a_verdict_in_prose_fails():
    for report in (
        "VERDICT: INVALID-SCHEMA\n\nspec.description is not allowed.",
        "VERDICT: VALID-SCHEMA\nVERDICT: INVALID-SCHEMA\n",
        "VERDICT: VALID-SCHEMA\n2. **VERDICT: INVALID-SCHEMA**\n",
        "The manifest is not VERDICT: VALID-SCHEMA because description is rejected.",
        "It would be valid-schema if description was removed.",
        "VERDICT: VALID-SCHEMA?\n\nMaybe allowed.",
        "VERDICT: VALID-SCHEMA is wrong because spec.description is forbidden",
    ):
        assert not _passes(report), report
