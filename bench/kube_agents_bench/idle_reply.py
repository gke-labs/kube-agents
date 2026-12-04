# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""A reply after an idle wait: the opening turn, a wait, then a reply on the same conversation.

A prompt whose first line is :data:`DIRECTIVE` is two turns for the agent, or
more with middle turns (below).
``opening`` goes through the inject door as the first turn. The harness then
waits ``idle_seconds`` with the conversation idle, and sends ``reply`` on the
same conversation; that turn's answer is the run's deliverable.

What it grades is the gateway's session lifecycle across an idle gap. A
single-turn DM's session pod is reaped after the DM idle TTL (5 minutes by
default once #2371's DM TTL ships; 30 minutes, the idle TTL for every
session, before it), and the next message on the conversation spawns a fresh pod
rehydrated from the conversation's history (``a2a/gateway/reap.go``). A case
gives a fact in the opening turn and asks for it in the reply: an agent whose
rehydrated session carries the history answers it, and one that lost it
cannot. A wait past the TTL plus a sweep is what makes the reply land on a
rehydrated pod; a shorter one tests the warm pod instead.

Optional ``middle`` lines put turns between the two: each is one more turn,
after the same wait again, in the order written, so ``n`` middles make
``n + 2`` turns and ``n + 1`` waits, at most :data:`MAX_MIDDLES` of them and
:data:`MAX_TOTAL_IDLE_SECONDS` of waiting in all. Each pod then takes one
human turn, so each stays under the DM idle TTL and is reaped before the next
turn, and the reply's pod starts from a primer holding every earlier turn. A
case uses them to put turns between the fact and the question, for example
enough of them to push the opening out of the primer's size cap, or to grade
that the fact outlives several reaps.

It runs on the inject transport only, which every CI lane uses.

The harness reads the session pod each turn ran on after that turn: the pod
the inject door's read names for the turn's task, or, on a door older than
that field, the pod whose ``session-key`` annotation names the conversation
(#7653; a warm-pool pod carries no such annotation). It records them on
:data:`WAIT_ENTRY`. The entry is ``completed`` only when every turn's pod was
found and each differs from the one before: every wait reaped the pod and the
next turn ran on a fresh one. Otherwise it is ``error`` and says which, so a
case's ``tool_called`` objective with ``require_success`` fails a run whose
reply reached a warm pod, or found no session pod at all, rather than
passing it (``cases.HARNESS_WRITTEN_ENTRIES`` names the entry, so a lossy
door trace does not set that objective aside). With middle turns, each wait
before one also writes :data:`HOP_ENTRY` ahead of that turn's trajectory, as
a record only; :data:`WAIT_ENTRY` alone carries the verdict for every wait.

One exception, so a case can be run on both front doors (#6539): when the
door reports the install's front door is the platform and names no session
pod for any turn, no session pod ran the conversation and there is nothing to
reap. The entry then records ``route: platform`` and is ``completed``. The
case's own objectives then grade whether the platform agent kept the earlier
turn across the same waits. A ``/session`` turn on a platform-default install
still runs on a session pod, and the door names it, so the pod checks apply.

Nothing here imports devops_bench at module scope, as for
:mod:`pushed_report`.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from kube_agents_bench.inject_transport import ROUTE_PLATFORM

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "DIRECTIVE",
    "HOP_ENTRY",
    "MAX_IDLE_SECONDS",
    "MAX_MIDDLES",
    "MAX_TOTAL_IDLE_SECONDS",
    "MIN_IDLE_SECONDS",
    "REPLY_SUFFIX",
    "WAIT_ENTRY",
    "Replay",
    "hop_entry",
    "is_reply_after_idle",
    "merge",
    "merge_turns",
    "middle_suffix",
    "parse",
    "session_pod",
    "wait_entry",
]

# First line of the prompt; the ``key: value`` lines under it are its fields,
# each on one line. Blank lines are skipped, and any other line is an
# authoring error.
DIRECTIVE = "[bench:reply-after-idle]"
_FIELDS = ("opening", "idle_seconds", "middle", "reply")
# The fields every prompt carries; ``middle`` is optional, and the only one
# that may repeat.
_REQUIRED_FIELDS = ("opening", "idle_seconds", "reply")
_REPEATABLE_FIELDS = ("middle",)
# The bounds on the wait: at least a minute, which is the gateway's floor for
# the DM idle TTL, and at most half an hour, the default idle TTL for every
# other session, past which the case would test nothing the default doesn't.
MIN_IDLE_SECONDS = 60
MAX_IDLE_SECONDS = 1800
# The bounds on middle turns: each adds a wait, and every wait runs inside one
# repetition, so a case gets at most four of them and an hour of waiting.
MAX_MIDDLES = 4
MAX_TOTAL_IDLE_SECONDS = 3600
# The trajectory entry the wait writes, and the reply turn's message-id
# suffix: the door dedupes on the id, so the reply can't share the opening's.
WAIT_ENTRY = "harness_idle_wait"
REPLY_SUFFIX = "/after-idle"
# The record each wait before a middle turn writes. That turn's message-id
# suffix is middle_suffix(n). It is always completed and grades nothing, so it
# stays out of scripts/test_integration_contracts.py's registry: a case
# checking it would pass vacuously.
HOP_ENTRY = "harness_idle_hop"
# The result's metadata key for the opening and middle turns' answers and the wait.
METADATA_KEY = "reply_after_idle"
# How the gateway marks a session pod and names its conversation
# (a2a/gateway/spawn.go: labelRole/sessionRole, annoConvo).
SESSION_POD_SELECTOR = "app.kubernetes.io/component=a2a-session"
SESSION_KEY_ANNOTATION = "a2a.kubeagents.dev/session-key"


@dataclass(frozen=True)
class Replay:
    """The fields of the prompt; ``middles`` is empty for a two-turn replay."""

    opening: str
    idle_seconds: int
    reply: str
    middles: tuple[str, ...] = ()


def middle_suffix(n: int) -> str:
    """The message-id suffix of the ``n``th middle turn, from 1: the door
    dedupes on the id, so each turn's must differ."""
    return f"/middle-{n}-after-idle"


def is_reply_after_idle(prompt: str) -> bool:
    """Whether the prompt's first non-blank line opens with the directive. A
    near miss (the fields glued onto the directive's line) counts, so
    :func:`parse` refuses it rather than sending the directive to the agent."""
    return prompt.strip().partition("\n")[0].startswith(DIRECTIVE)


def parse(prompt: str) -> Replay | None:
    """The replay ``prompt`` asks for, or ``None`` when it is an ordinary ask.

    Raises :class:`ValueError` for a prompt missing a field, carrying a line
    that is not one, or a wait that isn't a whole number of seconds within
    the bounds: a case authoring error, not a run.
    """
    if not is_reply_after_idle(prompt):
        return None
    lines = prompt.strip().splitlines()
    if lines[0].strip() != DIRECTIVE:
        raise ValueError(f"{DIRECTIVE} must stand alone on the first line; got {lines[0].strip()!r}")
    fields: dict[str, str] = {}
    middles: list[str] = []
    order: list[str] = []
    for line in lines[1:]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or key not in _FIELDS:
            raise ValueError(f"{DIRECTIVE} prompt line is not a field: {line.strip()!r}")
        order.append(key)
        if key in _REPEATABLE_FIELDS:
            middles.append(value.strip())
            continue
        if key in fields:
            raise ValueError(f"{DIRECTIVE} prompt repeats {key}")
        fields[key] = value.strip()
    missing = [name for name in _REQUIRED_FIELDS if not fields.get(name)]
    if not all(middles):
        missing.append("middle (one is present but empty)")
    if missing:
        raise ValueError(f"{DIRECTIVE} prompt is missing {', '.join(missing)}")
    raw = fields["idle_seconds"]
    if not raw.isdigit() or not MIN_IDLE_SECONDS <= int(raw) <= MAX_IDLE_SECONDS:
        raise ValueError(
            f"{DIRECTIVE} idle_seconds must be a whole number from {MIN_IDLE_SECONDS} to {MAX_IDLE_SECONDS}; got {raw!r}"
        )
    if middles and not (
        "opening" in order
        and "reply" in order
        and order.index("opening") < order.index("middle")
        and len(order) - 1 - order[::-1].index("middle") < order.index("reply")
    ):
        raise ValueError(f"{DIRECTIVE} prompt's middle lines must come after opening and before reply")
    if len(middles) > MAX_MIDDLES:
        raise ValueError(f"{DIRECTIVE} prompt has {len(middles)} middle turns; at most {MAX_MIDDLES}")
    total = int(raw) * (len(middles) + 1)
    if total > MAX_TOTAL_IDLE_SECONDS:
        raise ValueError(
            f"{DIRECTIVE} prompt waits {total}s in all ({len(middles) + 1} waits of {raw}s); "
            f"at most {MAX_TOTAL_IDLE_SECONDS}"
        )
    return Replay(fields["opening"], int(raw), fields["reply"], tuple(middles))


def _turn_names(middles: int) -> list[str]:
    """What the entries call each turn: the opening, ``middle turn 1`` on, the reply."""
    return ["opening", *(f"middle turn {n}" for n in range(1, middles + 1)), "reply"]


def wait_entry(
    conversation: str,
    idle_seconds: int,
    waited_seconds: float,
    opening_pod: str | None,
    reply_pod: str | None,
    *,
    middle_pods: Sequence[str | None] = (),
    route: str = "",
) -> dict:
    """The trajectory entry for the wait or waits: how long, and the session pod each turn ran on.

    ``completed`` only when every turn's pod was found and each differs from
    the one before (every wait reaped the pod, and the next turn was
    rehydrated); ``error`` otherwise, with the first reason. A pod that could
    not be read is ``None``; one the read found no match for is ``""``.
    ``waited_seconds`` is the waits' total. ``middle_pods`` are the middle
    turns' pods in order, empty for a two-turn replay.

    ``route`` is the install's front door as the door reported it. When it
    is the platform and the door named no session pod for any turn, the
    platform agent answered every turn and there was no pod to reap: the
    entry is ``completed`` and says so (``route: platform``), so the case's
    objectives decide the run on that door.
    """
    pods = [opening_pod, *middle_pods, reply_pod]
    turns = list(zip(_turn_names(len(middle_pods)), pods))
    result: dict = {"waited_seconds": round(waited_seconds, 1), "opening_pod": opening_pod}
    if middle_pods:
        result["middle_pods"] = list(middle_pods)
    result["reply_pod"] = reply_pod
    if route == ROUTE_PLATFORM and all(pod == "" for pod in pods):
        result["route"] = ROUTE_PLATFORM
    else:
        missing = next((name for name, pod in turns if not pod), None)
        if missing is not None:
            result["reason"] = f"no session pod found for the conversation after the {missing}"
        else:
            for (before, before_pod), (after, after_pod) in itertools.pairwise(turns):
                if before_pod == after_pod:
                    result["reason"] = f"the {after} ran on the {before}'s pod: it was not reaped during the wait"
                    break
    args: dict = {"conversation": conversation, "idle_seconds": idle_seconds}
    if middle_pods:
        args["waits"] = len(turns) - 1
    return {
        "name": WAIT_ENTRY,
        "args": args,
        "result": result,
        "status": "error" if "reason" in result else "completed",
    }


def hop_entry(
    conversation: str, idle_seconds: int, waited_seconds: float, previous_pod: str | None, *, middle: int
) -> dict:
    """The record of the wait before middle turn ``middle`` (from 1), written before that turn.

    Always ``completed``: it records the wait and the pod of the turn before
    it, and grades nothing. :func:`wait_entry` judges every wait once the
    reply has run, so a ``tool_called`` on :data:`WAIT_ENTRY` can't pass on
    the early waits alone.
    """
    return {
        "name": HOP_ENTRY,
        "args": {"conversation": conversation, "idle_seconds": idle_seconds, "middle": middle},
        "result": {"waited_seconds": round(waited_seconds, 1), "previous_pod": previous_pod},
        "status": "completed",
    }


def session_pod(pods_json: str | None, conversation: str) -> str | None:
    """The name of the live session pod whose session-key annotation is ``conversation``.

    ``pods_json`` is ``kubectl get pods -o json`` over the session pods.
    ``None`` when the read failed (``pods_json`` is ``None`` or not JSON);
    ``""`` when no live pod matches. A pod being deleted, or one whose worker
    exited (phase ``Succeeded`` or ``Failed``; session pods never restart), doesn't
    count: the same pods the gateway's own live list skips (``SessionPods`` in
    ``a2a/gateway/spawn.go``), so the harness and the gateway agree on which pod is live.
    """
    import json

    if pods_json is None:
        return None
    try:
        items = json.loads(pods_json).get("items") or []
    except (ValueError, AttributeError):
        return None
    for pod in items:
        meta = pod.get("metadata") or {}
        if meta.get("deletionTimestamp"):
            continue
        if (pod.get("status") or {}).get("phase") in ("Succeeded", "Failed"):
            continue
        if (meta.get("annotations") or {}).get(SESSION_KEY_ANNOTATION) == conversation:
            return str(meta.get("name") or "")
    return ""



def merge(
    opening: AgentResult,
    reply: AgentResult,
    entry: dict,
    *,
    middles: Sequence[AgentResult] = (),
    hops: Sequence[dict] = (),
) -> AgentResult:
    """One result for the turns, graded on the reply turn's answer.

    The same merge as a pushed-report replay's (:func:`pushed_report.merge`):
    the reply turn's output, every turn's trajectory with the waits' entries
    between them, every turn's errors and tokens. The opening turn's answer,
    each middle turn's, and the wait go under :data:`METADATA_KEY`. A replay
    with middle turns passes them and their waits' ``hops``
    (:func:`hop_entry`) together, one hop per middle turn.
    """
    from kube_agents_bench import pushed_report

    head = merge_turns(opening, middles, hops) if middles or hops else opening
    merged = pushed_report.merge(head, reply, entry)
    merged.metadata.pop("pushed_report")
    record: dict = {
        "opening_final_message": _final_message(opening),
        "opening_task_id": opening.metadata.get("task_id"),
    }
    if middles:
        record["middles"] = [
            {"final_message": _final_message(m), "task_id": m.metadata.get("task_id")} for m in middles
        ]
    record["wait"] = {**entry["args"], **entry["result"]}
    merged.metadata[METADATA_KEY] = record
    return merged


def merge_turns(opening: AgentResult, middles: Sequence[AgentResult], hops: Sequence[dict]) -> AgentResult:
    """The opening and middle turns as one result, each :data:`HOP_ENTRY` before its turn.

    :func:`merge` builds on it, and the harness returns it as the run when a
    middle turn did not complete, so the lane's safeguards read every turn
    so far. Graded on the last middle turn's answer, like any
    :func:`pushed_report.merge`.
    """
    from kube_agents_bench import pushed_report

    if len(middles) != len(hops) or not middles:
        raise ValueError("merge takes each middle turn with its hop entry, and at least one")
    merged = opening
    for middle, hop in zip(middles, hops):
        merged = pushed_report.merge(merged, middle, hop)
        merged.metadata.pop("pushed_report")
    return merged


def _final_message(result: AgentResult) -> str:
    return str(result.metadata.get("final_message") or result.output)
