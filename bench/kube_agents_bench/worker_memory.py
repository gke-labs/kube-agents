"""The calls a run's kanban workers made to session search and memory (#1730).

Repeated benchmark runs through one install are not independent. A worker's
``session_search`` reads the profile's earlier sessions, earlier runs' among
them, and its memory tools read and write what earlier runs left. This module
records each such call a worker made, with the worker, its card, the call's
arguments, and how much it returned. The harness writes the record as a
sidecar beside ``results.json`` (``KUBE_AGENTS_WORKER_MEMORY_FILE``).

Recorded, never scored. A call is not proof that the run saw an earlier run's
work: a worker can write memory, or search and find nothing. Whether the
record should set a repetition aside as not independent is for a later change,
once nightlies show how often it fires and what the calls return.

Only the workers' calls are recorded: trajectory entries carrying an ``agent``
tag (``worker_trajectory``). The front door's own memory reads are its
sanctioned capability (``harness._FRONT_DOOR_NON_ACTION_TOOLS``) and are not
part of the question. Besides the tools, a worker's shell call of the
decision-memory skill's script (``decision_memory.py <subcommand>``), which
reads and writes the install's Hindsight store, is recorded as the tool
``decision_memory <subcommand>``.

The record says whether the worker capture was whole. A capture that could
not be read, was withheld, or stopped at its call cap leaves a
``worker_trajectory.GAP_ENTRY`` on the trajectory; the record then carries
``complete: false`` and those gaps, so an empty list is read as "none seen
in a partial capture" rather than "none made".
"""

from __future__ import annotations

import json
import re
from typing import Any

from kube_agents_bench import worker_trajectory

#: The tools that read or write what outlives a session: Hermes' session
#: search over the profile's past sessions, its memory tool, and the
#: multi-user and Hindsight memory backends.
MEMORY_TOOLS = frozenset(
    {
        "session_search",
        "memory",
        "multiuser_memory",
        "memory_recall",
        "memory_reflect",
        "memory_retain",
    }
)
#: The decision-memory skill's script run from a worker's shell, and its subcommand.
_DECISION_MEMORY_RE = re.compile(r"decision_memory\.py\s+([a-z][a-z-]*)")
#: How much of a call's arguments the record keeps.
ARGS_CHARS = 300
#: The record's version.
VERSION = 1


def _args_text(entry: dict[str, Any]) -> str:
    args = entry.get("args")
    if isinstance(args, dict) and set(args) == {"raw"} and isinstance(args["raw"], str):
        text = args["raw"]
    elif args is None:
        text = ""
    else:
        try:
            text = json.dumps(args, sort_keys=True, default=str)
        except (TypeError, ValueError):
            text = str(args)
    return text[:ARGS_CHARS]


def _tools(entry: dict[str, Any], code_text: str | None) -> list[str]:
    """The memory tools an entry called: its own name, a ``tool_call``
    wrapper's wrapped names, or the decision-memory script in a shell call."""
    name = entry.get("name")
    if name in MEMORY_TOOLS:
        return [str(name)]
    wrapped = sorted(worker_trajectory.wrapped_tool_names(entry) & MEMORY_TOOLS)
    if wrapped:
        return wrapped
    if code_text:
        return [f"decision_memory {sub}" for sub in dict.fromkeys(_DECISION_MEMORY_RE.findall(code_text))]
    return []


def calls(trajectory: list[Any] | None) -> list[dict[str, Any]]:
    """Each memory or session-search call a worker made, in trajectory order.

    One row per tool per entry: ``agent`` and ``task`` (the worker's profile
    and card), ``tool``, ``status`` (``completed``, ``error``, or ``called``
    with no result captured), ``args`` (clipped to :data:`ARGS_CHARS`), and
    ``result_chars``, the length of the captured result, or ``None`` with no
    result. Captured results are clipped in the pod, so a long one reads as
    its clipped length. A ``tool_call`` wrapper's arguments and result are its
    whole batch's, so its rows carry ``wrapped: true`` and no ``args`` or
    ``result_chars``.
    """
    from kube_agents_bench.verifiers import _CODE_TOOLS, _code_call_text  # lazy: verifiers is heavy

    found: list[dict[str, Any]] = []
    for entry in trajectory or []:
        if not isinstance(entry, dict) or not entry.get("agent"):
            continue
        code_text = _code_call_text(entry) if entry.get("name") in _CODE_TOOLS else None
        wrapper = entry.get("name") == worker_trajectory.TOOL_CALL_WRAPPER
        for tool in _tools(entry, code_text):
            result = entry.get("result")
            row: dict[str, Any] = {
                "agent": entry.get("agent"),
                "task": entry.get("task"),
                "tool": tool,
                "status": entry.get("status"),
                "args": None if wrapper else (code_text[:ARGS_CHARS] if code_text else _args_text(entry)),
                "result_chars": None if wrapper or not isinstance(result, str) else len(result),
            }
            if wrapper:
                row["wrapped"] = True
            found.append(row)
    return found


def capture_gaps(trajectory: list[Any] | None) -> list[str]:
    """The worker capture's gaps, as its ``GAP_ENTRY`` entries name them."""
    gaps: list[str] = []
    for entry in trajectory or []:
        if isinstance(entry, dict) and entry.get("name") == worker_trajectory.GAP_ENTRY:
            args = entry.get("args")
            listed = args.get("gaps") if isinstance(args, dict) else None
            if isinstance(listed, list):
                gaps.extend(str(g) for g in listed)
            else:
                gaps.append("unnamed gap")
    return gaps


def record(trajectory: list[Any] | None) -> dict[str, Any]:
    """The sidecar's payload: ``{"v": 1, "complete": ..., "gaps": [...], "calls": [...]}``.

    ``complete`` is False when the worker capture had a gap, which ``gaps``
    names; ``calls`` is then what the partial capture held. An empty ``calls``
    with ``complete`` True means no worker made such a call.
    """
    gaps = capture_gaps(trajectory)
    return {"v": VERSION, "complete": not gaps, "gaps": gaps, "calls": calls(trajectory)}
