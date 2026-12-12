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
decision-memory skill's script (``decision_memory.py [flags] <subcommand>``,
flags such as ``--repo <clone>`` first, as every documented invocation writes
it), which reads and writes the install's Hindsight store, is recorded as the
tool ``decision_memory <subcommand>``. The call is read as shell words, so
quoted values and a ``bash -c`` string are read as the shell would.

The record says whether the worker capture was whole. A capture that could
not be read, was withheld, or stopped at its call cap leaves a
``worker_trajectory.GAP_ENTRY`` on the trajectory; the record then carries
``complete: false`` and those gaps, so an empty list is read as "none seen
in a partial capture" rather than "none made".
"""

from __future__ import annotations

import json
import os
import re
import shlex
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
#: The decision-memory skill's script's subcommands
#: (agents/platform/skills/decision-memory/scripts/decision_memory.py, ``main``).
DECISION_MEMORY_SUBCOMMANDS = ("validate", "index", "recall", "check", "why", "runbook", "from-outcome", "dream", "bootstrap")
#: The script's file name, as a shell word's basename.
DECISION_MEMORY_SCRIPT = "decision_memory.py"
#: The script's top-level flags that take a value, and the one that takes none
#: (``main``'s parser, before its subcommands).
DECISION_MEMORY_VALUE_FLAGS = ("--repo", "--hindsight-url", "--bank", "--repo-id", "--llm-url", "--llm-model")
DECISION_MEMORY_SWITCHES = ("--no-llm",)
#: What runs a script: a Python interpreter by its basename.
_PYTHON_RE = re.compile(r"python[0-9.]*\Z")
#: Shell words that end one command and start the next.
_SHELL_OPERATOR_RE = re.compile(r"[;&|()]+\Z")
#: How deep a quoted command string (``bash -c "..."``) is read for the script.
_NESTED_DEPTH = 2
#: The tool a decision-memory call is recorded as: this prefix and its subcommand.
DECISION_MEMORY_TOOL = "decision_memory"
#: What a gap entry with no list of gaps is recorded as.
UNNAMED_GAP = "unnamed gap"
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


def _argvs(text: str) -> list[list[str]]:
    """The commands of a shell line as argvs, split at shell operators. A line
    the shell reader can't take (an unclosed quote) is split on whitespace."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        words = text.split()
    argvs: list[list[str]] = [[]]
    for word in words:
        if _SHELL_OPERATOR_RE.match(word):
            argvs.append([])
        else:
            argvs[-1].append(word)
    return [argv for argv in argvs if argv]


def _subcommand_after(argv: list[str], at: int) -> str | None:
    """The subcommand the script at ``argv[at]`` runs, past its top-level flags.

    None when a usage flag is among its words anywhere, before the subcommand or
    after it: argparse prints the help and runs nothing, as ``verifiers`` reads
    any run (``_USAGE_FLAGS``).
    """
    from kube_agents_bench.verifiers import _USAGE_FLAGS  # lazy: verifiers is heavy

    if any(word in _USAGE_FLAGS for word in argv[at + 1 :]):
        return None
    i = at + 1
    while i < len(argv):
        word = argv[i]
        if word == "--":
            i += 1
            break
        if word in DECISION_MEMORY_VALUE_FLAGS:
            i += 2
        elif word.startswith("-"):
            i += 1  # a switch, a flag=value, or a flag the parser would refuse
        else:
            break
    if i < len(argv) and argv[i] in DECISION_MEMORY_SUBCOMMANDS:
        return argv[i]
    return None


def _decision_memory_calls(text: str, depth: int = _NESTED_DEPTH) -> list[str]:
    """The subcommands of each run of the script in a shell line: as the
    command word, or after a Python interpreter, not as any word (``grep ...
    decision_memory.py``). A word that holds a command line of its own
    (``bash -c "..."``) is read too."""
    found: list[str] = []
    for argv in _argvs(text):
        for at, word in enumerate(argv):
            if os.path.basename(word) == DECISION_MEMORY_SCRIPT and (at == 0 or _PYTHON_RE.match(os.path.basename(argv[at - 1]))):
                sub = _subcommand_after(argv, at)
                if sub:
                    found.append(sub)
            elif depth > 1 and DECISION_MEMORY_SCRIPT in word and any(c.isspace() for c in word):
                found.extend(_decision_memory_calls(word, depth - 1))
    return found


def _tools(entry: dict[str, Any], code_text: str | None) -> list[str]:
    """The memory tools an entry called: its own name, a ``tool_call``
    wrapper's wrapped names, or the decision-memory script in a shell call."""
    name = entry.get("name")
    if name in MEMORY_TOOLS:
        return [str(name)]
    wrapped = sorted(worker_trajectory.wrapped_tool_names(entry) & MEMORY_TOOLS)
    if wrapped:
        return wrapped
    if code_text and DECISION_MEMORY_SCRIPT in code_text:
        return [f"{DECISION_MEMORY_TOOL} {sub}" for sub in dict.fromkeys(_decision_memory_calls(code_text))]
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
                gaps.append(UNNAMED_GAP)
    return gaps


def record(trajectory: list[Any] | None) -> dict[str, Any]:
    """The sidecar's payload: ``{"v": 1, "complete": ..., "gaps": [...], "calls": [...]}``.

    ``complete`` is False when the worker capture had a gap, which ``gaps``
    names; ``calls`` is then what the partial capture held. An empty ``calls``
    with ``complete`` True means no worker made such a call.
    """
    gaps = capture_gaps(trajectory)
    return {"v": VERSION, "complete": not gaps, "gaps": gaps, "calls": calls(trajectory)}
