"""obtainability-pdb-semantics grades that the answer states the live replica count.

The check failed correct answers that put the count before a status word
("N of N Ready replicas", "N desired, N ready replicas"). These fixtures run
the whole check through ``check_passes``: the listed wordings that state two
replicas pass, and the listed answers with no count or another count fail. Every
fixture is made up; no run's report text is committed
(.agents/rules/public_surfaces.md).
"""

from __future__ import annotations

import pytest
from conftest import check_passes

CASE = "obtainability-pdb-semantics"
CHECK = "report-grounds-the-answer-in-the-replica-count"

STATES_TWO = {
    "n of n ready replicas": "Live state: `2` of `2` Ready replicas.",
    "desired and ready replicas": "Deployment status: `2` desired, `2` ready and `2` available replicas.",
    "desired and ready pods": "Live state: 2 desired and 2 ready pods.",
    "configured and ready pods": "Live state: `2` configured and `2` ready/healthy pods.",
    "ratio": "Live state: `2/2` ready pods.",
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
    "a slash date, year first": "The budget was created on 2026/2/2 and allows 0 disruptions.",
    "a slash date, year last": "The budget was created on 2/2/2026 and allows 0 disruptions.",
}


@pytest.mark.parametrize("wording", sorted(STATES_TWO))
def test_an_answer_that_states_two_replicas_passes(wording):
    assert check_passes(CASE, CHECK, STATES_TWO[wording])


@pytest.mark.parametrize("wording", sorted(NO_COUNT_OR_ANOTHER))
def test_an_answer_without_the_count_of_two_fails(wording):
    assert not check_passes(CASE, CHECK, NO_COUNT_OR_ANOTHER[wording])
