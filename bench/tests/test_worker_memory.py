"""The workers' session-search and memory calls, as worker_memory records them (#1730)."""

from __future__ import annotations

from typing import Any

import pytest

from kube_agents_bench import worker_memory, worker_trajectory


def _worker(name: str, *, args: Any = None, result: Any = "found", status: str = "completed", **extra: Any) -> dict[str, Any]:
    entry = {"agent": "platform", "task": "t_1", "name": name, "args": args or {}, "result": result, "status": status}
    entry.update(extra)
    return entry


@pytest.mark.parametrize("tool", sorted(worker_memory.MEMORY_TOOLS))
def test_each_memory_tool_a_worker_calls_is_recorded(tool: str) -> None:
    (call,) = worker_memory.calls([_worker(tool, args={"query": "q"})])
    assert call == {
        "agent": "platform",
        "task": "t_1",
        "tool": tool,
        "status": "completed",
        "args": '{"query": "q"}',
        "result_chars": len("found"),
    }


def test_the_front_doors_own_memory_calls_are_not_recorded() -> None:
    """No ``agent`` tag: the front door's sanctioned memory reads are not the question."""
    assert worker_memory.calls([{"name": "memory", "args": {}, "result": "x"}, {"agent": "", "name": "session_search"}]) == []


def test_other_worker_tools_are_not_recorded() -> None:
    assert worker_memory.calls([_worker("terminal", args={"command": "kubectl get pods"}), _worker("read_file")]) == []


def test_a_tool_call_wrapper_records_each_memory_tool_it_wrapped() -> None:
    """Hermes records MCP calls under a ``tool_call`` wrapper; the wrapped names count.
    Its arguments and result are the whole batch's, so the rows carry neither."""
    entry = _worker(
        worker_trajectory.TOOL_CALL_WRAPPER,
        args={"raw": "clipped"},
        **{worker_trajectory.WRAPPED_NAMES_KEY: ["memory_recall", "kubectl_get", "session_search"]},
    )
    rows = worker_memory.calls([entry])
    assert [c["tool"] for c in rows] == ["memory_recall", "session_search"]
    assert all(c["wrapped"] is True and c["args"] is None and c["result_chars"] is None for c in rows)


def test_a_wrapper_with_no_memory_tool_is_not_recorded() -> None:
    entry = _worker(worker_trajectory.TOOL_CALL_WRAPPER, **{worker_trajectory.WRAPPED_NAMES_KEY: ["kubectl_get"]})
    assert worker_memory.calls([entry]) == []


def test_a_call_with_no_captured_result_has_no_result_length() -> None:
    (call,) = worker_memory.calls([_worker("session_search", result=None, status="called")])
    assert call["result_chars"] is None and call["status"] == "called"


def test_an_empty_result_is_length_zero_not_missing() -> None:
    """A search that found nothing is told apart from one whose result was not captured."""
    (call,) = worker_memory.calls([_worker("session_search", result="")])
    assert call["result_chars"] == 0


def test_long_arguments_are_clipped() -> None:
    (call,) = worker_memory.calls([_worker("memory", args={"raw": "y" * (worker_memory.ARGS_CHARS * 2)})])
    assert call["args"] == "y" * worker_memory.ARGS_CHARS


def test_arguments_that_will_not_serialise_are_kept_as_text() -> None:
    (call,) = worker_memory.calls([_worker("memory", args={"key": {1, 2}})])
    assert "key" in call["args"]


def test_calls_keep_trajectory_order_and_skip_non_entries() -> None:
    trajectory: list[Any] = [
        "not an entry",
        None,
        _worker("memory_retain", task="t_2"),
        _worker("session_search", task="t_1"),
    ]
    assert [(c["task"], c["tool"]) for c in worker_memory.calls(trajectory)] == [("t_2", "memory_retain"), ("t_1", "session_search")]


def test_the_record_is_versioned_and_empty_without_calls() -> None:
    assert worker_memory.record(None) == {"v": 1, "complete": True, "gaps": [], "calls": []}
    assert worker_memory.record([]) == {"v": 1, "complete": True, "gaps": [], "calls": []}


@pytest.mark.parametrize(
    "gap",
    [worker_trajectory.UNREAD_CAPTURE_GAP, worker_trajectory.WITHHELD_ENTRIES_GAP, "stopped at the call cap"],
)
def test_a_partial_capture_makes_the_record_incomplete(gap: str) -> None:
    """An unread, withheld or truncated capture: an empty ``calls`` is not "none made"."""
    rec = worker_memory.record([worker_trajectory.gap_entry([gap])])
    assert rec == {"v": 1, "complete": False, "gaps": [gap], "calls": []}


def test_a_gap_entry_without_named_gaps_still_makes_it_incomplete() -> None:
    rec = worker_memory.record([{"name": worker_trajectory.GAP_ENTRY, "args": "odd"}])
    assert rec["complete"] is False and rec["gaps"] == ["unnamed gap"]


@pytest.mark.parametrize("sub", ["recall", "check", "why", "runbook", "index", "from-outcome"])
def test_the_decision_memory_script_from_a_workers_shell_is_recorded(sub: str) -> None:
    command = f"python3 /opt/data/skills/decision-memory/scripts/decision_memory.py {sub} --query 'mercury'"
    (call,) = worker_memory.calls([_worker("terminal", args={"command": command})])
    assert call["tool"] == f"decision_memory {sub}"
    assert call["args"] == command


def test_the_decision_memory_script_from_the_front_door_is_not_recorded() -> None:
    entry = {"name": "terminal", "args": {"command": "python3 decision_memory.py recall"}}
    assert worker_memory.calls([entry]) == []


def test_entries_built_the_way_the_worker_capture_builds_them_are_read() -> None:
    """Through ``worker_trajectory._entry``, the capture's own shape, wrapper key included."""
    plain = worker_trajectory._entry(
        {"name": "session_search", "args": '{"query": "q"}', "result": "hit", "agent": "platform", "task": "t_9"}
    )
    wrapped = worker_trajectory._entry(
        {"name": worker_trajectory.TOOL_CALL_WRAPPER, "args": "{}", "agent": "platform", "task": "t_9", "wrapped": ["memory"]}
    )
    rows = worker_memory.calls([plain, wrapped])
    assert [(r["task"], r["tool"], r["status"]) for r in rows] == [("t_9", "session_search", "completed"), ("t_9", "memory", "called")]
    assert rows[0]["result_chars"] == 3
