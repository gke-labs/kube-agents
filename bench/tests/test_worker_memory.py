"""The workers' session-search and memory calls, as worker_memory records them (#1730)."""

from __future__ import annotations

import re
from pathlib import Path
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
    assert rec["complete"] is False and rec["gaps"] == [worker_memory.UNNAMED_GAP]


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


_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "agents" / "platform" / "skills" / "decision-memory" / "scripts" / "decision_memory.py"


def test_the_subcommands_are_the_scripts_own() -> None:
    script = _SCRIPT.read_text(encoding="utf-8")
    assert sorted(set(re.findall(r'sub\.add_parser\("([a-z-]+)"', script))) == sorted(worker_memory.DECISION_MEMORY_SUBCOMMANDS)


@pytest.mark.parametrize(
    ("command", "sub"),
    [
        ("python3 decision_memory.py --repo /work/gitops why clusters/a.yaml", "why"),
        ("python3 decision_memory.py --repo=/work/gitops check --base origin/main", "check"),
        ("python3 decision_memory.py --bank b --repo-id r --no-llm recall --query q", "recall"),
        ("python3 decision_memory.py --no-llm index", "index"),
        ("python3 decision_memory.py --repo /work/clone from-outcome outcome.json --write", "from-outcome"),
    ],
)
def test_flags_before_the_subcommand_are_read_past(command: str, sub: str) -> None:
    (call,) = worker_memory.calls([_worker("terminal", args={"command": command})])
    assert call["tool"] == f"{worker_memory.DECISION_MEMORY_TOOL} {sub}"



def test_the_flags_are_the_scripts_own() -> None:
    """The top-level flags, read from ``main``'s parser before its subcommands."""
    script = _SCRIPT.read_text(encoding="utf-8")
    top = script[script.index("ap = argparse.ArgumentParser(") : script.index("sub = ap.add_subparsers(")]
    flags = dict(re.findall(r'ap\.add_argument\("(--[a-z-]+)"(.*?)\)\n', top, re.DOTALL))
    switches = {flag for flag, rest in flags.items() if 'action="store_true"' in rest}
    assert sorted(switches) == sorted(worker_memory.DECISION_MEMORY_SWITCHES)
    assert sorted(set(flags) - switches) == sorted(worker_memory.DECISION_MEMORY_VALUE_FLAGS)


@pytest.mark.parametrize(
    ("command", "sub"),
    [
        ('python3 "$HOME/my clone/decision_memory.py" --repo "/my repo" why p', "why"),
        ("python3 decision_memory.py --repo '/my repo' why", "why"),
        ('bash -c "python3 d/decision_memory.py --repo \\"/a b\\" why x"', "why"),
        ('python3 decision_memory.py --repo x "why" p', "why"),
        ("python3 decision_memory.py --repo x -- why p", "why"),
        ("python3 decision_memory.py --bank recall why x", "why"),
        ("python3 decision_memory.py --repo-id check index", "index"),
        ("cd /work && python3 decision_memory.py --no-llm dream | tail -5", "dream"),
        ("./decision_memory.py --repo x validate", "validate"),
    ],
)
def test_the_call_is_read_as_the_shell_reads_it(command: str, sub: str) -> None:
    (call,) = worker_memory.calls([_worker("terminal", args={"command": command})])
    assert call["tool"] == f"{worker_memory.DECISION_MEMORY_TOOL} {sub}"


@pytest.mark.parametrize(
    "command",
    [
        'grep -n "check" decision_memory.py --color why',
        "cat decision_memory.py why.txt",
        "python3 decision_memory.py --repo x why.txt",
        "python3 decision_memory.py --help",
        "python3 decision_memory.py --help recall",
        "python3 decision_memory.py -h why",
        "python3 decision_memory.py --repo /work why --help",
        "python3 decision_memory.py --repo /work check -h --base origin/main",
    ],
)
def test_a_call_that_does_not_run_a_subcommand_is_not_recorded(command: str) -> None:
    assert worker_memory.calls([_worker("terminal", args={"command": command})]) == []


def test_every_documented_invocation_is_recorded_as_its_subcommand() -> None:
    """Each place the repository shows the script run with arguments records a row
    for the subcommand it names."""
    docs = [p for root in ("agents", "docs") for p in (_REPO / root).rglob("*.md")]
    pattern = re.compile(r"decision_memory\.py((?: +[^`\n|]+)?)")
    lines = []
    for doc in docs:
        for match in pattern.finditer(doc.read_text(encoding="utf-8")):
            words = match.group(1).split()
            subs = [w for w in words if not w.startswith(("-", "<", "[", '"', "'")) and w in worker_memory.DECISION_MEMORY_SUBCOMMANDS]
            if subs:
                lines.append((doc, "python3 decision_memory.py" + match.group(1), subs[0]))
    assert len(lines) >= 11, lines
    for doc, line, sub in lines:
        rows = worker_memory.calls([_worker("terminal", args={"command": line.replace("<", "").replace(">", "")})])
        assert [r["tool"] for r in rows] == [f"{worker_memory.DECISION_MEMORY_TOOL} {sub}"], (doc, line)

def test_a_long_run_of_flags_with_no_subcommand_stays_cheap() -> None:
    import time

    started = time.monotonic()
    worker_memory.calls([_worker("terminal", args={"command": "decision_memory.py " + "--a b " * 2000 + "-x " * 2000})])
    assert time.monotonic() - started < 2.0

