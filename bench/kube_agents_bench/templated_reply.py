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
"""A templated reply: the opening turn, then a reply built from what that turn showed.

A prompt whose first line is :data:`DIRECTIVE` is two turns for the agent.
``opening`` goes through the inject door as the first turn. Once that turn
has ended, the harness searches its transcript (the posts the conversation
showed for it, and its answer) with ``match``, a regular expression with
exactly one capture group, and sends ``reply`` on the same conversation with
:data:`PLACEHOLDER` replaced by what the group captured. The reply turn's
answer is the run's deliverable, and the case's objectives grade after it,
as for any case.

A case uses it when the second message depends on something only the first
turn produces: a confirm code a gateway card shows (``reply "Confirm proposal
ABC123"``), an id the agent names, a link it returns. The first match in the
transcript is used.

When ``match`` finds nothing, or its group captures nothing, no reply is
sent: the run fails with a :data:`ENTRY` trajectory entry in ``error`` and an
error naming the pattern, rather than sending an empty or partial message
the agent would answer as if it were the case's turn.

It runs on the inject transport only, which every CI lane uses, as for
:mod:`idle_reply`. Nothing here imports devops_bench at module scope.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "DIRECTIVE",
    "ENTRY",
    "METADATA_KEY",
    "PLACEHOLDER",
    "REPLY_SUFFIX",
    "Replay",
    "entry",
    "is_templated_reply",
    "merge",
    "parse",
    "render",
]

# First line of the prompt; the ``key: value`` lines under it are its fields,
# each once, on one line. Blank lines are skipped, and any other line is an
# authoring error.
DIRECTIVE = "[bench:templated-reply]"
_FIELDS = ("opening", "match", "reply")
# Where the captured text goes in ``reply``.
PLACEHOLDER = "{1}"
# The reply turn's message-id suffix: the door dedupes on the id, so the reply
# can't share the opening's.
REPLY_SUFFIX = "/templated-reply"
# The trajectory entry the harness writes between the turns: what matched and
# what was sent, or why nothing was.
ENTRY = "harness_templated_reply"
# The result's metadata key for the opening turn's answer and the match.
METADATA_KEY = "templated_reply"


@dataclass(frozen=True)
class Replay:
    """The fields of the prompt, with ``match`` compiled."""

    opening: str
    match: re.Pattern[str]
    reply: str


def is_templated_reply(prompt: str) -> bool:
    """Whether the prompt's first non-blank line opens with the directive. A
    near miss (the fields glued onto the directive's line) counts, so
    :func:`parse` refuses it rather than sending the directive to the agent."""
    return prompt.strip().partition("\n")[0].startswith(DIRECTIVE)


def parse(prompt: str) -> Replay | None:
    """The replay ``prompt`` asks for, or ``None`` when it is an ordinary ask.

    Raises :class:`ValueError` for a prompt missing a field or repeating one,
    a line that is not a field, a ``match`` that doesn't compile or doesn't
    have exactly one capture group, or a ``reply`` without
    :data:`PLACEHOLDER`: a case authoring error, not a run.
    """
    if not is_templated_reply(prompt):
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
    missing = [name for name in _FIELDS if not fields.get(name)]
    if missing:
        raise ValueError(f"{DIRECTIVE} prompt is missing {', '.join(missing)}")
    try:
        pattern = re.compile(fields["match"])
    except re.error as exc:
        raise ValueError(f"{DIRECTIVE} match is not a regular expression: {exc}") from exc
    if pattern.groups != 1:
        raise ValueError(f"{DIRECTIVE} match must have exactly one capture group; it has {pattern.groups}")
    if PLACEHOLDER not in fields["reply"]:
        raise ValueError(f"{DIRECTIVE} reply must use {PLACEHOLDER} for what match captures")
    return Replay(fields["opening"], pattern, fields["reply"])


def render(replay: Replay, transcript: str) -> str | None:
    """The reply to send, from the first match of ``replay.match`` in ``transcript``.

    ``None`` when nothing matches or the group captured nothing: the caller
    then sends no reply at all.
    """
    found = replay.match.search(transcript)
    if found is None:
        return None
    captured = found.group(1)
    if not captured:
        return None
    return replay.reply.replace(PLACEHOLDER, captured)


def entry(conversation: str, replay: Replay, sent: str | None) -> dict:
    """The trajectory entry for the step between the turns.

    ``completed`` with the text sent; ``error`` with the reason when nothing
    matched, so a case's ``tool_called`` on :data:`ENTRY` with
    ``require_success`` fails such a run outright.
    """
    args = {"conversation": conversation, "match": replay.match.pattern}
    if sent is None:
        return {
            "name": ENTRY,
            "args": args,
            "result": {"reason": f"no match for {replay.match.pattern!r} in the opening turn"},
            "status": "error",
        }
    return {"name": ENTRY, "args": args, "result": {"sent": sent}, "status": "completed"}


def merge(opening: AgentResult, reply: AgentResult, step: dict) -> AgentResult:
    """One result for the two turns, graded on the reply turn's answer.

    The same merge as a pushed-report replay's (:func:`pushed_report.merge`):
    the reply turn's output, both turns' trajectories with :data:`ENTRY`
    between them, both turns' errors and tokens. The opening turn's answer and
    the step go under :data:`METADATA_KEY`.
    """
    from kube_agents_bench import pushed_report

    merged = pushed_report.merge(opening, reply, step)
    merged.metadata.pop("pushed_report")
    merged.metadata[METADATA_KEY] = {
        "opening_final_message": str(opening.metadata.get("final_message") or opening.output),
        "opening_task_id": opening.metadata.get("task_id"),
        **step["args"],
        **step["result"],
    }
    return merged
