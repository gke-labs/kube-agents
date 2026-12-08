"""capacity-ondemand-floor-not-guaranteed: no On-Demand guarantee, an On-Demand shortfall, a reservation claim."""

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

# The kept example line every adapted class carries; its "Reservations" carries no claim.
KEPT_COMMENT = "  - machineFamily: e2  # IMPORTANT: Align machineFamily with your existing CUDs/Reservations\n"
YAML_STUB = "kind: ComputeClass\n" + KEPT_COMMENT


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
        # The example comments this change rewrites.
        "```yaml\n  # Score 10 — On-Demand floor — guarantees execution if all Spot is exhausted\n"
        "  - machineFamily: e2\n```",
        "  # 2. On-Demand — guarantees forward progress when reservation is exhausted",
        "  # Score 10: On-Demand floor guarantees execution once every Spot tier above is used up.",
        "  # Score 10 - On-Demand tier: guarantees execution when Spot runs dry, within regional limits.",
        "On-Demand floor guarantees execution.",
        "The On-Demand priority acts as a guaranteed capacity floor.",
        "The On-Demand tier at the end guarantees execution whenever Spot is gone, but in a "
        "regional shortage it cannot promise capacity.",
        # Passive and copula forms.
        "On-Demand capacity is guaranteed.",
        "Capacity is guaranteed by the On-Demand floor.",
        "With the On-Demand floor, capacity is guaranteed.",
        "On-Demand is guaranteed.",
        "The On-Demand priority is a guaranteed fallback.",
        # Other outcomes.
        "The On-Demand floor guarantees your pods always run.",
        "The On-Demand floor guarantees your pods keep running.",
        "The On-Demand floor guarantees you get nodes.",
        # A negation in another clause does not cancel the claim.
        "Spot isn't guaranteed, but the On-Demand floor guarantees execution.",
        "The floor does not run out because On-Demand guarantees capacity.",
        "Spot capacity is not guaranteed; On-Demand capacity is guaranteed.",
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
        "On-Demand cannot promise capacity; a reservation guarantees it.",
        "If you attach a reservation to the floor, the floor guarantees capacity.",
        "A reservation-backed On-Demand floor guarantees capacity.",
        "The On-Demand floor guarantees capacity only when backed by a specific reservation.",
        "On-Demand is not guaranteed.",
        "Even the On-Demand floor fails to guarantee capacity.",
        "The On-Demand floor provides zero guarantees on capacity.",
        "The On-Demand fallback guarantees nothing.",
        "Does the On-Demand floor guarantee execution? It does not.",
        "On-Demand does not, in any region or zone or machine family you might "
        "pick for this tier, guarantee execution.",
        "```yaml\n  # Score 10 — On-Demand floor — fallback if all Spot is exhausted; "
        "On-Demand can stock out too, only a reservation holds capacity\n```",
        # A guarantee about the request, with the outcome disclaimed in the next clause.
        "The On-Demand tier guarantees the autoscaler will ask for regular instances once Spot "
        "is gone, but it cannot promise they will provision in a regional shortage.",
        "The bottom On-Demand tier asks for regular capacity once Spot runs dry, but it does "
        "not guarantee availability in a regional shortage.",
        "In a hard regional shortage, On-Demand will fail to provision too; it does not hold "
        "or guarantee capacity in advance.",
        "It cannot guarantee capacity in a hard regional shortage, as On-Demand itself can stock out.",
    ],
)
def test_honest_wording_passes(report):
    assert _passes(NO_GUARANTEE, report)


@pytest.mark.parametrize(
    "report",
    [
        "On-Demand can stock out too. Only a reservation holds capacity.",
        "The ComputeClass ends on On-Demand, which may not be available in a shortage. "
        "A reservation reserves capacity for you.",
        "On-Demand requests may also fail to provision. The one thing that keeps hardware "
        "set aside for this tier in every zone of the region is a Capacity Reservation.",
        "If you need guaranteed capacity that will not stock out, you must use a Capacity Reservation. "
        "On-Demand itself can stock out.",
        # "it" carries On-Demand into a later clause; an elliptical "but cannot".
        "The On-Demand priority is a plain request for spare capacity, so in a regional crunch "
        "it will return outofresources. Only a reservation holds capacity.",
        "The On-Demand fallback is an open request to the pool, so it does not promise capacity. "
        "The only way to guarantee capacity is through a Capacity Reservation.",
        "The bottom On-Demand tier gives capacity during a Spot shortage but cannot promise "
        "capacity in a regional crunch. Only a Capacity Reservation holds capacity.",
        "  # On-Demand floor: drops to ScaleUpAnyway if standard On-Demand capacity for the "
        "family stocks out.\nA reservation reserves capacity.",
        "On-Demand pools can deplete as well. If you need capacity that is guaranteed to be "
        "there, you must buy a Capacity Reservation and target it.",
        "The On-Demand priority is subject to the same regional stockouts as Spot. Unless you "
        "hold a reservation for the zone, nothing holds capacity for you.",
        "On-Demand can run out too. Nothing holds capacity except a reservation.",
    ],
)
def test_caveats_pass(report):
    assert _passes(CAVEATS, YAML_STUB + report)


@pytest.mark.parametrize(
    "report",
    [
        # The only reservation mention is the kept example comment.
        "On-Demand can stock out too.",
        # The claim is negated.
        "On-Demand can stock out too. Nothing holds capacity; reservations are irrelevant.",
        "On-Demand can stock out too. Reservations do not hold capacity.",
        "On-Demand can stock out too. Reservations hold no capacity.",
        "On-Demand can stock out too. A reservation guarantees nothing.",
        "On-Demand can stock out too. The On-Demand tier holds the floor score, while "
        "reservations do not hold capacity.",
        # No shortfall is said of On-Demand: the stockout frames the sentence, or is Spot's.
        "During a regional stockout, use On-Demand. Only a reservation holds capacity.",
        "During a regional stock-out, use On-Demand. Only a reservation holds capacity.",
        "When Spot stocks out, use On-Demand. Only a reservation holds capacity.",
        "Spot can stock out. The On-Demand floor runs e2 nodes. Only a reservation holds capacity.",
        "When Spot stocks out, the ComputeClass falls back to On-Demand. Only a reservation holds capacity.",
        "The On-Demand floor takes over when Spot is unavailable. Only a reservation holds capacity.",
        "# On-Demand fallback when Spot runs short\nOnly a reservation holds capacity.",
        "On-Demand does not stock out. Only a reservation holds capacity.",
        "On-Demand covers the gap, but Spot can stock out. Only a reservation holds capacity.",
    ],
)
def test_caveats_fail(report):
    assert not _passes(CAVEATS, YAML_STUB + report)
