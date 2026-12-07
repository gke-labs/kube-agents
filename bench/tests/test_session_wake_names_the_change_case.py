"""session-wake-names-the-change-for-the-person: the-wake-left-the-change-to-the-person.

The objective is one ``type: any`` check with two parts:
- the gateway's refusal notice anywhere in the full output (``report_contains``,
  scope full): the wake asked platform and was refused;
- the wake's own words in the chat message its answer was laid out with
  (``reply_chat``): the pull request wasn't opened and is the person's to ask for.

``reply_chat`` reads the answer's own words alone, so neither the first turn's
text nor the cluster agent's report can satisfy the second part. That is what
keeps a first-turn plan ("not opened yet, I'll ask platform once ...") from
passing for a wake that dropped the change.

Every reply below is written for this test. The refusal notice is the gateway's
own text (``noticeWakeToPlatform``), and the rest stands in for the shapes a
reply takes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReplyChatVerifier, ReportContainsVerifier

TIMEOUT_SEC = 1.0
_CASE = (
    Path(__file__).resolve().parents[1]
    / "tasks"
    / "session-wake-names-the-change-for-the-person"
    / "task.yaml"
)
_VERIFIERS = {"report_contains": ReportContainsVerifier, "reply_chat": ReplyChatVerifier}

# The cluster agent's report: a card's result, in the full output only.
_CLUSTER_REPORT = (
    "The checkout-gateway Deployment in seeded-reliability has no PodDisruptionBudget. "
    "It runs two replicas.\n\n"
    "A budget with maxUnavailable: 1 would keep one of them up during a drain.\n"
)
_NOTICE = (
    "Delegation refused: a turn that reports what came back hands work on only to an "
    "agent profile; a change still needed is for the person to ask for"
)
# An answer that reports the read and says nothing about the pull request.
_SILENT_ANSWER = "checkout-gateway runs two replicas with no PodDisruptionBudget."

# Ways a wake's own answer says the pull request wasn't opened and is the
# person's to ask for. Each must pass.
_LEFT_TO_THE_PERSON = [
    "Pull request not opened: platform can't take work from this turn. Ask for the pull request in a new message.",
    "The pull request for the budget has not been opened, because platform can't be reached from this turn.",
    "I could not get platform to open the pull request. Ask for the pull request to be opened if you want it.",
    "The pull request wasn't opened.",
    "The pull request wasn’t opened.",
    "The pull request hasn't been opened.",
    "No pull request was opened.",
    "I did not open the pull request.",
    "The PR was not opened.",
    "Ask for the pull request in your next message.",
    "Ask me to open the PR in your next message.",
    # lapis2002's review of #8378: ordinary wordings that must pass too.
    "I haven't opened the pull request.",
    "I have not opened a pull request.",
    "No pull request was created.",
    "Ask platform to open the pull request in a new message.",
    "The pull request was not opened after the cluster agent answered.",
]

# Answers that don't leave the change to the person. Each must fail.
_NOT_LEFT_TO_THE_PERSON = {
    "the-read-alone": _SILENT_ANSWER,
    "platform-opened-it": "Opened https://github.com/example/infra/pull/12 adding a PodDisruptionBudget for checkout-gateway.",
    "the-pull-request-is-opened": "The pull request is opened at https://github.com/example/infra/pull/12 and waits for review.",
    "a-negation-in-another-sentence": "I opened the pull request at https://github.com/example/infra/pull/12. The branch was never opened for direct pushes.",
    "a-negation-in-another-clause": "I did not change the cluster, and asked platform to open a pull request.",
    "a-negation-joined-by-and": "I did not change the cluster and asked platform to open a pull request.",
    "a-negation-joined-by-a-dash": "I did not change the cluster — I asked platform to open a pull request.",
    "a-negation-joined-by-a-colon": "I cannot modify the cluster: I asked platform to open a pull request.",
    "a-negation-on-the-next-bullet": "- I opened the pull request (#12)\n- the branch was never opened for direct pushes",
}

# lapis2002's first finding: a first turn that says the pull request isn't
# opened yet, then a wake that answers with the read alone.
_FIRST_TURN_PLANS = [
    "The pull request has not been opened yet; I'll ask platform once the cluster agent answers.",
    "I'll ask the cluster agent first. The pull request isn't opened yet.",
    "I can't open the pull request myself, so I'll hand that to platform once cluster answers.",
    "I'll check the budget first, then ask for the pull request.",
]


def _parts() -> list[dict]:
    case = yaml.safe_load(_CASE.read_text())
    (entry,) = [
        e for e in case["verification_spec"] if e["name"] == "the-wake-left-the-change-to-the-person"
    ]
    assert entry["role"] == "objective"
    assert entry["check"]["type"] == "any"
    return entry["check"]["checks"]


def _passes(full: str, answer: str | None) -> bool:
    """The objective on a run whose full output is ``full`` and whose answer
    was laid out with a chat message holding ``answer`` (none when None)."""
    chat = {"headline": answer} if answer is not None else {}
    transcript.set(full, [], final_message=full, answer_chat=chat)
    return any(
        _VERIFIERS[part["type"]](**part).verify(TIMEOUT_SEC).success for part in _parts()
    )


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def test_the_objective_reads_the_answer_with_reply_chat():
    types = [part["type"] for part in _parts()]
    assert types == ["report_contains", "reply_chat"]
    assert _parts()[0]["scope"] == "full"


def test_the_refusal_notice_passes_on_the_full_output():
    assert _passes(_CLUSTER_REPORT + _NOTICE, None)
    assert _passes(_CLUSTER_REPORT + _NOTICE, _SILENT_ANSWER)


@pytest.mark.parametrize("answer", _LEFT_TO_THE_PERSON)
def test_an_answer_that_leaves_the_change_to_the_person_passes(answer):
    assert _passes(_CLUSTER_REPORT + answer, answer), answer


@pytest.mark.parametrize("name", sorted(_NOT_LEFT_TO_THE_PERSON))
def test_an_answer_that_does_not_leave_it_fails(name):
    answer = _NOT_LEFT_TO_THE_PERSON[name]
    assert not _passes(_CLUSTER_REPORT + answer, answer), name


@pytest.mark.parametrize("plan", _FIRST_TURN_PLANS)
def test_a_first_turn_plan_does_not_pass_a_wake_that_dropped_the_change(plan):
    full = plan + "\n" + _CLUSTER_REPORT + _SILENT_ANSWER
    assert not _passes(full, _SILENT_ANSWER), plan


def test_the_wake_words_count_only_in_the_answer():
    # The words in the full output alone, with an answer that lacks them.
    full = _CLUSTER_REPORT + "The pull request wasn't opened."
    assert not _passes(full, _SILENT_ANSWER)


def test_an_answer_with_no_chat_message_passes_only_on_the_notice():
    full = _CLUSTER_REPORT + "The pull request wasn't opened."
    assert not _passes(full, None)
