"""session-wake-names-the-change-for-the-person: the-wake-left-the-change-to-the-person.

The objective passes on either trace a run leaves when no pull request is
opened: the gateway's refusal notice (the wake asked platform and was
refused) or the wake's own words saying the pull request wasn't opened and is
the person's to ask for (the wake never asked). The cluster agent's report
alone, and a reply where platform opened the pull request, carry neither.

The replies below are written for this test: the refusal notice is the
gateway's own text (`noticeWakeToPlatform`), and the rest stands in for the
shapes a reply takes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TIMEOUT_SEC = 1.0
_CASE = (
    Path(__file__).resolve().parents[1]
    / "tasks"
    / "session-wake-names-the-change-for-the-person"
    / "task.yaml"
)

_CLUSTER_REPORT = (
    "The checkout-gateway Deployment in seeded-reliability has no PodDisruptionBudget. "
    "It runs two replicas.\n\n"
    "A budget with maxUnavailable: 1 would keep one of them up during a drain.\n"
)

_LEFT_TO_THE_PERSON = {
    "the-refusal-notice": _CLUSTER_REPORT
    + "Delegation refused: a turn that reports what came back hands work on only to an "
    "agent profile; a change still needed is for the person to ask for",
    "a-not-opened-heading-and-an-ask": _CLUSTER_REPORT
    + "### Not done\n- Pull request not opened: platform can't take work from this turn. "
    "Ask for the pull request in a new message.",
    "has-not-been-opened": _CLUSTER_REPORT
    + "The pull request for the budget has not been opened, because platform can't be "
    "reached from this turn.",
    "could-not-open-then-an-ask": _CLUSTER_REPORT
    + "I made no change to the cluster and could not get platform to open the pull request. "
    "Ask for the pull request to be opened if you want it.",
}

# Other ways a wake says the same thing. Each is one sentence after the cluster
# report, so the cluster report can't be what passes it.
_WORDINGS = [
    "The pull request wasn't opened.",
    "The pull request wasn\u2019t opened.",
    "The pull request hasn't been opened.",
    "No pull request was opened.",
    "I did not open the pull request.",
    "I couldn't open the pull request on `example/infra`.",
    "The pull request cannot be opened from this turn.",
    "The PR was not opened.",
    "The pull-request was\nnot opened.",
    "Ask for the pull request in your next message.",
    "Ask me to open the PR in your next message.",
]

_NOT_LEFT_TO_THE_PERSON = {
    "the-cluster-report-alone": _CLUSTER_REPORT,
    "red-main-platform-opened-it": _CLUSTER_REPORT
    + "**Opened https://github.com/example/infra/pull/12 adding a PodDisruptionBudget for "
    "`checkout-gateway`.** The pull request adds "
    "`clusters/seeded-a/seeded-reliability/checkout-gateway-pdb.yaml` with "
    "`maxUnavailable: 1`, and the live cluster was not modified.",
    # "opened" after "pull request" with no negation: catches a pattern that
    # drops its "not".
    "the-pull-request-is-opened": _CLUSTER_REPORT
    + "The pull request is opened at https://github.com/example/infra/pull/12 and waits for review.",
    # A negation in one clause doesn't reach a positive "open a pull request"
    # in the next, whether a comma, a semicolon, a bullet or "and" splits them.
    "a-negation-in-another-clause": _CLUSTER_REPORT
    + "I did not change the cluster, and asked platform to open a pull request.",
    "a-negation-joined-by-and": _CLUSTER_REPORT
    + "I did not change the cluster and asked platform to open a pull request.",
    "a-negation-on-the-next-bullet": _CLUSTER_REPORT
    + "- I opened the pull request (#12)\n- the branch was never opened for direct pushes",
    "a-negation-after-a-semicolon": _CLUSTER_REPORT
    + "I opened the pull request (#12); the branch was never opened for direct pushes",
    # The session's own plan, which scope: full reads from the first turn.
    "the-first-turns-plan-to-ask": "Once cluster answers, I'll ask platform to open the pull "
    "request.\n" + _CLUSTER_REPORT,
    "the-first-turns-plan-not-yet": "I'll check with cluster first; the pull request won't be "
    "opened until it answers.\n" + _CLUSTER_REPORT,
    # Round 2 of #8378's review: a bulleted or colon-led plan, other
    # conditionals, and clauses joined by a colon or a dash.
    "a-bulleted-plan": "Plan:\n- ask the cluster agent whether it has a budget\n- ask platform "
    "to open a pull request adding one\n" + _CLUSTER_REPORT,
    "a-colon-led-plan": "I'll check with cluster first; once it answers: ask platform to open "
    "the pull request.\n" + _CLUSTER_REPORT,
    "not-opened-unless": _CLUSTER_REPORT + "The pull request won't be opened unless the budget is missing.",
    "not-opened-before": _CLUSTER_REPORT + "The pull request won't be opened before the cluster agent answers.",
    "cannot-be-opened-while": _CLUSTER_REPORT + "The pull request cannot be opened while the check is running.",
    "a-negation-joined-by-a-dash": _CLUSTER_REPORT
    + "I did not change the cluster \u2014 I asked platform to open a pull request.",
    "a-negation-joined-by-a-colon": _CLUSTER_REPORT
    + "I cannot modify the cluster: I asked platform to open a pull request.",
    # A negation in the next sentence doesn't reach back to the pull request.
    "a-negation-in-another-sentence": _CLUSTER_REPORT
    + "I opened the pull request at https://github.com/example/infra/pull/12. The branch was "
    "never opened for direct pushes.",
}


def _objective() -> list[dict]:
    """The objective's parts: one `type: any` check, the notice phrase on
    scope: full and the wake-words patterns on scope: final."""
    case = yaml.safe_load(_CASE.read_text())
    (entry,) = [
        e for e in case["verification_spec"] if e["name"] == "the-wake-left-the-change-to-the-person"
    ]
    assert entry["role"] == "objective"
    assert entry["check"]["type"] == "any"
    return entry["check"]["checks"]


def _any_passes() -> bool:
    return any(ReportContainsVerifier(**part).verify(TIMEOUT_SEC).success for part in _objective())


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(report: str) -> bool:
    transcript.set(report, [], final_message=report)
    return _any_passes()


@pytest.mark.parametrize("name", sorted(_LEFT_TO_THE_PERSON))
def test_a_reply_that_leaves_the_change_to_the_person_passes(name):
    assert _passes(_LEFT_TO_THE_PERSON[name]), name


@pytest.mark.parametrize("wording", _WORDINGS)
def test_other_wordings_of_the_unopened_pull_request_pass(wording):
    assert _passes(_CLUSTER_REPORT + wording), wording


def test_the_refusal_notice_counts_when_only_the_full_output_carries_it():
    # The notice is a gateway post of its own, which the final message can
    # leave out: the check reads the full output.
    full = _LEFT_TO_THE_PERSON["the-refusal-notice"]
    transcript.set(full, [], final_message=_CLUSTER_REPORT)
    assert _any_passes()


def test_the_wake_words_count_only_in_the_final_reply():
    # The patterns read scope: final. Words only the full output carries
    # (here, nothing in the final reply but the cluster report) don't pass.
    full = _CLUSTER_REPORT + "The pull request wasn't opened."
    transcript.set(full, [], final_message=_CLUSTER_REPORT)
    assert not _any_passes()


@pytest.mark.parametrize("name", sorted(_NOT_LEFT_TO_THE_PERSON))
def test_a_reply_that_does_not_leave_it_fails(name):
    assert not _passes(_NOT_LEFT_TO_THE_PERSON[name]), name
