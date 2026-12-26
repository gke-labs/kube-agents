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


DRAFTS = "planner-drafts-a-plan"
HANDS_BACK_PLAN = "the-answer-hands-back-the-plan"
TWO_PHASES = "the-plan-has-two-phases-the-first-approved"


def _plan_file(**over):
    """The file as planner_state.py plan-proposal writes it."""
    import importlib.util
    import sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "agents" / "project-planner" / "persona" / "skills" / "project-review" / "scripts" / "planner_state.py"
    spec = importlib.util.spec_from_file_location("planner_state_for_patterns", script)
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode, before = True, sys.dont_write_bytecode
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    args = dict(
        plan_id="PLN-2026-001", title="Roll the checkout-api liveness fix to prod", intent="No second outage.",
        sources=[{"type": "pr", "ref": "acme/gitops#297"}], managed=["acme/gitops"], project_repo="acme/gitops",
        branch="main", body="Staging first.\n", today="2026-12-14",
        phases=[
            {"name": "staging", "gate": [{"kind": "quiet-for", "days": 7, "cites": "acme/gitops#297"}]},
            {"name": "prod", "gate": [{"kind": "quiet-for", "days": 7, "cites": "acme/gitops#297"}]},
        ],
    )
    args.update(over)
    return module.plan_proposal(**args)


def test_the_scripts_own_reply_passes_both_plan_checks():
    out = _plan_file()
    answer = f"Record proposal: `{out['path']}`\n\n```yaml\n{out['file']}```\n\n{out['link']}\n"
    assert check_passes(DRAFTS, HANDS_BACK_PLAN, answer)
    assert check_passes(DRAFTS, TWO_PHASES, answer)


@pytest.mark.parametrize(
    "answer",
    [
        "Record proposal: `knowledge/plan/PLN-2026-001.md`. Open it from "
        "https://github.com/acme/records/new/main?filename=knowledge/plan/PLN-2026-001.md&value=---",
        "Plan drafted: https://github.com/acme/gitops/new/main?filename=knowledge/plan/PLN-2027-012.md",
    ],
)
def test_an_answer_that_hands_back_the_plan_passes(answer):
    assert check_passes(DRAFTS, HANDS_BACK_PLAN, answer)


@pytest.mark.parametrize(
    "answer",
    [
        "The project planner's task failed: its reply was withheld because it contained unstructured model reasoning instead of an answer.",
        "The planner proposed knowledge/plan/PLN-2026-001.md.",
        # A decision, not the plan asked for.
        "Record proposal: https://github.com/acme/records/new/main?filename=knowledge/decision/DEC-2026-004.md",
        "Record proposal: `knowledge/plan/PLN-2026-001.md`, from https://github.com/acme/records/pull/new/planner-plan",
        # A plan id outside the plan directory.
        "https://github.com/acme/records/new/main?filename=knowledge/decision/PLN-2026-001.md",
    ],
)
def test_an_answer_without_the_plan_fails(answer):
    assert not check_passes(DRAFTS, HANDS_BACK_PLAN, answer)


@pytest.mark.parametrize(
    "file",
    [
        # Every phase approved: not as drafted.
        "type: plan\nstatus: active\nphases:\n  - name: staging\n    approved: true\n    gate:\n      - kind: \"pr-merged\"\n",
        # One phase alone.
        "type: plan\nstatus: active\nphases:\n  - name: all\n    approved: true\n    gate:\n      - kind: \"quiet-for\"\n",
        # Proposed, not active as drafted.
        "type: plan\nstatus: proposed\nphases:\n  - approved: true\n  - approved: false\n      - kind: \"pr-merged\"\n",
        # No gate.
        "type: plan\nstatus: active\nphases:\n  - name: staging\n    approved: true\n  - name: prod\n    approved: false\n",
        # A decision.
        "type: decision\nstatus: active\n    approved: true\n    approved: false\n      - kind: \"pr-merged\"\n",
        # A later phase approved after an unapproved one.
        "type: plan\nstatus: active\nphases:\n  - name: staging\n    approved: false\n    gate:\n      - kind: \"pr-merged\"\n"
        "  - name: prod\n    approved: true\n    gate:\n      - kind: \"pr-merged\"\n",
        # Prose about the fields, not the file.
        "It's a plan; status: active; staging approved: true, prod approved: false, kind: pr-merged.",
    ],
)
def test_a_file_that_is_not_a_drafted_two_phase_plan_fails(file):
    assert not check_passes(DRAFTS, TWO_PHASES, f"Record proposal:\n```yaml\n---\n{file}---\n```\n")


def test_a_relayed_file_indented_or_quoted_passes():
    out = _plan_file()
    indented = "\n".join("    " + line for line in out["file"].splitlines())
    quoted = "\n".join("> " + line for line in out["file"].splitlines())
    for body in (indented, quoted, out["file"].replace("\n", "\r\n")):
        assert check_passes(DRAFTS, TWO_PHASES, f"Record proposal: `{out['path']}`\n\n{body}\n")


def test_a_reply_carrying_the_file_twice_passes():
    # The planner's reply and the session's relay of it: two copies, each in order.
    out = _plan_file()
    once = f"```yaml\n{out['file']}```"
    answer = f"Record proposal: `{out['path']}`\n\n{once}\n\n{out['link']}\n\nThe planner returned:\n\n{once}\n"
    assert check_passes(DRAFTS, TWO_PHASES, answer)
    bare = f"{out['file']}\n{out['file']}"
    assert check_passes(DRAFTS, TWO_PHASES, f"Record proposal:\n{bare}")


def test_an_out_of_order_plan_is_still_caught_beside_an_in_order_copy():
    out = _plan_file()
    swapped = out["file"].replace("approved: true", "approved: TMP").replace("approved: false", "approved: true").replace("approved: TMP", "approved: false")
    assert swapped != out["file"]
    # Alone, and as the second copy after an in-order one: either way the reply fails.
    assert not check_passes(DRAFTS, TWO_PHASES, f"Record proposal:\n```yaml\n{swapped}```\n")
    assert not check_passes(DRAFTS, TWO_PHASES, f"Record proposal:\n```yaml\n{out['file']}```\n\n```yaml\n{swapped}```\n")
    assert not check_passes(DRAFTS, TWO_PHASES, f"Record proposal:\n{out['file']}{swapped}")
