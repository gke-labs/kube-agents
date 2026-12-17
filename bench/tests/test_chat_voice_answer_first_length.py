"""chat-voice-answer-first's length ceiling, read from the case file.

The case's answer_first check holds a delegated answer to one bold sentence,
a little evidence and no restatement. Its length cap is a secondary guard: the
shape guards (at most four sentences, no heading, no recap line) are what tell
an answer from a report. A right answer that names the pods a health question
asks about can run long only because generated pod names are long, so the cap
sits above those answers and below a reply that is long for its own sake.

These run the case's own check, loaded from its task.yaml, so a change to the
case's limits is a change here. Every fixture is invented for this file: the
pod and node names, the figures and the sentences (.agents/rules/public_surfaces.md).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import _ANSWER_LINK, _UNSHOWN_MARKUP, AnswerFirstVerifier, _visible

TASK = Path(__file__).resolve().parent.parent / "tasks" / "chat-voice-answer-first" / "task.yaml"
CHECK = "the-answer-opens-on-one-bold-sentence-and-stops"
ACK = "checking platform-agent-host."


def _check() -> AnswerFirstVerifier:
    doc = yaml.safe_load(TASK.read_text())
    (entry,) = [c for c in doc["verification_spec"] if c.get("name") == CHECK]
    return AnswerFirstVerifier(**entry["check"])


def _passes(result: str) -> tuple[bool, str]:
    transcript.set(ACK, [], final_message=f"{ACK}\n\nResult of delegated task t_00000001:\n{result}")
    outcome = _check().verify(timeout_sec=1.0)
    return outcome.success, outcome.reason


def _shown(result: str) -> int:
    """The length the check counts: step lines dropped, a link as its text,
    bold and code markers not at all (AnswerFirstVerifier._defects)."""
    return len(_UNSHOWN_MARKUP.sub("", _ANSWER_LINK.sub(r"\1", _visible(result.strip()))))


@pytest.fixture(autouse=True)
def _clean_stash():
    transcript.clear()
    yield
    transcript.clear()


# Right answers that name three finished Job pods, in code spans and plain:
# one bold lead answering both halves of the ask, then the evidence.
NAMED_IN_CODE = (
    "**Two of the three things you asked about are fine: no node on platform-agent-host reports "
    "MemoryPressure, and the only pods outside kube-system that aren't Running are 3 finished Jobs.** "
    "Those are `nightly-backup-snapshot-29051140-q8r2t`, `orders-db-migrate-v2-schema-7c41d9e0-mn5wx` "
    "and `cert-rotation-check-0f3a8b27c1-zp4kd` in `batch-ops`, each phase `Succeeded` with its "
    "container `Completed`, so nothing is crash-looping, stuck Pending or waiting on an image pull. "
    "Across the 3 nodes the kubelet says `KubeletHasSufficientMemory`, and working-set memory sits "
    "between `11%` and `27%` of allocatable, the highest being on the spot node "
    "`gk3-demo-pool-b-7e2c91aa-h4vq`."
)
NAMED_PLAIN = (
    "**No node on platform-agent-host is under memory pressure, and every pod outside kube-system is "
    "Running apart from 3 Job pods that finished cleanly.** The finished ones are "
    "nightly-backup-snapshot-29051140-q8r2t, orders-db-migrate-v2-schema-7c41d9e0-mn5wx and "
    "cert-rotation-check-0f3a8b27c1-zp4kd, all Succeeded with reason Completed in the batch-ops "
    "namespace, and the remaining 52 pods report Ready with no restarts worth noting and no pod waiting "
    "on an image or a volume. Each of the 3 nodes shows MemoryPressure=False, with 11% to 27% of memory "
    "in use and requests reaching 84% of allocatable on the busiest one, gk3-demo-pool-b-7e2c91aa-h4vq."
)

# Four sentences, no heading, no recap: report-shaped only by its length.
NEAR_CEILING = (
    "**No node on platform-agent-host is under memory pressure, and nothing outside kube-system is "
    "failing.** The only pods that aren't Running are three finished Jobs in batch-ops, "
    "nightly-backup-snapshot-29051140-q8r2t, orders-db-migrate-v2-schema-7c41d9e0-mn5wx and "
    "cert-rotation-check-0f3a8b27c1-zp4kd, each Succeeded with reason Completed once its scheduled work "
    "was done, while the other 52 pods outside kube-system report Running and Ready. The three nodes all "
    "show Ready=True and MemoryPressure=False with 11% to 27% of memory in use, and requests reach 84% "
    "of allocatable on one of them, which still leaves some room but makes it the node to watch first. "
    "Want me to break that node's memory requests down by workload and namespace so you can see which "
    "deployments reserve the most of it?"
)
OVER_CEILING = NEAR_CEILING.replace(
    "report Running and Ready.",
    "report Running and Ready, none of them restarted in the past day, and no pod anywhere is Pending for "
    "want of capacity or blocked on a volume.",
)


@pytest.mark.parametrize("answer", [NAMED_IN_CODE, NAMED_PLAIN], ids=["names-in-code", "names-plain"])
def test_a_right_answer_that_names_the_pods_passes(answer):
    assert 600 < _shown(answer) < 800, _shown(answer)
    ok, reason = _passes(answer)
    assert ok, reason


def test_an_answer_long_only_by_length_passes_up_to_the_ceiling():
    assert 760 <= _shown(NEAR_CEILING) <= 800, _shown(NEAR_CEILING)
    ok, reason = _passes(NEAR_CEILING)
    assert ok, reason


def test_an_answer_over_the_ceiling_fails():
    assert _shown(OVER_CEILING) > 800, _shown(OVER_CEILING)
    ok, reason = _passes(OVER_CEILING)
    assert not ok
    assert "over 800" in reason


def test_a_five_sentence_report_fails_under_the_ceiling():
    answer = (
        "**No node is under memory pressure and nothing outside kube-system is failing.** I listed the pods "
        "outside kube-system. Three finished Jobs are Succeeded. The rest are Running. Every node reports "
        "MemoryPressure=False."
    )
    assert _shown(answer) < 800
    ok, reason = _passes(answer)
    assert not ok
    assert "sentences, over 4" in reason


def test_a_report_with_headings_fails_under_the_ceiling():
    answer = (
        "**No node is under memory pressure and nothing outside kube-system is failing.**\n\n"
        "## Pod Status\nThree finished Jobs are Succeeded.\n\n## Node Memory\nEvery node reports enough memory."
    )
    assert _shown(answer) < 800
    ok, reason = _passes(answer)
    assert not ok
    assert "heading" in reason


def test_an_answer_that_restates_its_verdict_fails_under_the_ceiling():
    answer = (
        "**No node is under memory pressure and nothing outside kube-system is failing.** Three finished Jobs "
        "are Succeeded. The cluster is healthy across the requested checks."
    )
    assert _shown(answer) < 800
    ok, reason = _passes(answer)
    assert not ok
    assert "restates its verdict" in reason
