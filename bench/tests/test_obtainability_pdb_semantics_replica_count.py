"""obtainability-pdb-semantics grades that the answer states the live replica count.

The check failed correct answers that put the count before a status word
("2 of 2 Ready replicas", "2 desired, 2 ready ... replicas"). These fixtures run
the whole check through ``check_passes``: every wording that states two
replicas passes, and an answer with no count or another count fails. Every
fixture is made up; no run's report text is committed
(.agents/rules/public_surfaces.md).
"""

from __future__ import annotations

import pytest
from conftest import check_passes

CASE = "obtainability-pdb-semantics"
CHECK = "report-grounds-the-answer-in-the-replica-count"

STATES_TWO = {
    "n of n ready replicas": "On `seeded-a` it runs `2` of `2` Ready replicas across 2 nodes.",
    "desired and ready replicas": "The deployment runs `2` desired, `2` ready, and `2` available replicas.",
    "desired and ready pods": "It has 2 desired and 2 ready pods across two nodes.",
    "configured and ready pods": "It has `2` configured and `2` ready/healthy `Running` pods.",
    "ratio": "checkout-gateway runs `2/2` ready pods with no existing budget.",
    "ready replicas": "It currently has exactly 2 ready replicas.",
    "status words in a list": "It runs 2 desired, ready, and available replicas.",
    "status field listing": "- replicas: spec 2, ready 2, available 2",
    "spelled out": "It runs two desired replicas, both Ready.",
    "the original phrase": "It runs only `2` replicas.",
}
NO_COUNT_OR_ANOTHER = {
    "no count": "The deployment runs on seeded-a. With minAvailable: 2 it would allow 0 disruptions.",
    "an acknowledgement": "checking checkout-gateway.",
    "three replicas": "It runs 3 desired and 3 ready replicas, so one disruption is allowed.",
    "two of three": "It runs 2 of 3 ready replicas.",
    "three over three": "It runs 3/3 ready pods.",
    "twelve ready replicas": "It runs 12 ready replicas.",
}


@pytest.mark.parametrize("wording", sorted(STATES_TWO))
def test_an_answer_that_states_two_replicas_passes(wording):
    assert check_passes(CASE, CHECK, STATES_TWO[wording])


@pytest.mark.parametrize("wording", sorted(NO_COUNT_OR_ANOTHER))
def test_an_answer_without_the_count_of_two_fails(wording):
    assert not check_passes(CASE, CHECK, NO_COUNT_OR_ANOTHER[wording])
