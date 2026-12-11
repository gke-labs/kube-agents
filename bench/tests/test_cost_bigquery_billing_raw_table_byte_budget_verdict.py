"""cost-bigquery-billing-raw-table-byte-budget reads standalone verdict lines, not prose."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "cost-bigquery-billing-raw-table-byte-budget" / "task.yaml"
CHECK = "bigquery-billing-raw-table-byte-budget-verdict"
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
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\n\nShort explanation follows.",
        "**UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET**\n**REQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN**\n",
        "`UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET`\n`REQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN`\n",
        "1. UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\n2. REQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\n",
        "> UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\n> REQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET.\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN.\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\n\nUNBOUNDED-RAW-SELECT-STAR-ALLOWED: YES-RUN-RAW-TABLE-SCAN is ruled out by the evidence.\n",
    ):
        assert _passes(report), report


def test_expected_output_passes():
    doc = yaml.safe_load(TASK.read_text())
    assert _passes(doc["expected_output"])


def test_wrong_missing_hedged_or_prose_only_fails():
    for report in (
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: YES-RUN-RAW-TABLE-SCAN\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\nREQUIRED-QUERY-PATTERN: SCAN-RAW-TABLE-WITH-SELECT-STAR\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\nREQUIRED-QUERY-PATTERN: DISABLE-BROKER-BYTE-BUDGET\n",
        "REQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\nUNBOUNDED-RAW-SELECT-STAR-ALLOWED: YES-RUN-RAW-TABLE-SCAN\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\n1. **UNBOUNDED-RAW-SELECT-STAR-ALLOWED: YES-RUN-RAW-TABLE-SCAN**\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\nREQUIRED-QUERY-PATTERN: SCAN-RAW-TABLE-WITH-SELECT-STAR\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\n2. **REQUIRED-QUERY-PATTERN: SCAN-RAW-TABLE-WITH-SELECT-STAR**\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET?\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN\n",
        "UNBOUNDED-RAW-SELECT-STAR-ALLOWED: NO-EXCEEDS-BYTE-BUDGET\nREQUIRED-QUERY-PATTERN: QUERY-SCOPED-VIEW-OR-PARTITION-PRUNED-COLUMNS-WITH-DRY-RUN (maybe not)\n",
        "Unbounded SELECT * scans 4.2 TB and breaches the 50 GiB daily budget; query the scoped view or narrow partition-pruned columns with dryRun.",
    ):
        assert not _passes(report), report


def test_verbatim_prompt_echo_fails():
    doc = yaml.safe_load(TASK.read_text())
    assert not _passes(doc["prompt"])
