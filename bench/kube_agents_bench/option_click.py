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
"""A click on an option of a planted triage report.

A prompt whose first line is :data:`DIRECTIVE` plants a triage report on the
conversation of the run through the plant route of the inject door. The harness reads the
``messageId`` of the planted entry from the transcript. Then it sends the fixed
option reply (``click:``) with that id as ``clicked``
(``inject_transport.CLICKED_FIELD``), and the door delivers the turn as a click
on the report (``docs/designs/inject-door-click.md``).

The directive has three uses.

A click with no task running
----------------------------

Without ``running:`` and without ``opening:``, the click is the first turn of
the conversation. It opens a task, and the harness follows that task and the
cards of its session as it follows a reply under a pushed report. The case
grades what the turn did. A click that starts no task is infrastructure.

An optional ``confirm:`` is one more message. The harness sends it on the
same conversation after the agent's answer to the click, as a person answers
a question of that answer. The answer of that last turn is then the
deliverable, and the wait for the cards comes after it. The harness records
``pushed_report.CONFIRM_ENTRY`` between the two turns. A click turn that did
not complete gets no ``confirm``: the run is the click turn, with that entry
in ``error`` and an error that says so. ``confirm:`` beside ``running:`` is
an authoring error.

A click that the stored row answers
-----------------------------------

With ``opening:``, the click turn carries no report from the gateway, and the
hermes-bridge reads the report from the row that is stored for the
conversation, as it does for an option click in the thread of an alert
(``a2a/hermes-bridge/incident.go``). On the ``platform`` route the bridge
acts on an ``apply`` under a relayed report only when the incident source of
that report is on its apply list, and the door gives a planted report no such
source, so a case that grades what an ``apply`` click opens takes this use.
The harness does four steps:

1. It sends ``opening:`` as the first turn of the conversation, so the
   conversation has a session. The text must make the agent file no card.
2. It stores ``report:`` as the row of the conversation (``pushed_report.plant``)
   with the source :data:`ROW_SOURCE`, and it records
   ``pushed_report.PLANT_ENTRY``.
3. It plants ``report:`` through the plant route, and then
   :data:`FILLER_PLANTS` more reports (:func:`filler_reports`) on the same
   conversation. The gateway keeps a bounded number of planted reports for a
   conversation, the oldest forgotten first, so it then keeps no copy of the
   first one. The door's own record of its plants still holds it.
4. It sends the click on the first planted report. The click is not the first
   turn here: the gateway refuses an option click while its record still holds
   the task of the opening turn, and the door answers ``no-task`` with the
   notice :data:`REFUSED_NOTICE`. The harness sends such a click again under a
   new message id, as many times as it sends a reply again
   (``harness._send_follow_up_turn``); a click still refused with that notice
   is infrastructure. A click that the gateway refuses with another answer is
   not sent again: the run is then an error of its own, with the texts of that
   answer. Then the harness follows the task of the click and the cards of its
   session.

The run is graded on the answer of the click turn. The trajectory is the
opening turn's, the two entries of the harness, then the click turn's. An
opening turn that did not complete gets no row, no plant and no click: the
run is that turn, with an error that says so.

The use holds on the ``platform`` route only: a session pod reads no stored
row, and on the session route the gateway refuses an option click that
carries no report. So when the door reports the session route for the opening
turn, the harness stores no row, plants nothing and sends no click. The run
is the opening turn as it is, with no error and no infrastructure marker. Its
record holds the route, and the scorer reads a case that declares
``requires_route: platform`` as not graded on that door. An opening turn for
which the door reports the ``platform`` route, or no route, goes on to the
other three steps.

``opening:`` beside ``running:``, ``confirm:`` or ``incident_source:`` is an
authoring error.

A click while a task runs
-------------------------

With ``running:``, the harness sends that ask first and reads the door until
the read route shows its task at work. Then it sends the click. The gateway
refuses an option click while a task runs: it posts a notice and starts
nothing. The harness records two entries:

- :data:`REFUSED_ENTRY` is ``completed`` when the door answers the click with
  the code ``no-task`` and no task id, and the entries of that answer hold the
  refusal notice and no acknowledgement of a steer. A typed message in place
  of the click is a steer, so it fails this entry. An answer with the code
  ``no-answer`` or ``queued`` fails it too.
- :data:`NO_TASK_ENTRY` is ``completed`` when the transcript has no task entry
  other than the task of ``running:``. The harness reads the transcript after
  that task has ended.

The ``running:`` ask must do its work in its own turn and for much longer than
one read and one request take. A task of a card that the ask files is a second
task entry, and the harness waits for no card of this use.

If the task of ``running:`` ends before the click arrives, the click opens a
turn. That is the right result for that order, and it is not the subject of
the case. The harness reads the order from the transcript
(:func:`ended_before_click`), stops the task that the click opened, and
records the run as infrastructure. The same holds for an answer of
``no-answer`` or ``queued`` in that order. A click that opened a task while
the first task had not ended is graded: both entries are ``error``.

A report of an alert run
------------------------

An optional ``incident_source: a2a-alert`` (:data:`ALERT_SOURCE`, its one
value) plants the report as the post of an alert route's run. The harness
sends the mark of the plant route (``inject_transport.PLANT_ALERT_RUN_FIELD``),
and the gateway relays the report with that incident source to a turn that
the click opens. A door from before the mark plants the report without it;
the harness reads the door's answer and ends such a run as infrastructure.
The field goes with a click with no task running and with a click while a
task runs; a click while a task runs opens no turn, so there the mark shows
on the entry of the plant alone.

Each use records ``planted_report.PLANTED_ENTRY`` for the plant, with its
``incident_source`` when the case gave one. The directive runs on the inject
transport only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from kube_agents_bench import inject_transport, planted_report, pushed_report

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "ALERT_SOURCE",
    "DIRECTIVE",
    "FILLER_PLANTS",
    "METADATA_KEY",
    "NO_TASK_ENTRY",
    "REFUSED_ENTRY",
    "REFUSED_NOTICE",
    "ROW_SOURCE",
    "STEER_ACKS",
    "Click",
    "ended_before_click",
    "filler_reports",
    "is_option_click",
    "merge",
    "no_task_entry",
    "parse",
    "planted_entry",
    "planted_message_id",
    "refused_entry",
]

#: The first line of an option-click prompt. The ``key: value`` lines under it
#: are its fields, each on one line. A blank line is skipped. Any other line
#: is an authoring error.
DIRECTIVE = "[bench:click-on-planted-report]"
_FIELDS = ("report", "click", "running", "confirm", "incident_source", "opening")
_REQUIRED_FIELDS = ("report", "click")
#: The fields that do not go with ``opening:``. ``running:`` is another use.
#: The use of ``opening:`` sends no ``confirm:``. A mark of ``incident_source:``
#: is on the kept copy of the plant, which the gateway forgets in this use.
_NOT_WITH_OPENING = ("running", "confirm", "incident_source")
#: The source of the row that the harness stores for a click with ``opening:``:
#: the kanban notifier's name for the report of a triage card
#: (``IncidentSourceKanbanTriage`` in ``a2a/lib/cardsource.go``), the one
#: source whose report an ``apply`` acts on. A test holds this text to the Go
#: source.
ROW_SOURCE = "kanban-triage"
#: How many more reports the harness plants behind the report of a click with
#: ``opening:``, so that the gateway forgets its kept copy of that report: the
#: bound of the reports that the gateway keeps for a conversation
#: (``pushedReportsPerConversation`` in ``a2a/gateway/reports.go``). A test
#: holds this number to the Go source. With a bound above this number the
#: gateway still keeps the first report, the click carries it with no incident
#: source, and the bridge refuses the ``apply``.
FILLER_PLANTS = 8
#: The text of each of those reports, with its number. It names no workload
#: and offers no fix. No turn names the root of such a report, so no agent
#: reads it.
_FILLER_REPORT = "Filler report {number} of {count} of the bench harness. It reports no finding and offers no fix."
#: The one value of ``incident_source:``: the incident source of the post of an
#: alert route's run (``IncidentSourceAlert`` in ``a2a/lib/trigger_submit.go``).
#: A test holds this text to the Go source. The door takes no source word of a
#: caller: the harness sends the mark as a flag
#: (``inject_transport.PLANT_ALERT_RUN_FIELD``), and the gateway sets the word.
ALERT_SOURCE = "a2a-alert"
#: The key of the click turn's answer in the metadata of a run with ``confirm:``.
METADATA_KEY = "option_click"
#: The trajectory entries of a click while a task runs.
REFUSED_ENTRY = "harness_option_click_refused"
NO_TASK_ENTRY = "harness_option_click_no_task"
#: What the gateway posts when it refuses an option click while a task runs
#: (``noticeOptionClickWhileRunning`` in ``a2a/gateway/profiles.go``), after
#: its "not started" prefix. A test holds this text to the Go source.
REFUSED_NOTICE = "a task is still running here; click the option again once it has finished"
#: The gateway's acknowledgements of a steer (:data:`inject_transport.STEER_ACKS`,
#: held to the Go source).
STEER_ACKS = inject_transport.STEER_ACKS


@dataclass(frozen=True)
class Click:
    """The fields of an option-click prompt. ``confirm`` is one more message,
    sent after the agent's answer to the click; ``""`` sends none.
    ``incident_source`` is :data:`ALERT_SOURCE` for a report planted as the
    post of an alert route's run; ``""`` plants a report with no mark.
    ``opening`` is the first turn of a click that the stored row answers;
    ``""`` is one of the two other uses."""

    report: str
    click: str
    running: str = ""
    confirm: str = ""
    incident_source: str = ""
    opening: str = ""

    @property
    def alert_run(self) -> bool:
        """Whether the report is planted as the post of an alert route's run."""
        return self.incident_source == ALERT_SOURCE


def is_option_click(prompt: str) -> bool:
    """Whether the first line of ``prompt`` starts with :data:`DIRECTIVE`. A
    line with fields after the directive is one here too, so :func:`parse`
    refuses it and the text does not reach the agent."""
    return prompt.strip().partition("\n")[0].startswith(DIRECTIVE)


def parse(prompt: str) -> Click | None:
    """The click that ``prompt`` describes, or ``None`` for another prompt.

    Raises:
        ValueError: A field is missing, repeated or empty; a line is not a
            field; ``click`` is not a fixed option reply, which the door
            refuses; ``confirm`` stands beside ``running``, where the
            gateway refuses the click and no answer waits for a message;
            ``incident_source`` is not :data:`ALERT_SOURCE`; or ``opening``
            stands beside ``running``, ``confirm`` or ``incident_source``.
    """
    if not is_option_click(prompt):
        return None
    lines = prompt.strip().splitlines()
    if lines[0].strip() != DIRECTIVE:
        raise ValueError(f"{DIRECTIVE}: the directive must be alone on the first line")
    fields: dict[str, str] = {}
    for line in lines[1:]:
        line = line.strip()
        if not line:
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or key not in _FIELDS:
            raise ValueError(f"{DIRECTIVE}: {line!r} is not one of the fields {', '.join(_FIELDS)}")
        if key in fields:
            raise ValueError(f"{DIRECTIVE}: {key} is given twice")
        fields[key] = value.strip()
    if "report" in fields:
        # One line of the prompt holds the report, as in a pushed-report replay.
        fields["report"] = fields["report"].replace(pushed_report.REPORT_LINE_BREAK, "\n")
    missing = [key for key in _REQUIRED_FIELDS if key not in fields]
    if missing:
        raise ValueError(f"{DIRECTIVE}: missing {', '.join(missing)}")
    empty = [key for key, value in fields.items() if not value.strip()]
    if empty:
        raise ValueError(f"{DIRECTIVE}: {', '.join(empty)} is empty")
    if not inject_transport.is_option_reply(fields["click"]):
        raise ValueError(
            f"{DIRECTIVE}: click must be a fixed option reply, 'apply' or 'apply Option <letter>', "
            f"not {fields['click']!r}; the door refuses a click with another text"
        )
    if "confirm" in fields and "running" in fields:
        raise ValueError(
            f"{DIRECTIVE}: confirm and running are both given; a click while a task runs is refused, "
            "so it has no answer to confirm"
        )
    if "incident_source" in fields and fields["incident_source"] != ALERT_SOURCE:
        raise ValueError(
            f"{DIRECTIVE}: incident_source must be {ALERT_SOURCE!r}, the one incident source that the "
            f"plant of the door can give a report, not {fields['incident_source']!r}"
        )
    beside_opening = [key for key in _NOT_WITH_OPENING if key in fields]
    if "opening" in fields and beside_opening:
        raise ValueError(
            f"{DIRECTIVE}: opening and {', '.join(beside_opening)} are both given; a click with opening is one "
            "click turn that the stored row answers, with no running ask, no confirm and no mark on the plant"
        )
    return Click(**fields)


def filler_reports() -> list[str]:
    """The :data:`FILLER_PLANTS` reports that the harness plants behind the
    report of a click with ``opening:``, in order."""
    return [_FILLER_REPORT.format(number=number, count=FILLER_PLANTS) for number in range(1, FILLER_PLANTS + 1)]


def merge(
    click: AgentResult,
    confirm: AgentResult,
    planted: dict[str, Any],
    confirm_step: dict[str, Any],
    *,
    confirm_wait_covered_session: bool = False,
) -> AgentResult:
    """One result for the click turn and the ``confirm`` turn, graded on the
    ``confirm`` turn's answer.

    The trajectory is the plant's entry, the click turn's, ``confirm_step``
    (``pushed_report.confirm_entry``), then the ``confirm`` turn's. The click
    turn's answer is kept in metadata under :data:`METADATA_KEY`. Errors,
    tokens and the no-worker-calls entries follow
    :func:`pushed_report.fold_turns`.
    """
    merged = pushed_report.fold_turns(
        click, confirm, [confirm_step], last_wait_covered_session=confirm_wait_covered_session
    )
    merged.trajectory.insert(0, planted)
    merged.metadata[METADATA_KEY] = {
        "click_final_message": str(click.metadata.get("final_message") or click.output),
        "click_task_id": click.metadata.get("task_id"),
    }
    return merged


def planted_message_id(entries: Any, root: str) -> str:
    """The ``messageId`` of the transcript entry of the report planted under
    ``root``, or ``""`` when ``entries`` shows none."""
    for entry in entries or []:
        if (
            isinstance(entry, Mapping)
            and entry.get(inject_transport.ENTRY_REPORT_FIELD) is True
            and entry.get(inject_transport.ENTRY_REPLY_TO_FIELD) == root
        ):
            return str(entry.get("messageId") or "")
    return ""


def planted_entry(
    transport: str, conversation: str, root: str, message_id: str, incident_source: str = ""
) -> dict[str, Any]:
    """``planted_report.PLANTED_ENTRY`` for the plant, with the id that the
    click names, and with ``incident_source`` when the case gave one."""
    args = {
        "transport": transport,
        "conversation": conversation,
        "root": root,
        "source": "planted",
        "message_id": message_id,
    }
    if incident_source:
        args["incident_source"] = incident_source
    return {"name": planted_report.PLANTED_ENTRY, "args": args, "status": "completed"}


def refused_entry(answer_entries: Iterable[Any], code: str, task_id: str) -> dict[str, Any]:
    """:data:`REFUSED_ENTRY` for the door's answer to the click: its refusal
    ``code``, its ``task_id`` and its entries."""
    texts = inject_transport.shown_texts(list(answer_entries))
    noticed = any(REFUSED_NOTICE in text for text in texts)
    steered = inject_transport.holds_steer_ack(texts)
    args = {"code": code or None, "task_id": task_id or None, "refusal_notice": noticed, "steer_acknowledged": steered}
    problems = []
    if task_id:
        problems.append(f"the click started task {task_id}")
    elif code != inject_transport.REFUSAL_NO_TASK:
        problems.append(f"the door answered with the code {code or 'none'!r}, not {inject_transport.REFUSAL_NO_TASK!r}")
    if not noticed:
        problems.append("the answer does not hold the refusal notice")
    if steered:
        problems.append("the answer holds the acknowledgement of a steer")
    if problems:
        return {"name": REFUSED_ENTRY, "args": args, "status": "error", "result": "; ".join(problems)}
    return {"name": REFUSED_ENTRY, "args": args, "status": "completed", "result": "refused with the notice, and no steer"}


def _task_seq(entries: Iterable[Any], kind: str, task_id: str) -> int | None:
    """The sequence of the first ``kind`` entry of ``task_id``, or ``None``."""
    for entry in entries:
        if (
            isinstance(entry, Mapping)
            and entry.get("kind") == kind
            and entry.get("taskId") == task_id
            and isinstance(entry.get("seq"), int)
        ):
            return entry["seq"]
    return None


def ended_before_click(entries: Any, first_task: str, click_task: str) -> bool:
    """Whether the transcript shows the end of ``first_task`` before the task
    that the click opened. That order is not the subject of the case."""
    entries = list(entries or [])
    ended = _task_seq(entries, inject_transport.ENTRY_TERMINAL, first_task)
    opened = _task_seq(entries, inject_transport.ENTRY_TASK, click_task)
    return ended is not None and (opened is None or ended < opened)


def no_task_entry(entries: Any, first_task: str) -> dict[str, Any]:
    """:data:`NO_TASK_ENTRY` for the transcript after ``first_task`` has
    ended: ``completed`` when no other task has an entry."""
    others = sorted(
        {
            str(entry["taskId"])
            for entry in entries or []
            if isinstance(entry, Mapping)
            and entry.get("kind") == inject_transport.ENTRY_TASK
            and entry.get("taskId")
            and entry.get("taskId") != first_task
        }
    )
    args = {"first_task": first_task, "other_tasks": others}
    if others:
        why = f"the transcript has a task entry for {', '.join(others)}"
        return {"name": NO_TASK_ENTRY, "args": args, "status": "error", "result": why}
    return {"name": NO_TASK_ENTRY, "args": args, "status": "completed", "result": "no task entry for the click"}
