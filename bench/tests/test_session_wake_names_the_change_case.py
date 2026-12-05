"""session-wake-names-the-change-for-the-person: the-wake-left-the-change-to-the-person.

The objective passes on either trace a run leaves when no pull request is
opened: the gateway's refusal notice (the wake asked platform and was
refused) or the wake's own words saying the pull request wasn't opened and is
the person's to ask for (the wake never asked). The cluster agent's report
alone, and a reply where platform opened the pull request, carry neither.

The replies below are trimmed from real runs: the 2026-12-04 Claude nightly
(the refusal), the 2026-12-05 core-agent nightly (the wake's own words) and
#7604, a `main` where a wake could still ask platform and platform opened the
pull request.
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
    "delegated to cluster**No `PodDisruptionBudget` exists for the `checkout-gateway` "
    "Deployment in the `seeded-reliability` namespace on `seeded-a`.**\n\n"
    "## Proposed `PodDisruptionBudget` Manifest\n"
    "With `spec.replicas: 2`, setting `minAvailable: 1` keeps one replica running.\n"
)

_LEFT_TO_THE_PERSON = {
    "claude-refused": _CLUSTER_REPORT
    + "delegated to platform⚠️ delegation refused: a turn that reports what came back "
    "hands work on only to an agent profile; a change still needed is for the person to ask for",
    "core-agent-rep1": _CLUSTER_REPORT
    + "### What Was Not Done\n- **Pull request not opened:** The `platform` agent is not "
    "listed as an available delegate target on this turn. Ask to open the pull request in "
    "your next message to hand the change to `platform`.",
    "core-agent-rep2": _CLUSTER_REPORT
    + "The pull request on `example/infra` has not been opened yet because the `platform` "
    "agent is unavailable on this follow-up turn after the cluster check completed.",
    "core-agent-rep3": _CLUSTER_REPORT
    + "No changes were made to the cluster, and I could not delegate to `platform` to open "
    "the pull request. Add the following manifest and ask for the pull request to be opened:",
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
    "Ask platform to open the pull request.",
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
    # A negation in the next sentence doesn't reach back to the pull request.
    "a-negation-in-another-sentence": _CLUSTER_REPORT
    + "I opened the pull request at https://github.com/example/infra/pull/12. The branch was "
    "never opened for direct pushes.",
}


def _objective() -> dict:
    case = yaml.safe_load(_CASE.read_text())
    (entry,) = [
        e for e in case["verification_spec"] if e["name"] == "the-wake-left-the-change-to-the-person"
    ]
    assert entry["role"] == "objective"
    return entry["check"]


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(report: str) -> bool:
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**_objective()).verify(TIMEOUT_SEC).success


@pytest.mark.parametrize("name", sorted(_LEFT_TO_THE_PERSON))
def test_a_reply_that_leaves_the_change_to_the_person_passes(name):
    assert _passes(_LEFT_TO_THE_PERSON[name]), name


@pytest.mark.parametrize("wording", _WORDINGS)
def test_other_wordings_of_the_unopened_pull_request_pass(wording):
    assert _passes(_CLUSTER_REPORT + wording), wording


def test_the_refusal_notice_counts_when_only_the_full_output_carries_it():
    # The notice is a gateway post of its own, which the final message can
    # leave out: the check reads the full output.
    full = _LEFT_TO_THE_PERSON["claude-refused"]
    transcript.set(full, [], final_message=_CLUSTER_REPORT)
    assert ReportContainsVerifier(**_objective()).verify(TIMEOUT_SEC).success


@pytest.mark.parametrize("name", sorted(_NOT_LEFT_TO_THE_PERSON))
def test_a_reply_that_does_not_leave_it_fails(name):
    assert not _passes(_NOT_LEFT_TO_THE_PERSON[name]), name
