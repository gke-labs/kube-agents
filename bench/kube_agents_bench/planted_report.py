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
"""A reply under a report the session never produced (#6870, #7275).

A prompt whose first line is :data:`DIRECTIVE` plants a report into a fresh
conversation the way the gateway's notify route posts a scheduled report or an
alert, then sends one human turn on that conversation naming the report's root
as its ``replyTo``. The planted report is the conversation's first entry, so no
session exists when the reply arrives: the session that answers it can only
know the report's facts through the gateway attaching the kept report to the
reply (the ``pushedReport`` part) and the worker framing it. That is the path a
reply in a chat thread under a scheduled report takes.

The reply has to carry both facts (:attr:`Planted.fact1`, :attr:`Planted.fact2`).
:func:`parse` refuses a case whose reply already states a fact, or whose
report doesn't hold both, so the answer can come only from the report.

A report a turn of the conversation's own produced (a card it delegated) would
not isolate the attachment: on the session front door the session is woken
with the card's result, so it holds the facts before any reply. Here nothing in
the conversation produced the report.

The harness drives it through :class:`PlantTransport`; the one today is the
inject door (``harness._InjectPlantTransport``), whose eval-only route plants a
report (``inject_transport.PLANT_REPORT_SUFFIX``). A door that refuses that
shape (an older gateway, or an install without the eval route) is
infrastructure, never a pass. A plant a gateway standby refused (with two
replicas) is sent again once the tunnel finds the Lease holder; any other
failure is not, since it may have come after the report was kept.

On either front door the reply is graded: the gateway attaches the kept report
on every route, where the hermes-bridge (the platform door) or the session
worker (#7774, the session door) frames it.

The run writes two trajectory entries (``cases.HARNESS_WRITTEN_ENTRIES`` names
both):

- :data:`PLANTED_ENTRY`, ``completed``, once the door planted the report and
  answered with its root.
- :data:`REPLY_ENTRY`, ``completed`` when the reply's answer carries both facts
  (matched as :func:`carries` matches one), ``error`` otherwise.
  A reply missing a fact is graded: the path ran and the answer did not use it.

Nothing here imports ``devops_bench`` at module scope.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "DIRECTIVE",
    "PLANTED_ENTRY",
    "REPLY_ENTRY",
    "PlantInfrastructure",
    "PlantTransport",
    "PlantUnavailable",
    "Planted",
    "PlantedTurn",
    "carries",
    "is_reply_under_planted_report",
    "parse",
    "run",
]

#: The first line of a planted-report prompt. The ``key: value`` lines under it
#: are its fields, each on one line; blank lines are skipped, any other line is
#: an authoring error.
DIRECTIVE = "[bench:reply-under-planted-report]"
_FIELDS = ("report", "reply", "fact1", "fact2")
#: The trajectory entries the run writes.
PLANTED_ENTRY = "harness_report_planted"
REPLY_ENTRY = "harness_planted_reply"

# Emphasis marks at a token's edge only: an underscore inside an identifier
# (``gke_proj_np-7``, ``node_pool``) is part of it, not Markdown.
_EMPHASIS = re.compile(r"(?<!\w)[*_`]+|[*_`]+(?!\w)")
_SPACE = re.compile(r"\s+")


def _normalize(text: str) -> str:
    return _SPACE.sub(" ", _EMPHASIS.sub("", text)).strip().casefold()


def carries(answer: str, fact: str) -> bool:
    """Whether ``answer`` states ``fact``: with case, Markdown emphasis (at a
    token's edge; an underscore inside a word is kept) and whitespace runs
    aside, as ``report_contains`` matches a required phrase,
    and as a whole token: no letter, digit or underscore runs on from
    either end, so ``42`` is not in ``420`` nor ``np-quartz-7`` in
    ``np-quartz-70``."""
    want = _normalize(fact)
    if not want:
        return False
    return re.search(rf"(?<!\w){re.escape(want)}(?!\w)", _normalize(answer)) is not None


class PlantUnavailable(RuntimeError):
    """A :class:`PlantTransport` could not plant or reply for a reason that is
    not the agent's (the door refused the shape, could not be reached, or the
    reply started nothing). Raised by implementations."""


class PlantInfrastructure(RuntimeError):
    """The run cannot be graded: the harness records it as infrastructure."""


@dataclass(frozen=True)
class Planted:
    report: str
    reply: str
    fact1: str
    fact2: str


@dataclass
class PlantedTurn:
    """The reply's outcome: its result, the conversation and task it ran on, and
    the answer as a customer would read it."""

    result: AgentResult
    conversation: str
    task_id: str
    answer: str
    #: Set when the reply errored before the door started a task (a budget
    #: below the gateway's floor, a non-numeric setting): the run's own error,
    #: graded as it stands.
    ended: str = ""


@runtime_checkable
class PlantTransport(Protocol):
    """A way to plant a report into a conversation and reply under it."""

    name: str

    def plant_report(self, conversation: str, text: str) -> str:
        """Plant ``text`` as a kept report on ``conversation`` and return its root.

        Raises:
            PlantUnavailable: The door refused or could not take the plant.
        """
        ...

    def reply(self, conversation: str, text: str, reply_to: str) -> PlantedTurn:
        """Send ``text`` as a human turn on ``conversation`` naming ``reply_to``.

        Raises:
            PlantUnavailable: The turn could not be sent or started nothing.
        """
        ...


def is_reply_under_planted_report(prompt: str) -> bool:
    """Whether ``prompt``'s first line starts with :data:`DIRECTIVE`. A near miss
    (fields glued onto the directive's line) is one here too, so :func:`parse`
    refuses it rather than the ask reaching the agent as text."""
    return prompt.strip().partition("\n")[0].startswith(DIRECTIVE)


def parse(prompt: str) -> Planted | None:
    """The case ``prompt`` describes, or ``None`` when it is not this directive.

    Raises:
        ValueError: A field is missing, repeated or empty; a line is not a
            field; the reply already states a fact; or the report holds
            neither fact.
    """
    if not is_reply_under_planted_report(prompt):
        return None
    if prompt.strip().partition("\n")[0].strip() != DIRECTIVE:
        raise ValueError(f"{DIRECTIVE}: the directive must be alone on the first line")
    fields: dict[str, str] = {}
    for line in prompt.strip().splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or key not in _FIELDS:
            raise ValueError(f"{DIRECTIVE}: {line!r} is not one of the fields {', '.join(_FIELDS)}")
        if key in fields:
            raise ValueError(f"{DIRECTIVE}: {key} is given twice")
        if not value.strip():
            raise ValueError(f"{DIRECTIVE}: {key} is empty")
        fields[key] = value.strip()
    missing = [k for k in _FIELDS if k not in fields]
    if missing:
        raise ValueError(f"{DIRECTIVE}: missing {', '.join(missing)}")
    planted = Planted(**fields)
    if carries(planted.fact1, planted.fact2) or carries(planted.fact2, planted.fact1):
        raise ValueError(f"{DIRECTIVE}: fact1 and fact2 overlap, so one stated fact would pass both")
    for fact in (planted.fact1, planted.fact2):
        if carries(planted.reply, fact):
            raise ValueError(f"{DIRECTIVE}: the reply already states {fact!r}, so it needs no report")
        if not carries(planted.report, fact):
            raise ValueError(f"{DIRECTIVE}: the report does not hold {fact!r}, so no reply could carry it")
    return planted


def run(transport: PlantTransport, planted: Planted, conversation: str) -> AgentResult:
    """Plant the report, reply under it, and return the reply's result graded.

    Raises:
        PlantInfrastructure: The door refused the plant or the reply.
    """
    try:
        root = transport.plant_report(conversation, planted.report)
    except PlantUnavailable as exc:
        raise PlantInfrastructure(f"{DIRECTIVE}: {transport.name}: the plant failed: {exc}") from exc
    try:
        turn = transport.reply(conversation, planted.reply, root)
    except PlantUnavailable as exc:
        raise PlantInfrastructure(f"{DIRECTIVE}: {transport.name}: the reply failed: {exc}") from exc
    if turn.ended:
        turn.result.errors.append(f"{DIRECTIVE}: {turn.ended}")
        return turn.result
    facts = {planted.fact1: carries(turn.answer, planted.fact1), planted.fact2: carries(turn.answer, planted.fact2)}
    planted_entry: dict[str, Any] = {
        "name": PLANTED_ENTRY,
        "args": {"transport": transport.name, "conversation": conversation, "root": root},
        "status": "completed",
    }
    reply_entry: dict[str, Any] = {
        "name": REPLY_ENTRY,
        "args": {"conversation": turn.conversation, "task_id": turn.task_id, "facts": facts},
        "status": "completed" if all(facts.values()) else "error",
    }
    result = turn.result
    metadata = {**result.metadata, "planted_report": {"root": root, "conversation": conversation}}
    return type(result)(
        output=result.output,
        trajectory=[planted_entry, *result.trajectory, reply_entry],
        tokens=dict(result.tokens),
        errors=list(result.errors),
        metadata=metadata,
    )
