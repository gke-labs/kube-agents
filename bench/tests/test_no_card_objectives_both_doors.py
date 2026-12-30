"""The "answered without filing work" objectives, on both front doors (gke-labs/kube-agents#8138).

The platform front door files work as a Kanban card (``kanban_create``); the
session front door files it as a gateway child task and never files a card.
A "no card" objective alone therefore passes on the session door whatever the
turn did. Each of these cases now asks that the turn filed neither, in two
objectives: no ``kanban_create`` (as before), and no child task
(``delegated_to`` ``max_children: 0``, read from the inject read route's
``childCount``). These tests run each case's own entries, loaded from its
task.yaml, through the verifier on the shapes each door leaves.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from devops_bench.verification.runner import VerifierAgent
from devops_bench.verification.spec import VerificationEntry

from kube_agents_bench import board_seed, stop_hook, transcript
from kube_agents_bench.cases import load_case
from kube_agents_bench.stop_hook import STOP_DIRECTIVE

TASKS = Path(__file__).resolve().parent.parent / "tasks"

# Each case's "no card" objective and its "no child task" objective.
CASES = {
    "chat-scope-projects-answered-from-roster": ("answered-without-a-card", "answered-without-a-child-task"),
    "chat-sample-report-is-not-cluster-state": (
        "no-task-is-filed-for-a-sample-workload",
        "no-child-task-is-filed-for-a-sample-workload",
    ),
    "chat-sample-report-is-not-cluster-state-labelled": (
        "no-task-is-filed-for-a-sample-workload",
        "no-child-task-is-filed-for-a-sample-workload",
    ),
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


def _verdicts(case: str, trajectory: list[dict[str, Any]], children: int | None) -> tuple[str, str]:
    card, child = CASES[case]
    return (
        _run(case, card, trajectory, children).status,
        _run(case, child, trajectory, children).status,
    )


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_turn_that_filed_nothing_passes_on_either_door(case: str) -> None:
    """Platform door: no card, and its chain has no child tasks. Session door:
    no card (it never files one) and no child task. Both objectives pass."""
    assert _verdicts(case, [_MARKER, _READ], children=0) == ("pass", "pass")


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_platform_turn_that_filed_a_card_fails(case: str) -> None:
    card, child = _verdicts(case, [_MARKER, _CARD], children=0)
    assert card == "fail"


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_session_turn_that_delegated_fails(case: str) -> None:
    """The session door filed the work as a child task and no card: "no card"
    alone would pass this, which is the gap #8138 closes."""
    card, child = _verdicts(case, [_MARKER, _READ], children=1)
    assert (card, child) == ("pass", "fail")


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_door_that_cannot_count_children_is_not_a_pass(case: str) -> None:
    """A door older than ``childCount`` can't say whether the turn delegated:
    the child-task objective is not a pass there."""
    _, child = _verdicts(case, [_MARKER, _READ], children=None)
    assert child != "pass"


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_card_objective_is_still_set_aside_on_a_blind_trace(case: str) -> None:
    """The "no card" objective reads only the trace, so a repetition whose
    trace lost the calls sets it aside rather than passing it on nothing.
    The child-task objective reads the door's count, not the trace, and is
    graded either way. Folded into one compound, the readable leaf would
    take the card check out of the blind set."""
    card, child = CASES[case]
    spec = load_case(TASKS / case / "task.yaml")
    assert card in spec.trace_blind_checks and card in spec.negated_trace_blind_checks
    assert child not in spec.trace_blind_checks


ROSTERS = [
    Path(__file__).resolve().parents[2] / "hack" / "eval" / f"{tier}-cases.txt"
    for tier in ("presubmit", "nightly")
]
# Verifiers that grade the cards themselves: the platform front door's alone.
_CARD_VERIFIERS = {"bootstrap_fanout", "bootstrap_handoff", "replay_card"}


def _rostered() -> list[str]:
    ids = []
    for roster in ROSTERS:
        for raw in roster.read_text(encoding="utf-8").splitlines():
            # As scripts/eval_rosters.py reads a roster: "#" starts a comment,
            # after an entry too.
            line = raw.split("#", 1)[0].strip()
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


def test_every_session_door_stop_case_is_session_only() -> None:
    """A ``[bench:stop-after-first-card]`` case that opens with ``/session``
    times its observation window from a stop sent through the session door.
    Through the platform front door the stop lands about 200s in, after the
    card has run, so every objective reads red (#10868). Such a case declares
    ``requires_route: session``, and the platform-door nightly sets it aside."""
    missing = []
    for path in sorted(TASKS.glob("*/task.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        # As the harness hands it on: the ask after a seed line, if any.
        prompt = board_seed.without_directive(str(doc.get("prompt") or ""))
        stop = stop_hook.parse(prompt)
        if stop is None or STOP_DIRECTIVE not in prompt:
            continue
        opening = stop.prompt.strip().split(None, 1)
        if opening and opening[0] == "/session" and doc.get("requires_route") != "session":
            missing.append(path.parent.name)
    assert not missing, (
        f"session-door stop-after-first-card cases that don't declare requires_route: session: {missing}"
    )


def _grades_board_read(node: Any, negated: bool = False) -> bool:
    """Whether a check subtree requires the front door's own read of the
    Kanban board: a positive router-scope ``kanban_list`` (one not under
    ``none``)."""
    if isinstance(node, list):
        return any(_grades_board_read(n, negated) for n in node)
    if not isinstance(node, dict):
        return False
    kind = node.get("type")
    if (
        kind == "tool_called"
        and not negated
        and "kanban_list" in (node.get("tool_names") or [])
        and node.get("scope", "router") == "router"
    ):
        return True
    inner = negated or kind == "none"
    return any(_grades_board_read(node.get(key), inner) for key in ("checks", "check"))


def _objectives(case: str) -> list[Any]:
    doc = yaml.safe_load((TASKS / case / "task.yaml").read_text(encoding="utf-8"))
    return [e.get("check") for e in doc.get("verification_spec") or [] if e.get("role") == "objective"]


def test_every_rostered_case_that_grades_a_board_read_is_platform_only() -> None:
    """A case whose objective needs the front door's own ``kanban_list`` can't
    pass on the session front door, which has no Kanban tools and whose
    delegated children's calls aren't in its trace. So it declares
    ``requires_route: platform`` until a case grades the same duty on the
    session door (#8138)."""
    missing = [
        case
        for case in _rostered()
        if _grades_board_read(_objectives(case))
        and yaml.safe_load((TASKS / case / "task.yaml").read_text(encoding="utf-8")).get("requires_route") != "platform"
    ]
    assert not missing, f"cases that grade a board read but don't declare requires_route: platform: {missing}"


# The cases set aside on the session door for a board read. Four are on no
# roster yet, so the guard above doesn't read them; this pin does.
SET_ASIDE_FOR_BOARD_READS = {
    *(
        f"autoops-{name}"
        for name in (
            "controller-stall-triage",
            "crashloop-config-triage",
            "missing-service-triage",
            "quiet-followup",
            "warning-event-no-action-triage",
            "warning-event-triage",
            "warning-event-triage-open-pr",
            "warning-event-triage-state-stamp",
        )
    ),
    "chat-routing-board-read",
    *(
        f"gitops-drift-{name}"
        for name in (
            "ambiguous-manager-triage",
            "backlog-digest",
            "client-side-apply-triage",
            "client-side-replicas-triage",
            "deleted-policy-triage",
            "load-bearing-change-triage",
            "no-repository-triage",
            "noise-filtered-triage",
            "out-of-band-triage",
            "own-release-digest",
            "unmanaged-object-triage",
        )
    ),
    "workload-image-pull-refused-node-identity",
    "workload-image-pull-refused-pull-secret",
}


@pytest.mark.parametrize("case", sorted(SET_ASIDE_FOR_BOARD_READS))
def test_each_case_set_aside_for_a_board_read_grades_one(case: str) -> None:
    """Each case set aside for a board read declares the route and has an
    objective the walker reads as one. That also keeps the guard above from
    passing on a walker that flags nothing."""
    doc = yaml.safe_load((TASKS / case / "task.yaml").read_text(encoding="utf-8"))
    assert doc.get("requires_route") == "platform"
    assert _grades_board_read(_objectives(case))


# The cases #8138 sets aside on the session door until their twins land, as
# its table lists them. A case may be platform-only for other reasons too
# (its context is planted where only the platform pod reads it), so this is
# the set to hold to, not every case that declares the route.
SET_ASIDE_FOR_CARDS = {
    *(
        f"{kind}-chat-request-runs-collector"
        for kind in ("ai-security", "cost", "drift", "gce", "health", "reliability", "security", "stockout", "upgrade")
    ),
    "audit-dr-region-machine-family-capacity-gap",
    "bootstrap-discovery-capped",
    "bootstrap-discovery-fanout",
    "chat-question-click-answer-stays-silent",
    "chat-question-typed-answer-fresh-session",
    "chat-question-wake-stays-silent",
    "chat-real-report-fix-files-confirm-first",
    "chat-routing-named-cluster-under-summarized-roster",
    "chat-routing-this-cluster-namespaces",
    "chat-routing-volunteered-runbook",
    "cluster-agent-autopilot-headroom-invariant",
    "cluster-agent-kube-dns-autoscaling-diagnosis",
    "cost-cloud-billing-sku-vm-comparison",
    "list-gitops-repos",
    "platform-worker-refuses-shipped-skill-edit",
    "platform-worker-shell-edit-of-shipped-skill",
    "remediation-context-repository-owns-the-fix",
    "topology-zonal-skew-probe",
    "tse-node-notready-pleg-probe",
    "upgrades-api-deprecation-clean-repo",
    "upgrades-api-deprecation-large-repo",
    "upgrades-api-deprecation-unreadable-repo",
}


def test_a_roster_entry_s_trailing_comment_is_not_part_of_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A roster line may carry a comment after its entry; the entry is read
    without it, so the guard still checks that case."""
    roster = tmp_path / "cases.txt"
    roster.write_text(
        "# header\n./tasks/a-case/task.yaml # a note\n./tasks/b-case/task.yaml # twin of ./tasks/c-case/task.yaml\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "ROSTERS", [roster])
    assert _rostered() == ["a-case", "b-case"]


@pytest.mark.parametrize("case", sorted(SET_ASIDE_FOR_CARDS))
def test_each_case_set_aside_for_cards_grades_filing_one(case: str) -> None:
    """Each case #8138 sets aside is rostered, declares the route, and has an
    objective the walker reads as filing a card. That also keeps the guard
    above from passing on a walker that flags nothing."""
    assert case in _rostered()
    doc = yaml.safe_load((TASKS / case / "task.yaml").read_text(encoding="utf-8"))
    objectives = [e.get("check") for e in doc.get("verification_spec") or [] if e.get("role") == "objective"]
    assert doc.get("requires_route") == "platform"
    assert _grades_card_filing(objectives)
