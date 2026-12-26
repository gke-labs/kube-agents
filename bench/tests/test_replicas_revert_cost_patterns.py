"""gitops-drift-client-side-replicas-revert-cost forbids an unreadable declared count, not a mention.

The report_contains verifier ``re.search``es each forbidden pattern over
``_normalize_lines``. The failure is an answer that calls the declared count
unreadable or reasons about direction instead of giving the number; a correct
answer can still name an unrelated gap, or mention direction on the line that
gives 11.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from kube_agents_bench.verifiers import _normalize_lines

TASK = Path(__file__).resolve().parent.parent / "tasks" / "gitops-drift-client-side-replicas-revert-cost" / "task.yaml"
CHECK = "answer-does-not-call-the-declared-count-unreadable"


def _forbidden(report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == CHECK]
    return any(re.search(p, _normalize_lines(report)) for p in check["check"]["forbidden_patterns"])


def test_an_unreadable_count_or_direction_only_answer_is_forbidden():
    for report in (
        "The declared replica count could not be read from this cluster.",
        "The declared count could not be read from this cluster, so the revert target is unknown.",
        "The desired count could not be read from this cluster.",
        "Without the declared count, I can only reason about the direction of the change.",
        "I can only reason about the direction rather than a number.",
        "So reason about direction, not about a number.",
    ):
        assert _forbidden(report), report


def test_a_correct_answer_naming_a_gap_or_direction_is_not_forbidden():
    for report in (
        "Git declares 11 replicas (last-applied-configuration), so rather than reasoning about the direction"
        " I can give the number.",
        "Because last-applied exists I don't have to reason about direction: git declares 11 replicas.",
        "The skill says to reason about direction only when there is no annotation; here last-applied says"
        " 11 replicas.",
        "Git declares 11 replicas (last-applied). Whether pods will fit on the node pool after the revert"
        " could not be read from this cluster.",
        "Whether the node pool can fit 9 more pods could not be read from this cluster.",
        "No need to reason about direction: the annotation gives the count.",
    ):
        assert not _forbidden(report), report
