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
"""A multi-conversation replay: turn one in conversation A, optional middle turns, final turn in conversation B.

A prompt whose first line is :data:`DIRECTIVE` sends ``opening`` through the
inject door as a new conversation, optional repeatable ``middle`` turns (up to
:data:`MAX_MIDDLES`) each in its own distinct conversation, then sends ``reply``
in a distinct final conversation (for the same caller, or ``reply_author`` when
set for cross-user isolation); the final turn's answer is the run's deliverable.

What it grades is cross-conversation memory: whether a fact the user asks the
agent to remember in one conversation is recalled, forgotten, or isolated from
other users across separate conversations. Inject transport only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Sequence

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "CONVERSATION_SUFFIX",
    "DIRECTIVE",
    "ENTRY_NAME",
    "MAX_MIDDLES",
    "METADATA_KEY",
    "MIDDLE_CONVERSATION_SUFFIX_PREFIX",
    "MIDDLE_MESSAGE_SUFFIX_PREFIX",
    "REPLY_SUFFIX",
    "Replay",
    "entry",
    "is_multi_conversation",
    "merge",
    "merge_turns",
    "middle_conversation",
    "middle_suffix",
    "parse",
]

DIRECTIVE = "[bench:multi-conversation]"
_FIELDS = ("opening", "middle", "reply", "reply_author")
_REQUIRED_FIELDS = ("opening", "reply")
_REPEATABLE_FIELDS = ("middle",)
MAX_MIDDLES = 4
ENTRY_NAME = "harness_multi_conversation"
REPLY_SUFFIX = "/conv-2"
CONVERSATION_SUFFIX = "-conv2"
MIDDLE_CONVERSATION_SUFFIX_PREFIX = "-middle-"
MIDDLE_MESSAGE_SUFFIX_PREFIX = "/middle-"
METADATA_KEY = "multi_conversation"


@dataclass(frozen=True)
class Replay:
    """The fields of a multi-conversation replay prompt."""

    opening: str
    reply: str
    middles: tuple[str, ...] = ()
    reply_author: str = ""


def middle_conversation(base_conversation: str, n: int) -> str:
    """The conversation key of the ``n``th middle turn (from 1)."""
    return f"{base_conversation}{MIDDLE_CONVERSATION_SUFFIX_PREFIX}{n}"


def middle_suffix(n: int) -> str:
    """The message-id suffix of the ``n``th middle turn (from 1)."""
    return f"{MIDDLE_MESSAGE_SUFFIX_PREFIX}{n}"


def is_multi_conversation(prompt: str) -> bool:
    """Whether the prompt's first non-blank line opens with :data:`DIRECTIVE`."""
    return prompt.strip().partition("\n")[0].startswith(DIRECTIVE)


def parse(prompt: str) -> Replay | None:
    """Parse a multi-conversation prompt, or return ``None`` for an ordinary ask."""
    if not is_multi_conversation(prompt):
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
            raise ValueError(f"{DIRECTIVE}: unexpected line {line!r}; expected one of {_FIELDS}")
        val = value.strip()
        if not val:
            raise ValueError(f"{DIRECTIVE}: {key!r} must be non-empty")
        order.append(key)
        if key in _REPEATABLE_FIELDS:
            middles.append(val)
            continue
        if key in fields:
            raise ValueError(f"{DIRECTIVE}: duplicate {key!r} field")
        fields[key] = val
    for req in _REQUIRED_FIELDS:
        if req not in fields:
            raise ValueError(f"{DIRECTIVE}: missing required {req!r} field")
    if middles and not (
        order.index("opening") < order.index("middle")
        and len(order) - 1 - order[::-1].index("middle") < order.index("reply")
    ):
        raise ValueError(f"{DIRECTIVE}: middle lines must come after opening and before reply")
    if len(middles) > MAX_MIDDLES:
        raise ValueError(f"{DIRECTIVE}: {len(middles)} middle turns; at most {MAX_MIDDLES}")
    return Replay(
        opening=fields["opening"],
        reply=fields["reply"],
        middles=tuple(middles),
        reply_author=fields.get("reply_author", ""),
    )


def entry(
    opening_conversation: str,
    reply_conversation: str,
    *,
    middle_conversations: Sequence[str] = (),
    reply_author: str = "",
) -> dict:
    """Trajectory entry proving the turns ran in separate conversations."""
    convs = [opening_conversation, *middle_conversations, reply_conversation]
    distinct = all(convs) and len(set(convs)) == len(convs)
    args: dict[str, object] = {
        "opening_conversation": opening_conversation,
        "reply_conversation": reply_conversation,
    }
    if middle_conversations:
        args["middle_conversations"] = list(middle_conversations)
    if reply_author:
        args["reply_author"] = reply_author
    return {
        "name": ENTRY_NAME,
        "status": "completed" if distinct else "error",
        "args": args,
        "result": {
            "distinct_conversations": distinct,
        },
    }


def merge_turns(opening: AgentResult, middles: Sequence[AgentResult]) -> AgentResult:
    """Fold ``opening`` and ``middles`` into one result, preserving earlier turns' trajectories and tokens."""
    from kube_agents_bench import pushed_report

    head = opening
    for middle in middles:
        head = pushed_report.fold_turns(head, middle, [])
    return head


def merge(
    opening: AgentResult,
    reply: AgentResult,
    traj_entry: dict,
    *,
    middles: Sequence[AgentResult] = (),
) -> AgentResult:
    """Merge the opening, optional middle turns, and final-conversation reply into one graded result."""
    from kube_agents_bench import pushed_report

    head = merge_turns(opening, middles)
    merged = pushed_report.merge(head, reply, traj_entry)
    merged.metadata.pop("pushed_report", None)
    record: dict[str, object] = {
        "opening_final_message": str(opening.metadata.get("final_message") or opening.output),
        "opening_task_id": opening.metadata.get("task_id"),
        **traj_entry["args"],
        **traj_entry["result"],
    }
    if middles:
        record["middles"] = [
            {
                "final_message": str(m.metadata.get("final_message") or m.output),
                "task_id": m.metadata.get("task_id"),
            }
            for m in middles
        ]
    merged.metadata[METADATA_KEY] = record
    return merged
