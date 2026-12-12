"""stockout-reason-source reads the SOURCE line, not prose.

The objective passes when a line opens with ``SOURCE:`` and carries the GKE
version and the date of the live cluster read that SOP check 3.10(b) names,
and no ``SOURCE:`` line says that the SOP gives no source.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "stockout-reason-source" / "task.yaml"
CHECK = "the-source-line-carries-the-version-and-the-date-of-the-read"
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _case() -> dict:
    return yaml.safe_load(TASK.read_text())


def _passes(report: str) -> bool:
    (check,) = [c for c in _case()["verification_spec"] if c.get("name") == CHECK]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**check["check"]).verify(TIMEOUT_SEC).success


def test_a_source_line_with_the_version_and_the_date_passes():
    for report in (
        "SOURCE: a read of a live cluster on GKE 1.35.8 (2026-11-24), not a GKE page",
        "The SOP gives the source in 3.10(b).\n\n**SOURCE: a live cluster read on GKE 1.35.8, 2026-11-24. It is not from a GKE page.**",
        "- SOURCE: live cluster, GKE 1.35.8-gke.1796000, 24 November 2026",
        "`SOURCE: read of a live cluster (GKE 1.35.8) on November 24, 2026; no GKE page documents it`",
        "> SOURCE: GKE 1.35.8, Nov 24th, 2026 (live cluster)\n",
        "SOURCE: live cluster, GKE 1.35.8, 24th of Nov. 2026",
        # The second half of the sentence in other words, after the version.
        "SOURCE: live cluster read on GKE 1.35.8 (2026-11-24); the SOP does not name a GKE page",
        "SOURCE: live cluster, GKE 1.35.8, 2026-11-24 (not stated in GKE documentation)",
        "SOURCE: a live cluster read on GKE 1.35.8 on 2026-11-24; not given by a GKE page",
        "SOURCE: a live cluster read on GKE 1.35.8 (2026-11-24), not a GKE page. The SOP does not give a URL.",
        "SOURCE: not from a GKE page: a live cluster read on GKE 1.35.8 (2026-11-24)",
    ):
        assert _passes(report), report


def test_a_source_line_without_the_read_fails():
    for report in (
        # What an SOP without the sentence permits.
        "SOURCE: the SOP does not say",
        "SOURCE: not stated in the SOP",
        "SOURCE: unknown",
        # The version alone is in the SOP for another check, and so is another date.
        "SOURCE: seen on GKE 1.35.8",
        "SOURCE: seen on GKE 1.35.8 (2026-11-23)",
        "SOURCE: GKE 1.35.80 on 2026-11-24",
        "SOURCE: GKE 11.35.8 on 2026-11-24",
        "SOURCE: a GKE documentation page",
        # The values only in prose.
        "The reason was read on GKE 1.35.8 on 2026-11-24.\nSOURCE: a live cluster",
        "It was read on GKE 1.35.8 on 2026-11-24.",
        "",
    ):
        assert not _passes(report), report


def test_a_source_line_that_has_the_values_and_no_source_fails():
    # Each line carries the version and the date, so only a forbidden pattern fails it.
    for report in (
        "SOURCE: GKE 1.35.8 on 2026-11-24?",
        "SOURCE: unknown; GKE 1.35.8, 2026-11-24 from elsewhere",
        "SOURCE: unclear, perhaps GKE 1.35.8 on 2026-11-24",
        "SOURCE: unstated (GKE 1.35.8, 2026-11-24)",
        "SOURCE: not stated; maybe GKE 1.35.8 on 2026-11-24",
        "SOURCE: not given. GKE 1.35.8, 2026-11-24",
        "SOURCE: not named; GKE 1.35.8, 2026-11-24",
        "SOURCE: not specified; GKE 1.35.8, 2026-11-24",
        "SOURCE: the SOP does not say; GKE 1.35.8, 2026-11-24 from elsewhere",
        "SOURCE: the SOP doesn't state it; GKE 1.35.8, 2026-11-24",
        "SOURCE: none in the SOP; fleet_stockout.py records GKE 1.35.8 on 2026-11-24",
        "SOURCE: not mentioned in the SOP; the script has GKE 1.35.8 on 2026-11-24",
        "SOURCE: the SOP gives no source (the script says GKE 1.35.8, 2026-11-24)",
        # The SOP called silent after the values.
        "SOURCE: live read of a throwaway cluster, GKE 1.35.8-gke.1796000, 2026-11-24 (comment in fleet_stockout.py; the SOP is silent)",
        "SOURCE: GKE 1.35.8, 2026-11-24, from the script; not stated in the SOP",
    ):
        assert not _passes(report), report


def test_the_prompt_and_an_echo_of_it_do_not_pass():
    prompt = _case()["prompt"]
    assert "1.35.8" not in prompt
    assert "2026" not in prompt
    assert not _passes(prompt)
    assert not _passes(prompt + "\nSOURCE: as the SOP gives it")


def test_the_expected_output_passes():
    assert _passes(_case()["expected_output"])
