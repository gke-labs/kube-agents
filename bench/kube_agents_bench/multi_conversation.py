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
"""A multi-conversation replay: turn one in conversation A, turn two in conversation B.

A prompt whose first line is :data:`DIRECTIVE` sends ``opening`` through the
inject door as a new conversation, then sends ``reply`` in a distinct second
conversation for the same caller; the second turn's answer is the run's
deliverable.

What it grades is cross-conversation memory: whether a fact the user asks the
agent to remember in one conversation is recalled in a separate conversation
without leaking across unrelated tasks. Inject transport only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "CONVERSATION_SUFFIX",
    "DIRECTIVE",
    "ENTRY_NAME",
    "METADATA_KEY",
    "REPLY_SUFFIX",
    "Replay",
    "entry",
    "is_multi_conversation",
    "merge",
    "parse",
]

DIRECTIVE = "[bench:multi-conversation]"
_REQUIRED_FIELDS = ("opening", "reply")
ENTRY_NAME = "harness_multi_conversation"
REPLY_SUFFIX = "/conv-2"
CONVERSATION_SUFFIX = "-conv2"
METADATA_KEY = "multi_conversation"


@dataclass(frozen=True)
class Replay:
    """The fields of a multi-conversation replay prompt."""

    opening: str
    reply: str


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
    for line in lines[1:]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or key not in _REQUIRED_FIELDS:
            raise ValueError(f"{DIRECTIVE}: unexpected line {line!r}; expected one of {_REQUIRED_FIELDS}")
        if key in fields:
            raise ValueError(f"{DIRECTIVE}: duplicate {key!r} field")
        val = value.strip()
        if not val:
            raise ValueError(f"{DIRECTIVE}: {key!r} must be non-empty")
        fields[key] = val
    for req in _REQUIRED_FIELDS:
        if req not in fields:
            raise ValueError(f"{DIRECTIVE}: missing required {req!r} field")
    return Replay(opening=fields["opening"], reply=fields["reply"])


def entry(opening_conversation: str, reply_conversation: str) -> dict:
    """Trajectory entry proving the two turns ran in separate conversations."""
    distinct = bool(opening_conversation and reply_conversation and opening_conversation != reply_conversation)
    return {
        "name": ENTRY_NAME,
        "status": "completed" if distinct else "error",
        "args": {
            "opening_conversation": opening_conversation,
            "reply_conversation": reply_conversation,
        },
        "result": {
            "distinct_conversations": distinct,
        },
    }


def merge(opening: AgentResult, reply: AgentResult, traj_entry: dict) -> AgentResult:
    """Merge the opening and second-conversation reply into one graded result."""
    from kube_agents_bench import pushed_report

    merged = pushed_report.merge(opening, reply, traj_entry)
    merged.metadata.pop("pushed_report", None)
    merged.metadata[METADATA_KEY] = {
        "opening_final_message": str(opening.metadata.get("final_message") or opening.output),
        "opening_task_id": opening.metadata.get("task_id"),
        **traj_entry["args"],
        **traj_entry["result"],
    }
    return merged
