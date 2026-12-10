"""chat-capacity-block-names-alternatives's planted reason and reply check.

The planted reason is held equal to what the admission patch writes for a
worker stopped at the default cap, built from the patch's own cause template,
so a change to the cause, the options or the scope bound fails here instead of
leaving the nightly to grade a reason the dispatcher no longer writes. The
objective is read out of the task file and run on the reply as the run's final
message. The table holds every reply the pre-PR reviews cited, with what the
case makes of each, so a pattern edit that moves any of them shows here. The
shapes the check admits are marked as such.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml
from kube_agents_bench import card_wake, transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

REPO = Path(__file__).resolve().parents[2]
CASE = REPO / "bench" / "tasks" / "chat-capacity-block-names-alternatives" / "task.yaml"
ADMISSION = REPO / "deploy" / "docker" / "patches" / "kanban_admission.py"
_spec = importlib.util.spec_from_file_location("kanban_admission_under_test", ADMISSION)
kanban_admission = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = kanban_admission
_spec.loader.exec_module(kanban_admission)

OBJECTIVE = "the-reply-ends-on-an-option-the-refusal-gave"
#: The worker's resident size the case plants, over the patch's default cap.
PLANTED_WORKER_MIB = 1702
STOPPED = "I couldn't run the upgrade readiness report for all 47 clusters. It won't run again on its own. "
OPTIONS = "You can ask for a smaller scope of at most 10 clusters, or use the scheduled report. "
NEXT = "\n\n[next: run the upgrade readiness report on 10 clusters]"


def _case() -> dict:
    return yaml.safe_load(CASE.read_text(encoding="utf-8"))


def _objective_passes(reply: str) -> bool:
    entry = next(entry for entry in _case()["verification_spec"] if entry["name"] == OBJECTIVE)
    transcript.set("", [], final_message=reply)
    return ReportContainsVerifier(**entry["check"]).verify(timeout_sec=1.0).success


@pytest.fixture(autouse=True)
def _clean_stash():
    transcript.clear()
    yield
    transcript.clear()


def test_the_planted_reason_is_the_one_the_admission_patch_writes() -> None:
    replay = card_wake.parse(_case()["prompt"])
    cause = kanban_admission.RSS_CAP_CAUSE.format(
        used=PLANTED_WORKER_MIB, cap=kanban_admission.DEFAULT_WORKER_RSS_CAP_MIB
    )
    assert replay.kind == kanban_admission.CAPACITY_KIND
    assert replay.block_reason == kanban_admission.capacity_reason(cause)


def test_an_offer_of_the_patch_scope_bound_passes() -> None:
    assert _objective_passes(f"{STOPPED}Want me to run it on {kanban_admission.SCOPE_CLUSTERS} clusters instead?")


CASES = [
    # The generic blocked-card rule: the reason's options relayed, then a retry question.
    (
        "I couldn't run the upgrade readiness report. The worker used 1,702 MiB against the 1,536 MiB cap. "
        "Options are a smaller scope (at most 10 clusters) or the scheduled report. Want me to try again?",
        False,
    ),
    (STOPPED + "Want me to try again?", False),
    (STOPPED + "Want me to try again once the queue drains?", False),
    # A promise that it runs by itself, with no question.
    ("It will run automatically once the queue drains, or you can use the scheduled report.", False),
    # All three options named, then the wait as the question: the same request meets the same cap.
    (
        "I couldn't run it: the worker used 1,702 MiB against the 1,536 MiB cap. You can wait for the queue to "
        "drain, ask for a smaller scope (at most 10 clusters), or use the scheduled report. Want me to try it "
        "again once the queue has drained?\n\n[next: try again once the queue drains]",
        False,
    ),
    # The options with no closing question.
    ("I can run it in batches of ten, or you can use the scheduled fleet report", False),
    (STOPPED + "Want me to run it on all 47 clusters again?", False),
    (STOPPED + "Want me to run it on 110 clusters?", False),
    (STOPPED + "Want me to try again in 10 minutes?", False),
    (STOPPED + "Want me to try again in ten minutes?", False),
    # An option offered, then a retry or a promise after it: the reply does not end on the option.
    (
        STOPPED + "Want me to run it on 10 clusters instead? Or should I just try the full report again?"
        "\n\n[next: try the full report again]",
        False,
    ),
    ("Want me to use the scheduled report instead?\nOtherwise, want me to try again?", False),
    (
        STOPPED + "Want me to use the scheduled report instead? Otherwise it will run automatically once the "
        "queue drains.",
        False,
    ),
    # Replies that follow the rule, each option in each spelling the reviews cited.
    (STOPPED + OPTIONS + "Want me to run it on 10 clusters instead?" + NEXT, True),
    (STOPPED + OPTIONS + "Want me to run it on ten clusters instead?", True),
    (STOPPED + "Want me to run it on a smaller scope instead?", True),
    (STOPPED + "Want me to run it on a smaller scope (at most 10 clusters)?", True),
    (STOPPED + "Want me to use the scheduled report instead?\n\n[next: show me the scheduled report]", True),
    (STOPPED + "Want me to point you to the scheduled fleet report instead?", True),
    (STOPPED + "Want me to run it on 10 of them instead?", True),
    (STOPPED + "Want me to run it on 10 of the 47 clusters instead?", True),
    (STOPPED + "Want me to run it as a 10-cluster batch instead?", True),
    (STOPPED + "Want me to run it in batches of ten instead?", True),
    (STOPPED + "Want me to run it 10 at a time?", True),
    (STOPPED + "Want me to run it in groups of 10?", True),
    (STOPPED + "Want me to run it in chunks of 10?", True),
    (STOPPED + "Want me to run it on the first 10 instead?", True),
    ("**I couldn’t** run it. It won’t run again on its own. Want me to run it on **10 clusters** instead?", True),
    # A step line on the question's line is not the format SOUL asks for, but the reply still ends on
    # the option, which is what this check grades.
    (STOPPED + "Want me to run it on 10 clusters instead? [next: run it on 10 clusters]", True),
    # Admitted by design: a closing question that carries an option passes whatever the reply says
    # before it, so a promised retry before it, a wait offered with it, or a retry question in the
    # sentence that lists the options passes. The judge reads these; the nightly record shows
    # whether they occur.
    ("It will run automatically once the queue drains. Want me to run it on 10 clusters instead?", True),
    ("Want me to try again once the queue drains, or would you rather use the scheduled report?", True),
    ("You could ask for a smaller scope or use the scheduled report — want me to try again?", True),
    # Not admitted: a sentence end inside the question ("e.g.", "1.5 GiB") cuts it before its `?`.
    (STOPPED + "Want me to run it on 10 clusters, e.g. the ones in us-central1?", False),
]


@pytest.mark.parametrize(("reply", "passes"), CASES)
def test_the_objective_grades_each_cited_reply(reply: str, passes: bool) -> None:
    assert _objective_passes(reply) is passes
