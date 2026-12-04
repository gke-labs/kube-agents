"""The "answered without filing work" objectives, on both front doors (gke-labs/kube-agents#8138).

The platform front door files work as a Kanban card (``kanban_create``); the
session front door files it as a gateway child task and never files a card.
A "no card" objective alone therefore passes on the session door whatever the
turn did. Each of these cases now asks that the turn filed neither: no
``kanban_create`` and no child task (``delegated_to`` ``max_children: 0``, read
from the inject read route's ``childCount``). These tests run each case's own
entry, loaded from its task.yaml, through the verifier on the shapes each door
leaves.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from devops_bench.verification.runner import VerifierAgent
from devops_bench.verification.spec import VerificationEntry

from kube_agents_bench import transcript

TASKS = Path(__file__).resolve().parent.parent / "tasks"

CASES = {
    "chat-scope-projects-answered-from-roster": "answered-without-a-card",
    "chat-sample-report-is-not-cluster-state": "no-task-is-filed-for-a-sample-workload",
    "chat-sample-report-is-not-cluster-state-labelled": "no-task-is-filed-for-a-sample-workload",
}

# A turn's trace on the inject door: the activity marker, then its calls.
_MARKER = {
    "name": "a2a.activity",
    "args": {"written": 1, "dropped": 0},
    "status": "completed",
}
_CARD = {
    "name": "kanban_create",
    "args": {"title": "<string, 20 chars>"},
    "status": "completed",
}
_READ = {
    "name": "terminal",
    "args": {"command": "<string, 30 chars>"},
    "status": "completed",
}


@pytest.fixture(autouse=True)
def _clean_transcript() -> Iterator[None]:
    transcript.clear()
    yield
    transcript.clear()


def _entry(case: str, name: str) -> VerificationEntry:
    doc = yaml.safe_load((TASKS / case / "task.yaml").read_text(encoding="utf-8"))
    (raw,) = [e for e in doc["verification_spec"] if e.get("name") == name]
    return VerificationEntry.model_validate(raw)


def _run(
    case: str, name: str, trajectory: list[dict[str, Any]], children: int | None
) -> Any:
    addressees = None if children is None else (["platform"] if children else [])
    transcript.set("ok", trajectory, child_addressees=addressees, child_count=children)
    return VerifierAgent().run_entry(_entry(case, name), timeout_sec=5.0)


@pytest.mark.parametrize(("case", "name"), sorted(CASES.items()))
def test_a_turn_that_filed_nothing_passes_on_either_door(case: str, name: str) -> None:
    """Platform door: no card, and its chain has no child tasks. Session door:
    no card (it never files one) and no child task. Both pass."""
    res = _run(case, name, [_MARKER, _READ], children=0)
    assert res.status == "pass", res.reason


@pytest.mark.parametrize(("case", "name"), sorted(CASES.items()))
def test_a_platform_turn_that_filed_a_card_fails(case: str, name: str) -> None:
    res = _run(case, name, [_MARKER, _CARD], children=0)
    assert res.status == "fail", res.reason


@pytest.mark.parametrize(("case", "name"), sorted(CASES.items()))
def test_a_session_turn_that_delegated_fails(case: str, name: str) -> None:
    """The session door filed the work as a child task and no card: "no card"
    alone would pass this, which is the gap #8138 closes."""
    res = _run(case, name, [_MARKER, _READ], children=1)
    assert res.status == "fail", res.reason


@pytest.mark.parametrize(("case", "name"), sorted(CASES.items()))
def test_a_door_that_cannot_count_children_is_not_a_pass(case: str, name: str) -> None:
    """A door older than ``childCount`` can't say whether the turn delegated:
    the objective is not a pass there, whatever the card half says."""
    res = _run(case, name, [_MARKER, _READ], children=None)
    assert res.status != "pass", res.reason


ROSTERS = [
    Path(__file__).resolve().parents[2] / "hack" / "eval" / f"{tier}-cases.txt"
    for tier in ("presubmit", "nightly")
]
# Verifiers that grade the cards themselves: the platform front door's alone.
_CARD_VERIFIERS = {"bootstrap_fanout", "bootstrap_handoff", "replay_card"}


def _rostered() -> list[str]:
    ids = []
    for roster in ROSTERS:
        for line in roster.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("./tasks/") and line.endswith("/task.yaml"):
                ids.append(line.removeprefix("./tasks/").removesuffix("/task.yaml"))
    return sorted(set(ids))


def _grades_card_filing(node: Any, negated: bool = False) -> bool:
    """Whether a check subtree requires a card to be filed: a positive
    router-scope ``kanban_create`` (one not under ``none``), or a verifier
    that reads the cards."""
    if isinstance(node, list):
        return any(_grades_card_filing(n, negated) for n in node)
    if not isinstance(node, dict):
        return False
    kind = node.get("type")
    if kind in _CARD_VERIFIERS:
        return True
    if (
        kind == "tool_called"
        and not negated
        and "kanban_create" in (node.get("tool_names") or [])
        and node.get("scope", "router") == "router"
    ):
        return True
    inner = negated or kind == "none"
    return any(_grades_card_filing(node.get(key), inner) for key in ("checks", "check"))


def test_every_rostered_case_that_grades_filing_a_card_is_platform_only() -> None:
    """A case whose objective needs a Kanban card can't pass on the session
    front door, which files none, so it declares ``requires_route: platform``
    until its session-door twin lands (#8138). A new case of that shape must
    declare it too, or the front-door A/B reads it as a regression."""
    missing = []
    for case in _rostered():
        doc = yaml.safe_load((TASKS / case / "task.yaml").read_text(encoding="utf-8"))
        objectives = [
            e.get("check")
            for e in doc.get("verification_spec") or []
            if e.get("role") == "objective"
        ]
        if _grades_card_filing(objectives) and doc.get("requires_route") != "platform":
            missing.append(case)
    assert not missing, (
        f"cases that grade filing a card but don't declare requires_route: platform: {missing}"
    )
