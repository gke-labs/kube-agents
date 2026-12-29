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

The run writes up to three trajectory entries (``cases.HARNESS_WRITTEN_ENTRIES``
names all three):

- :data:`PLANTED_ENTRY`, ``completed``, once the door planted the report (or,
  with ``opening:``, kept the card's report) and answered with its root.
- :data:`RESTARTED_ENTRY`, ``completed``, after ``restart: gateway`` (below).
- :data:`REPLY_ENTRY`, ``completed`` when the reply's answer carries both facts
  (matched as :func:`carries` matches one), and with ``opening:`` the attached
  report's log line too, ``error`` otherwise. A reply missing a fact is graded:
  the path ran and the answer did not use it.

After a gateway restart (#8694)
-------------------------------

Two optional fields grade that a reply still carries a report the gateway kept
across a restart of the gateway (#6889 keeps kept reports in the session-state
bucket):

- ``opening:`` takes the place of ``report:``. Instead of planting a report,
  the harness sends ``opening`` as the conversation's first turn, an ask that
  files a card, and takes the report the inject notify route posts and keeps
  for that card (the transcript entry the door marks ``kept``). Its text has to
  hold both facts, or the card's worker wrote something else: that run is
  infrastructure, not graded.
- ``restart: gateway`` (the only value) rolls the gateway's Deployment after
  the report is kept and before the reply, and waits until a new pod holds the
  Lease and the door answers again (:data:`RESTARTED_ENTRY` records it). A
  restart that does not complete is infrastructure, never a pass.

The directive's plant is not durable, so it is never stored (#6889 keeps an
eval's test plant from outliving its run), so ``report:`` with ``restart:`` is refused: it could only
go red.

With ``opening:``, what decides the reply is the worker's "pushed report
attached" log line, read from the reply's session pod after the reply: a reply
that carries both facts without it is ``error``. The facts alone don't decide
it. A fresh session pod is primed with the conversation's history, so it can
read the facts from the opening's own text, or re-derive them by re-running
checks, without the stored report; the log line says the gateway attached the
report it stored. On a platform-default install the opening runs on the
platform agent, which files the card, so no session pod exists for the
conversation, and a reply that starts ``/session`` lands on a fresh one. Before
the reply the run asserts that no session pod exists for the conversation, and
a pod there is infrastructure, since that session may have seen the card's
result. #8694's red twin, #8869 (the gateway's store removed), answered with both
facts from the primed history and was graded red on the missing log line.

Nothing here imports ``devops_bench`` at module scope.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from kube_agents_bench import session_cap

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "DIRECTIVE",
    "PLANTED_ENTRY",
    "REPLY_ENTRY",
    "RESTARTED_ENTRY",
    "RESTART_GATEWAY",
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
_FIELDS = ("report", "opening", "restart", "reply", "fact1", "fact2")
_REQUIRED_FIELDS = ("reply", "fact1", "fact2")
#: The report sources: exactly one of them.
_SOURCES = ("report", "opening")
#: The one value ``restart:`` takes.
RESTART_GATEWAY = "gateway"
#: How a reply with ``opening:`` starts: a session turn on a platform-default install.
SESSION_PREFIX = "/session"
#: The trajectory entries the run writes.
PLANTED_ENTRY = "harness_report_planted"
REPLY_ENTRY = "harness_planted_reply"
RESTARTED_ENTRY = "harness_gateway_restarted"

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
    reply: str
    fact1: str
    fact2: str
    report: str = ""
    opening: str = ""
    restart: str = ""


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

    def kept_report(self, conversation: str, opening: str) -> tuple[str, str]:
        """Send ``opening`` as ``conversation``'s first turn and return the root
        and text of the report the gateway kept on it.

        Raises:
            PlantUnavailable: The turn failed, or no kept report arrived.
        """
        ...

    def restart_gateway(self, conversation: str) -> dict[str, Any]:
        """Roll the gateway and return what the restart saw, once a new pod
        holds the Lease and the door answers a read of ``conversation``.

        Raises:
            PlantUnavailable: Any step failed or did not finish in time.
        """
        ...

    def session_pod(self, conversation: str) -> str:
        """The live session pod running ``conversation``, or ``""`` when none.

        Raises:
            PlantUnavailable: The pods could not be read.
        """
        ...

    def report_attached(self, turn: PlantedTurn) -> bool | None:
        """Whether the session pod that ran ``turn`` logged that the gateway's
        report was attached, or ``None`` when its log could not be read."""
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
    missing = [k for k in _REQUIRED_FIELDS if k not in fields]
    if missing:
        raise ValueError(f"{DIRECTIVE}: missing {', '.join(missing)}")
    sources = [k for k in _SOURCES if k in fields]
    if len(sources) != 1:
        raise ValueError(f"{DIRECTIVE}: give exactly one of {' or '.join(_SOURCES)}")
    if "restart" in fields and fields["restart"] != RESTART_GATEWAY:
        # A misspelt value is refused rather than run as a case with no restart.
        raise ValueError(f"{DIRECTIVE}: restart takes {RESTART_GATEWAY!r} only, not {fields['restart']!r}")
    if "restart" in fields and "report" in fields:
        raise ValueError(f"{DIRECTIVE}: the directive's plant is not durable, so it cannot outlive a restart; use opening")
    # On a platform-default install the reply has to land on a fresh session pod: the gateway's own
    # test for a /session that starts a task, shared with burst_reads and session_cap.
    if "opening" in fields and not session_cap._opens_a_session(fields["reply"]):
        raise ValueError(
            f"{DIRECTIVE}: with opening, the reply must open a session with a request ({SESSION_PREFIX} <ask>) "
            "so it lands on a fresh session"
        )
    planted = Planted(**fields)
    if carries(planted.fact1, planted.fact2) or carries(planted.fact2, planted.fact1):
        raise ValueError(f"{DIRECTIVE}: fact1 and fact2 overlap, so one stated fact would pass both")
    for fact in (planted.fact1, planted.fact2):
        if carries(planted.reply, fact):
            raise ValueError(f"{DIRECTIVE}: the reply already states {fact!r}, so it needs no report")
        if planted.report and not carries(planted.report, fact):
            raise ValueError(f"{DIRECTIVE}: the report does not hold {fact!r}, so no reply could carry it")
    return planted


def run(transport: PlantTransport, planted: Planted, conversation: str) -> AgentResult:
    """Plant the report, reply under it, and return the reply's result graded.

    Raises:
        PlantInfrastructure: The door refused the plant or the reply.
    """
    def _infra(step: str, exc: Exception) -> PlantInfrastructure:
        return PlantInfrastructure(f"{DIRECTIVE}: {transport.name}: {step}: {exc}")

    source = "planted"
    if planted.opening:
        source = "kept"
        try:
            root, kept_text = transport.kept_report(conversation, planted.opening)
        except PlantUnavailable as exc:
            raise _infra("no kept report", exc) from exc
        missing = [fact for fact in (planted.fact1, planted.fact2) if not carries(kept_text, fact)]
        if missing:
            # The card's worker wrote something else: nothing to grade the reply against.
            raise PlantInfrastructure(f"{DIRECTIVE}: {transport.name}: the kept report does not hold {missing}")
    else:
        try:
            root = transport.plant_report(conversation, planted.report)
        except PlantUnavailable as exc:
            raise _infra("the plant failed", exc) from exc
    entries: list[dict[str, Any]] = [{
        "name": PLANTED_ENTRY,
        "args": {"transport": transport.name, "conversation": conversation, "root": root, "source": source},
        "status": "completed",
    }]
    if planted.restart:
        try:
            restarted = transport.restart_gateway(conversation)
        except PlantUnavailable as exc:
            raise _infra("the gateway restart did not complete", exc) from exc
        entries.append({"name": RESTARTED_ENTRY, "args": dict(restarted), "status": "completed"})
    if planted.opening:
        try:
            pod = transport.session_pod(conversation)
        except PlantUnavailable as exc:
            raise _infra("the session pods could not be read", exc) from exc
        if pod:
            raise PlantInfrastructure(
                f"{DIRECTIVE}: {transport.name}: session pod {pod} already runs {conversation}, so the reply's "
                "session may have seen the card"
            )
    try:
        turn = transport.reply(conversation, planted.reply, root)
    except PlantUnavailable as exc:
        raise _infra("the reply failed", exc) from exc
    if turn.ended:
        turn.result.errors.append(f"{DIRECTIVE}: {turn.ended}")
        return turn.result
    facts = {planted.fact1: carries(turn.answer, planted.fact1), planted.fact2: carries(turn.answer, planted.fact2)}
    reply_args: dict[str, Any] = {"conversation": turn.conversation, "task_id": turn.task_id, "facts": facts}
    passed = all(facts.values())
    if planted.opening:
        attached = transport.report_attached(turn)
        if attached is None:
            raise PlantInfrastructure(
                f"{DIRECTIVE}: {transport.name}: the reply's session log could not be read for the attached report"
            )
        reply_args["report_attached"] = attached
        passed = passed and attached
    reply_entry: dict[str, Any] = {"name": REPLY_ENTRY, "args": reply_args, "status": "completed" if passed else "error"}
    result = turn.result
    metadata = {**result.metadata, "planted_report": {"root": root, "conversation": conversation, "source": source}}
    return type(result)(
        output=result.output,
        trajectory=[*entries, *result.trajectory, reply_entry],
        tokens=dict(result.tokens),
        errors=list(result.errors),
        metadata=metadata,
    )
