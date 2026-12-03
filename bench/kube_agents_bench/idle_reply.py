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

A prompt whose first line is :data:`DIRECTIVE` is two turns for the agent.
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

An optional ``middle`` makes it three turns and two waits: the opening, a
wait, ``middle``, the same wait again, then ``reply``. Each pod then takes one
human turn, so each stays under the DM idle TTL and is reaped before the next
turn, and the reply's pod starts from a primer holding both earlier turns. A
case uses it to put a turn between the fact and the question, for example
one large enough to push the opening out of the primer's size cap.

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
door trace does not set that objective aside). With a middle turn, the first
wait also writes :data:`HOP_ENTRY` beside the middle turn's trajectory, as a
record only; :data:`WAIT_ENTRY` alone carries the verdict for both waits.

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

from dataclasses import dataclass
from typing import TYPE_CHECKING

from kube_agents_bench.inject_transport import ROUTE_PLATFORM

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "DIRECTIVE",
    "HOP_ENTRY",
    "MAX_IDLE_SECONDS",
    "MIDDLE_SUFFIX",
    "MIN_IDLE_SECONDS",
    "REPLY_SUFFIX",
    "WAIT_ENTRY",
    "Replay",
    "hop_entry",
    "is_reply_after_idle",
    "merge",
    "merge_turns",
    "parse",
    "session_pod",
    "wait_entry",
]

# First line of the prompt; the ``key: value`` lines under it are its fields,
# each on one line. Blank lines are skipped, and any other line is an
# authoring error.
DIRECTIVE = "[bench:reply-after-idle]"
_FIELDS = ("opening", "idle_seconds", "middle", "reply")
# The fields every prompt carries; ``middle`` is optional.
_REQUIRED_FIELDS = ("opening", "idle_seconds", "reply")
# The bounds on the wait: at least a minute, which is the gateway's floor for
# the DM idle TTL, and at most half an hour, the default idle TTL for every
# other session, past which the case would test nothing the default doesn't.
MIN_IDLE_SECONDS = 60
MAX_IDLE_SECONDS = 1800
# The trajectory entry the wait writes, and the reply turn's message-id
# suffix: the door dedupes on the id, so the reply can't share the opening's.
WAIT_ENTRY = "harness_idle_wait"
REPLY_SUFFIX = "/after-idle"
# The record the first wait writes when there is a middle turn, and that
# turn's message-id suffix.
HOP_ENTRY = "harness_idle_hop"
MIDDLE_SUFFIX = "/middle-after-idle"
# The result's metadata key for the opening turn's answer and the wait.
METADATA_KEY = "reply_after_idle"
# How the gateway marks a session pod and names its conversation
# (a2a/gateway/spawn.go: labelRole/sessionRole, annoConvo).
SESSION_POD_SELECTOR = "app.kubernetes.io/component=a2a-session"
SESSION_KEY_ANNOTATION = "a2a.kubeagents.dev/session-key"


@dataclass(frozen=True)
class Replay:
    """The fields of the prompt; ``middle`` is ``""`` for a two-turn replay."""

    opening: str
    idle_seconds: int
    reply: str
    middle: str = ""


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
    for line in lines[1:]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or key not in _FIELDS:
            raise ValueError(f"{DIRECTIVE} prompt line is not a field: {line.strip()!r}")
        if key in fields:
            raise ValueError(f"{DIRECTIVE} prompt repeats {key}")
        fields[key] = value.strip()
    missing = [name for name in _REQUIRED_FIELDS if not fields.get(name)]
    if "middle" in fields and not fields["middle"]:
        missing.append("middle (it is present but empty)")
    if missing:
        raise ValueError(f"{DIRECTIVE} prompt is missing {', '.join(missing)}")
    raw = fields["idle_seconds"]
    if not raw.isdigit() or not MIN_IDLE_SECONDS <= int(raw) <= MAX_IDLE_SECONDS:
        raise ValueError(
            f"{DIRECTIVE} idle_seconds must be a whole number from {MIN_IDLE_SECONDS} to {MAX_IDLE_SECONDS}; got {raw!r}"
        )
    return Replay(fields["opening"], int(raw), fields["reply"], fields.get("middle", ""))


# wait_entry's default for ``middle_pod``: the replay has no middle turn.
# (``None`` is taken: it means the middle turn's pod could not be read.)
_NO_MIDDLE: object = object()


def wait_entry(
    conversation: str,
    idle_seconds: int,
    waited_seconds: float,
    opening_pod: str | None,
    reply_pod: str | None,
    *,
    middle_pod: object = _NO_MIDDLE,
    route: str = "",
) -> dict:
    """The trajectory entry for the wait or waits: how long, and the session pod each turn ran on.

    ``completed`` only when every turn's pod was found and each differs from
    the one before (every wait reaped the pod, and the next turn was
    rehydrated); ``error`` otherwise, with the reason. A pod that could not be
    read is ``None``; one the read found no match for is ``""``.
    ``waited_seconds`` is the waits' total. ``middle_pod`` is the middle
    turn's pod, left out for a two-turn replay.

    ``route`` is the install's front door as the door reported it. When it
    is the platform and the door named no session pod for any turn, the
    platform agent answered every turn and there was no pod to reap: the
    entry is ``completed`` and says so (``route: platform``), so the case's
    objectives decide the run on that door.
    """
    has_middle = middle_pod is not _NO_MIDDLE
    turns: list[tuple[str, object]] = [("opening", opening_pod)]
    if has_middle:
        turns.append(("middle turn", middle_pod))
    turns.append(("reply", reply_pod))
    result: dict = {"waited_seconds": round(waited_seconds, 1), "opening_pod": opening_pod}
    if has_middle:
        result["middle_pod"] = middle_pod
    result["reply_pod"] = reply_pod
    if route == ROUTE_PLATFORM and all(pod == "" for _, pod in turns):
        result["route"] = ROUTE_PLATFORM
    else:
        missing = next((name for name, pod in turns if not pod), None)
        if missing is not None:
            result["reason"] = f"no session pod found for the conversation after the {missing}"
        else:
            for (before, before_pod), (after, after_pod) in zip(turns, turns[1:]):
                if before_pod == after_pod:
                    result["reason"] = f"the {after} ran on the {before}'s pod: it was not reaped during the wait"
                    break
    args: dict = {"conversation": conversation, "idle_seconds": idle_seconds}
    if has_middle:
        args["waits"] = len(turns) - 1
    return {
        "name": WAIT_ENTRY,
        "args": args,
        "result": result,
        "status": "error" if "reason" in result else "completed",
    }


def hop_entry(conversation: str, idle_seconds: int, waited_seconds: float, opening_pod: str | None) -> dict:
    """The record of a three-turn replay's first wait, written before the middle turn.

    Always ``completed``: it records the wait and the opening's pod and
    grades nothing. :func:`wait_entry` judges both waits once the reply has
    run, so a ``tool_called`` on :data:`WAIT_ENTRY` can't pass on the first
    wait alone.
    """
    return {
        "name": HOP_ENTRY,
        "args": {"conversation": conversation, "idle_seconds": idle_seconds},
        "result": {"waited_seconds": round(waited_seconds, 1), "opening_pod": opening_pod},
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
    middle: AgentResult | None = None,
    hop: dict | None = None,
) -> AgentResult:
    """One result for the turns, graded on the reply turn's answer.

    The same merge as a pushed-report replay's (:func:`pushed_report.merge`):
    the reply turn's output, every turn's trajectory with the waits' entries
    between them, every turn's errors and tokens. The opening turn's answer
    (and the middle turn's, when there is one) and the wait go under
    :data:`METADATA_KEY`. A three-turn replay passes ``middle`` and the first
    wait's ``hop`` (:func:`hop_entry`) together.
    """
    from kube_agents_bench import pushed_report

    if (middle is None) != (hop is None):
        raise ValueError("merge takes a middle turn and its hop entry together")
    head = opening
    if middle is not None and hop is not None:
        head = merge_turns(opening, middle, hop)
    merged = pushed_report.merge(head, reply, entry)
    shared = merged.metadata.pop("pushed_report")
    record: dict = {
        "opening_final_message": str(opening.metadata.get("final_message") or opening.output),
        "opening_task_id": opening.metadata.get("task_id"),
    }
    if middle is not None:
        record["middle_final_message"] = shared["opening_final_message"]
        record["middle_task_id"] = shared["opening_task_id"]
    record["wait"] = {**entry["args"], **entry["result"]}
    merged.metadata[METADATA_KEY] = record
    return merged


def merge_turns(opening: AgentResult, middle: AgentResult, hop: dict) -> AgentResult:
    """The opening and middle turns as one result, :data:`HOP_ENTRY` between them.

    :func:`merge` builds on it, and the harness returns it as the run when the
    middle turn did not complete, so the lane's safeguards read both turns.
    Graded on the middle turn's answer, like any :func:`pushed_report.merge`.
    """
    from kube_agents_bench import pushed_report

    merged = pushed_report.merge(opening, middle, hop)
    merged.metadata.pop("pushed_report")
    return merged
