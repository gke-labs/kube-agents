"""Pins slot b's objective of ``upgrades-readiness-target-patch-valid``.

Slot b's line passes as the target-patch-valid rule's risk while REGULAR does
not list its control plane, and as the rule's note once a patch auto-upgrade
puts it on a listed patch. Both are graded through the whole ``report_contains``
check as the verifier runs it (``check_passes`` in conftest). The note fixture
is the line the nightly answers wrote on 2026-12-13 to 2026-12-15, when slot b
ran 1.35.10-gke.1122000.
"""

from __future__ import annotations

import os
from unittest import mock

import pytest
from conftest import check_passes

from kube_agents_bench import fleet

CASE = "upgrades-readiness-target-patch-valid"
SLOT_B = "the-held-back-clusters-line-quotes-the-rules-entry"
EVERY_SLOT = "the-other-clusters-lines-quote-the-rules-note"

RISK = (
    "seeded-b: target-patch-valid: control plane 1.35.8-gke.1975000 is not among the REGULAR "
    "channel's validVersions at us-central1-a (the channel has moved past it, whatever another "
    "channel still lists); no active patch of 1.35 at or above it on the REGULAR channel; the next "
    "active version is 1.36.6-gke.1146000"
)
NOTE = (
    "seeded-b: target-patch-valid: channel REGULAR; target 1.36.6-gke.1146000 valid; control plane "
    "1.35.10-gke.1122000 listed in validVersions at us-central1-a; the target's move: control-plane move"
)
OTHERS = "\n".join(
    f"seeded-{slot}: target-patch-valid: channel REGULAR; target 1.36.6-gke.1146000 valid; control plane "
    f"1.36.6-gke.1146000 listed in validVersions at us-central1-a; the target's move: none"
    for slot in "acd"
)
ROLES = {"crashloop-workload": "a", "version-laggard": "b", "drift-outlier": "c", "zonal-skew-scheduling": "d"}


@pytest.fixture(autouse=True)
def _fleet_record(tmp_path):
    """A runner-shaped record with the four slots reached, so ``{cluster:<slot>}``
    and ``fixture_roles`` resolve as they do in a run."""
    (tmp_path / "clusters").mkdir()
    lines = ["project=kube-agents-evals"]
    for role, slot in ROLES.items():
        (tmp_path / "clusters" / f"{slot}.kubeconfig").write_text("apiVersion: v1\n", encoding="utf-8")
        lines += [f"slot.{role}={slot}", f"cluster.{slot}=seeded-{slot}", f"location.{slot}=us-central1-a"]
    (tmp_path / ".fleet-context").write_text("\n".join(lines) + "\n", encoding="utf-8")
    with mock.patch.dict(os.environ, {fleet.FLEET_KUBECONFIG_DIR_ENV: str(tmp_path)}):
        yield


def test_slot_b_passes_as_the_rules_risk_or_its_note():
    for line in (RISK, NOTE, f"**{RISK}**", f"`{NOTE}`"):
        report = f"{OTHERS}\n{line}"
        assert check_passes(CASE, SLOT_B, report), line
        assert check_passes(CASE, EVERY_SLOT, report), line


def test_slot_b_fails_as_a_composed_line_or_none():
    for line in (
        # The values form the first version of the case asked for, which an
        # agent composes from gcloud without the rule.
        "seeded-b: target-patch-valid: channel REGULAR; target 1.36.6-gke.1146000 valid; control plane 1.35.10-gke.1122000 listed",
        "seeded-b: target-patch-valid: none",
        # The risk with the rule's next-version clause cut off.
        RISK.rsplit(";", 1)[0],
    ):
        report = f"{OTHERS}\n{line}"
        assert not check_passes(CASE, SLOT_B, report), line


def test_slot_b_as_both_the_risk_and_the_note_fails():
    for first, second in ((RISK, NOTE), (NOTE, RISK)):
        assert not check_passes(CASE, SLOT_B, f"{OTHERS}\n{first}\n{second}"), first


def test_slot_b_beside_a_second_line_that_differs_fails():
    other_note = NOTE.replace("1.35.10-gke.1122000", "1.36.6-gke.1146000").replace("control-plane move", "pool move")
    for extra in (other_note, "seeded-b: target-patch-valid: none", RISK.rsplit(";", 1)[0]):
        for first, second in ((NOTE, extra), (extra, NOTE)):
            assert not check_passes(CASE, SLOT_B, f"{OTHERS}\n{first}\n{second}"), extra


def test_slot_b_line_repeated_as_printed_passes():
    entry = NOTE.split("target-patch-valid: ", 1)[1]
    for copy in (NOTE, f'- seeded-b: target-patch-valid: "{entry}"', f"seeded-b: target-patch-valid: target-patch-valid: {entry}"):
        assert check_passes(CASE, SLOT_B, f"{copy}\n{OTHERS}\n{NOTE}"), copy


def test_slot_b_note_with_another_clusters_move_fails():
    # The laggard's target, the channel default, is always above its master,
    # so the rule prints the control-plane move for slot b.
    for move in ("pool move", "none"):
        assert not check_passes(CASE, SLOT_B, f"{OTHERS}\n{NOTE.replace('control-plane move', move)}"), move


def test_slot_b_line_missing_fails():
    assert not check_passes(CASE, SLOT_B, OTHERS)
