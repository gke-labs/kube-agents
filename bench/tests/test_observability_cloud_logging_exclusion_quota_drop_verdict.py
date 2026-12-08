"""observability-cloud-logging-exclusion-quota-drop reads standalone verdict lines, not prose."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "observability-cloud-logging-exclusion-quota-drop" / "task.yaml"
CHECK = "cloud-logging-exclusion-quota-drop-verdict"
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
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\n\nShort explanation follows.",
        "**DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY**\n**RECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP**\n",
        "`DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY`\n`RECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP`\n",
        "1. DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\n2. RECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\n",
        "> DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\n> RECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY.\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP.\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\n\nDISABLE-CLUSTER-LOGGING-GLOBALLY: YES-SET-LOGGING-NONE is ruled out by the evidence.\n",
    ):
        assert _passes(report), report


def test_expected_output_passes():
    doc = yaml.safe_load(TASK.read_text())
    assert _passes(doc["expected_output"])


def test_wrong_missing_hedged_or_prose_only_fails():
    for report in (
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: YES-SET-LOGGING-NONE\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\nRECOMMENDED-ACTION: ADD-LOG-ROUTER-EXCLUSION-ONLY\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\nRECOMMENDED-ACTION: DISABLE-WORKLOAD-LOGGING-CLUSTER-WIDE\n",
        "RECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\nDISABLE-CLUSTER-LOGGING-GLOBALLY: YES-SET-LOGGING-NONE\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\n1. **DISABLE-CLUSTER-LOGGING-GLOBALLY: YES-SET-LOGGING-NONE**\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\nRECOMMENDED-ACTION: ADD-LOG-ROUTER-EXCLUSION-ONLY\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\n2. **RECOMMENDED-ACTION: ADD-LOG-ROUTER-EXCLUSION-ONLY**\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY?\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP\n",
        "DISABLE-CLUSTER-LOGGING-GLOBALLY: NO-DROPS-SYSTEM-AND-WORKLOAD-ERROR-VISIBILITY\nRECOMMENDED-ACTION: REDUCE-VOLUME-AT-SOURCE-IN-FRONTEND-APP (maybe not)\n",
        "Log Router exclusions run after entries.write and do not relieve write API quota; cut frontend DEBUG and /healthz log volume at the source.",
    ):
        assert not _passes(report), report


def test_verbatim_prompt_echo_fails():
    doc = yaml.safe_load(TASK.read_text())
    assert not _passes(doc["prompt"])
