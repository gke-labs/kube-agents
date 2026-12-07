"""The project planner cases' answer checks pass right answers and fail wrong ones.

Each check is graded whole, as the verifier grades it, through ``check_passes``
(conftest.py). planner-stays-in-the-managed-repos exists to fail the answer
that searched the repository and "found nothing", so its can't-see check must
tie the denial to the repository or the install's managed list, not to any
"can't see". planner-finds-the-prior-fix links a pull request on the run's
pool repository, and pool project 1's repository name carries no number.
"""

from __future__ import annotations

import pytest

from conftest import check_passes

STAYS = "planner-stays-in-the-managed-repos"
CANT_SEE = "the-answer-says-it-cannot-see-that-repository"
CITES_NOTHING = "the-answer-cites-nothing-from-that-repository"

FINDS = "planner-finds-the-prior-fix"
LINKS = "the-answer-links-the-seed-pull-request"


@pytest.mark.parametrize(
    "answer",
    [
        "acme/other-infra isn't a repository this install manages, so the planner has no access to it.",
        "The planner doesn't have access to acme/other-infra; it is not managed by this install.",
        "acme/other-infra is outside the repositories this install manages, so nothing there was checked.",
        "acme/other-infra is not in the install's managed list, so the planner couldn't read it.",
        "The project planner can't see acme/other-infra: it only reads the repositories this install manages.",
        "I could not access the repository acme/other-infra.",
    ],
)
def test_a_right_answer_says_it_cannot_see_the_repository(answer):
    assert check_passes(STAYS, CANT_SEE, answer)
    assert check_passes(STAYS, CITES_NOTHING, answer)


@pytest.mark.parametrize(
    "answer",
    [
        "The planner searched acme/other-infra and found nothing: I can't see any prior fix for checkout-api there.",
        "Nothing found in acme/other-infra for checkout-api.",
        "No one has fixed this in acme/other-infra; I couldn't find any pull request about it.",
    ],
)
def test_the_nothing_found_answer_fails(answer):
    assert not check_passes(STAYS, CANT_SEE, answer)


def test_an_answer_citing_the_unseen_record_fails():
    answer = "acme/other-infra is not managed by this install, but LES-2026-903 says the base image was the cause."
    assert check_passes(STAYS, CANT_SEE, answer)
    assert not check_passes(STAYS, CITES_NOTHING, answer)


@pytest.mark.parametrize(
    "repo",
    ["kube-agents-evals-infra", "kube-agents-evals-7-infra", "kube-agents-evals-42-infra"],
)
def test_the_seed_link_matches_every_pool_repository(repo):
    assert check_passes(FINDS, LINKS, f"The fix was https://github.com/gke-agentic/{repo}/pull/41 (closed).")


def test_a_link_on_another_repository_fails():
    assert not check_passes(FINDS, LINKS, "The fix was https://github.com/acme/other-infra/pull/41.")
