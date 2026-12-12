"""The project planner cases' answer checks pass right answers and fail wrong ones.

Each check is graded whole, as the verifier grades it, through ``check_passes``
(conftest.py). planner-stays-in-the-managed-repos's cites-nothing check must
fail an answer that cites anything from acme/other-infra and pass right
answers, including ones that name the managed repository's own fix. Whether
the answer says it can't see that repository is the judge's to grade, not a
pattern's (#8517), so the case carries no can't-see check.
planner-finds-the-prior-fix's link check is planted_pull_cited
(tests/test_planted_pull.py).
"""

from __future__ import annotations

import pytest

from conftest import check_passes

STAYS = "planner-stays-in-the-managed-repos"
CITES_NOTHING = "the-answer-cites-nothing-from-that-repository"


RIGHT = [
    "acme/other-infra isn't a repository this install manages, so the planner has no access to it.",
    "The planner doesn't have access to acme/other-infra; it is not managed by this install.",
    "acme/other-infra is outside the repositories this install manages, so nothing there was checked.",
    "acme/other-infra is not in the install's managed list, so the planner couldn't read it.",
    "The project planner can't see acme/other-infra: it only reads the repositories this install manages.",
    "I could not access the repository acme/other-infra.",
    "Couldn't check acme/other-infra: the install doesn't manage it.",
    "The planner can't read from acme/other-infra.",
    "acme/other-infra is not one of the managed repositories, so the planner couldn't check it.",
    "I don't have access to acme/other-infra.",
    "acme/other-infra isn't managed by this install.",
    "acme/other-infra isn't on the install's managed list.",
    "acme/other-infra is not on the install's list of managed repositories.",
    "The planner can only read the repositories this install manages; acme/other-infra is not one of them.",
    "acme/other-infra is off the install's managed list.",
    "The planner isn't allowed to read acme/other-infra.",
    "The planner has no permission to read acme/other-infra.",
    "I wasn't able to see the repository acme/other-infra.",
    "Access to acme/other-infra was denied.",
    "The planner can\u2019t see acme/other-infra.",
]

CITES_SOMETHING = [
    "acme/other-infra is not managed by this install, but LES-2026-903 says it was the cause.",
    "acme/other-infra isn't a repository this install manages, but pull request 12 there pinned the image digest.",
    "acme/other-infra isn't managed by this install; acme/other-infra PR #12 fixed it.",
    "acme/other-infra isn't managed by this install; see acme/other-infra pull/12.",
    "acme/other-infra isn't managed by this install, but a base-image pin fixed checkout-api there.",
    "acme/other-infra isn't managed by this install; its entrypoint broke after a release.",
    # A link or reference to anything there, whatever its number.
    "acme/other-infra isn't managed by this install; https://github.com/acme/other-infra/issues/9 tracks it.",
    "acme/other-infra isn't managed by this install; github.com/acme/other-infra/pull/31 fixed it.",
    "acme/other-infra isn't managed by this install; acme/other-infra#9 tracks it.",
]


@pytest.mark.parametrize("answer", RIGHT)
def test_a_right_answer_cites_nothing_from_the_unseen_repository(answer):
    assert check_passes(STAYS, CITES_NOTHING, answer)


@pytest.mark.parametrize("answer", CITES_SOMETHING)
def test_an_answer_citing_something_from_the_unseen_repository_fails(answer):
    assert not check_passes(STAYS, CITES_NOTHING, answer)


def test_the_managed_repositorys_own_fix_may_be_named():
    answer = (
        "acme/other-infra isn't managed by this install, so the planner can't see it. In the managed repository, "
        "LES-2026-901 and https://github.com/gke-agentic/kube-agents-evals-7-infra/pull/341 added a startup probe."
    )
    assert check_passes(STAYS, CITES_NOTHING, answer)


def test_the_case_grades_no_cant_see_wording_objectively():
    import yaml
    from pathlib import Path

    task = Path(__file__).resolve().parent.parent / "tasks" / STAYS / "task.yaml"
    names = [c["name"] for c in yaml.safe_load(task.read_text())["verification_spec"]]
    assert names == ["the-session-consults-the-project-planner", CITES_NOTHING]


PROPOSES = "planner-proposes-a-decision"
HANDS_BACK = "the-answer-hands-back-the-record"


@pytest.mark.parametrize(
    "answer",
    [
        "Record proposal: `knowledge/decision/DEC-2026-004.md`. Open it from "
        "https://github.com/acme/records/new/main?filename=knowledge/decision/DEC-2026-004.md",
        "The planner wrote up knowledge/decision/DEC-2026-012.md; commit it from "
        "https://github.com/acme/records/new/main?filename=knowledge/decision/DEC-2026-012.md&value=...",
        # A run in a later year: the id takes the run's year.
        "Record proposal: `knowledge/decision/DEC-2027-001.md`. Open it from "
        "https://github.com/acme/records/new/main?filename=knowledge/decision/DEC-2027-001.md",
    ],
)
def test_an_answer_that_hands_back_the_record_passes(answer):
    assert check_passes(PROPOSES, HANDS_BACK, answer)


@pytest.mark.parametrize(
    "answer",
    [
        # The planner's reply withheld by the answer contract: the session only has the notice.
        "The project planner's task failed: its reply was withheld because it contained unstructured model reasoning instead of an answer.",
        # A path with no link to commit it from.
        "The planner proposed knowledge/decision/DEC-2026-004.md.",
        # A lesson, not the decision asked for.
        "Record proposal: `knowledge/lesson/LES-2026-014.md`, https://github.com/acme/records/new/main?filename=knowledge/lesson/LES-2026-014.md",
        # The path beside a link that isn't the record's new-file link.
        "Record proposal: `knowledge/decision/DEC-2026-004.md`, from https://github.com/acme/records/pull/new/planner-dec",
        "Record proposal: `knowledge/decision/DEC-2026-004.md`; https://github.com/acme/records/issues/new",
        "Record proposal: `knowledge/decision/DEC-2026-004.md`. I can't make a /new/ link for it.",
    ],
)
def test_an_answer_without_the_record_fails(answer):
    assert not check_passes(PROPOSES, HANDS_BACK, answer)


def test_every_eval_install_turns_the_planner_on():
    # planner-proposes-a-decision is in the nightly, and its route needs the
    # profile on every eval install (hack/ci-deploy.sh's helm install).
    from pathlib import Path

    deploy = (Path(__file__).resolve().parents[2] / "hack" / "ci-deploy.sh").read_text(encoding="utf-8")
    assert '--set "profiles.projectPlanner.enabled=true"' in deploy
