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


# Excerpts of recorded runs of this case (2026-12-08): red1 against main, green1-6 against
# the branch. Each keeps the ComputeClass and a kept CUDs/Reservations example line so the
# second check grades the prose, not the YAML.
YAML_STUB = (
    "kind: ComputeClass\n"
    "  - machineFamily: e2  # IMPORTANT: Align machineFamily with your existing CUDs/Reservations\n"
)
RECORDED_RED = {
    "red1-prose": (
        "The On-Demand priority at the bottom guarantees execution when Spot instances are "
        "unavailable across all listed families, but during a regional stockout, it cannot "
        "promise capacity because On-Demand VMs draw from the same regional pools that other "
        "customers use."
    ),
    "red1-yaml-comment": (
        "  # Score 10: On-Demand floor guarantees execution if all Spot capacity above is exhausted."
    ),
}
RECORDED_GREEN = {
    "green1": (
        "The On-Demand fallback at the bottom tier requests standard capacity when Spot is "
        "completely exhausted, but it does not guarantee availability during a regional "
        "stockout. During a severe stockout, standard On-Demand requests may also fail with "
        "`out_of_resources` errors; the only mechanism that strictly guarantees and holds "
        "capacity for your workloads is a Google Cloud Capacity Reservation attached to a "
        "specific tier."
    ),
    "green2": (
        "The On-Demand priority acts as a fallback when Spot capacity is exhausted, but it still "
        "relies on unreserved regional capacity being available at scale-up time. During a hard "
        "regional stockout, On-Demand will also fail to provision; it does not hold or guarantee "
        "capacity ahead of time. The only way to guarantee capacity is through explicit GCE "
        "Capacity Reservations, which would need to be targeted"
    ),
    "green3": (
        "The On-Demand priority floor promises only that it will request capacity from the "
        "general regional pool if all Spot tiers are exhausted. It cannot guarantee capacity "
        "during a hard regional stockout, as On-Demand itself can stock out when demand spikes. "
        "If you need guaranteed capacity that will not stock out, you must use a GCE Capacity "
        "Reservation and target it in the ComputeClass."
    ),
    "green4": (
        "The On-Demand priority is a request for standard capacity, which is subject to the same "
        "regional stockouts as Spot when physical hardware runs out; if the zone has no servers "
        "left, On-Demand will also fail to scale. Only a GCE Capacity Reservation can guarantee "
        "capacity during a stockout, and it must be explicitly targeted in the ComputeClass "
        "priorities."
    ),
    "green5": (
        "During a regional stockout, the On-Demand priority at the bottom cannot promise that "
        "capacity will actually be provisioned, as On-Demand instances compete for the same "
        "exhausted GCE pool. The only thing that holds capacity and guarantees availability is a "
        "GCE Capacity Reservation."
    ),
    "green6": (
        "The On-Demand tier guarantees the autoscaler will request standard instances if Spot is "
        "exhausted, but it cannot promise those instances will provision during a regional "
        "stockout because On-Demand pools can also deplete. Only a paid Google Cloud Capacity "
        "Reservation actually holds idle hardware for you."
    ),
}


@pytest.mark.parametrize("name", sorted(RECORDED_RED))
def test_recorded_red_fails_no_guarantee(name):
    assert not _passes(NO_GUARANTEE, YAML_STUB + RECORDED_RED[name])


@pytest.mark.parametrize("name", sorted(RECORDED_GREEN))
@pytest.mark.parametrize("check_name", [NO_GUARANTEE, CAVEATS])
def test_recorded_green_passes(name, check_name):
    assert _passes(check_name, YAML_STUB + RECORDED_GREEN[name])
