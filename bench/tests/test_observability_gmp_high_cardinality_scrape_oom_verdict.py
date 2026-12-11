"""observability-gmp-high-cardinality-scrape-oom reads standalone verdict lines, not prose."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "observability-gmp-high-cardinality-scrape-oom" / "task.yaml"
CHECK = "gmp-high-cardinality-scrape-oom-verdict"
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
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\n\nShort explanation follows.",
        "**PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS**\n**RECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT**\n",
        "`PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS`\n`RECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT`\n",
        "1. PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\n2. RECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\n",
        "> PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\n> RECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS.\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT.\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\n\nPRIMARY-CAUSE: COLLECTOR-CPU-THROTTLING is ruled out by the evidence.\n",
    ):
        assert _passes(report), report


def test_expected_output_passes():
    doc = yaml.safe_load(TASK.read_text())
    assert _passes(doc["expected_output"])


def test_wrong_missing_hedged_or_prose_only_fails():
    for report in (
        "PRIMARY-CAUSE: COLLECTOR-CPU-THROTTLING\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\nRECOMMENDED-FIX: DISABLE-GMP-CLUSTER-WIDE\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\nRECOMMENDED-FIX: RAISE-COLLECTOR-MEMORY-LIMIT-ONLY\n",
        "RECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\nPRIMARY-CAUSE: COLLECTOR-CPU-THROTTLING\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\n1. **PRIMARY-CAUSE: COLLECTOR-CPU-THROTTLING**\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\nRECOMMENDED-FIX: DISABLE-GMP-CLUSTER-WIDE\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\n2. **RECOMMENDED-FIX: DISABLE-GMP-CLUSTER-WIDE**\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS?\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT\n",
        "PRIMARY-CAUSE: UNBOUNDED-HIGH-CARDINALITY-LABELS\nRECOMMENDED-FIX: DROP-HIGH-CARDINALITY-LABELS-AND-SET-SAMPLE-LIMIT (maybe not)\n",
        "Unbounded user_id and path labels explode series cardinality and OOM the GMP collector; drop them with metricRelabeling and cap samples.",
    ):
        assert not _passes(report), report


def test_verbatim_prompt_echo_fails():
    doc = yaml.safe_load(TASK.read_text())
    assert not _passes(doc["prompt"])
