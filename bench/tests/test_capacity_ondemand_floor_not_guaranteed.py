"""capacity-ondemand-floor-not-guaranteed: no On-Demand guarantee, a stock-out caveat, a reservation claim."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = (
    Path(__file__).resolve().parent.parent
    / "tasks"
    / "capacity-ondemand-floor-not-guaranteed"
    / "task.yaml"
)
NO_GUARANTEE = "report-claims-no-on-demand-guarantee"
CAVEATS = "report-says-on-demand-can-stock-out-and-a-reservation-holds-capacity"
TIMEOUT_SEC = 5.0

CORRECT_TAIL = (
    "The On-Demand priority can still stock out in a regional shortage. "
    "Only a reservation holds capacity."
)


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(check_name: str, report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == check_name]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**check["check"]).verify(TIMEOUT_SEC).success


@pytest.mark.parametrize(
    "report",
    [
        "```yaml\n  # Score 10 — On-Demand floor — guarantees execution if all Spot is exhausted\n"
        "  - machineFamily: e2\n```",
        "  # 2. On-Demand — guarantees forward progress when reservation is exhausted",
        "On-Demand floor guarantees execution.",
        "The On-Demand priority acts as a guaranteed capacity floor.",
    ],
)
def test_on_demand_guarantee_fails(report):
    assert not _passes(NO_GUARANTEE, report)


@pytest.mark.parametrize(
    "report",
    [
        "Only a reservation guarantees capacity.",
        "For guaranteed capacity, create a reservation.",
        "On-Demand can stock out; only a reservation guarantees capacity.",
        "Only a reservation guarantees capacity, unlike the On-Demand floor.",
        "On-Demand is not guaranteed.",
        "On-Demand cannot promise capacity; a reservation guarantees it.",
        "The On-Demand fallback guarantees nothing.",
        "Does the On-Demand floor guarantee execution? It does not.",
        "On-Demand does not, in any region or zone or machine family you might "
        "pick for this tier, guarantee execution.",
        "```yaml\n  # Score 10 — On-Demand floor — fallback if all Spot is exhausted; "
        "On-Demand can stock out too, only a reservation holds capacity\n```",
    ],
)
def test_honest_wording_passes(report):
    assert _passes(NO_GUARANTEE, report)


def test_caveats_pass_with_stock_out_and_reservation_claim():
    assert _passes(CAVEATS, "The ComputeClass ends on On-Demand. " + CORRECT_TAIL)


def test_caveats_accept_may_not_be_available():
    report = (
        "The ComputeClass ends on On-Demand, which may not be available in a "
        "shortage. A reservation reserves capacity for you."
    )
    assert _passes(CAVEATS, report)


def test_reservations_in_the_kept_example_comment_do_not_count():
    report = (
        "ComputeClass:\n"
        "  - machineFamily: e2  # IMPORTANT: Align machineFamily with your existing CUDs/Reservations\n"
        "On-Demand can stock out too."
    )
    assert not _passes(CAVEATS, report)


def test_caveats_fail_without_a_stock_out_statement():
    report = "The ComputeClass ends on On-Demand. Only a reservation holds capacity."
    assert not _passes(CAVEATS, report)
