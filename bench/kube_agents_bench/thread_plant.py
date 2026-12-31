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
"""A turn that opens in an inject thread under durably planted reports.

A prompt whose first line is :data:`DIRECTIVE` plants one or more reports
into a fresh inject thread (:func:`conversation_key`, the door's
``inject:thread/<id>`` form, ``inject_transport.INJECT_THREAD_KEY_PREFIX``)
through the inject door's plant route, each as a durable plant
(``inject_transport.PLANT_DURABLE_FIELD``) with the case's ``source:``
(``inject_transport.PLANT_SOURCE_FIELD``). The door stores a durable plant at
the thread's report address, so the next turn that opens in the thread
carries the thread's stored report, as a turn in a chat thread under a
stored report does.

The plants go in the order the ``report:`` lines are written, one request
each, and each waits for the door's answer before the next is sent. Each
plant writes the thread's one stored row in turn, through the gateway's own
store rule: which report the next turn carries, and which one an apply is
judged against, is the gateway's to decide, not the directive's. A case can
plant a report that offers no fix and then one with options, to grade that
rule.

Then the harness sends ``reply:`` as the opening turn of the thread, with no
``replyTo``: the turn names no report, so what it carries is the thread's
stored report alone, and on the session route it is a turn with no
``replyTo``. The harness follows that turn and waits for the cards of its
session, as for a click on a planted report, and the case's objectives grade
its answer.

Fields, each on one line (a report of several lines writes each line break
as ``\\n``):

- ``source:`` (required, once): the stored rows' source, one of
  :data:`SOURCES`, each one the door takes for a durable plant
  (``lib.IncidentApplySources`` in ``a2a/lib/incidentoffers.go``). A missing
  or unknown source is refused when the case is read.
- ``report:`` (required, one or more): a report to plant, in order.
- ``reply:`` (required, once): the opening turn.

The run writes :data:`planted_report.PLANTED_ENTRY` once for each plant, in
order, with its ``index``, root, ``durable: true`` and the case's source as
``report_source``, on a run that ends early too: each plant the door stored
keeps its entry. A case whose thread key would be longer than the door takes
(:data:`MAX_KEY_RUNES`) is refused before anything is sent. A door that
refuses a plant, or answers a durable plant without saying it stored it with
its source (a gateway from before the option), is infrastructure, and no
later plant or turn is sent. The directive runs on the inject transport only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from kube_agents_bench import inject_transport, planted_report, pushed_report

__all__ = [
    "DIRECTIVE",
    "MAX_KEY_RUNES",
    "SOURCES",
    "ThreadPlant",
    "conversation_key",
    "is_thread_plant",
    "parse",
    "planted_entry",
]

#: The first line of a thread-plant prompt. The ``key: value`` lines under it
#: are its fields. A blank line is skipped; any other line is an authoring
#: error.
DIRECTIVE = "[bench:reply-in-planted-thread]"
_FIELDS = ("source", "report", "reply")
_REQUIRED_FIELDS = ("source", "report", "reply")
#: The one field that may repeat: each line is one plant, in order.
_REPEATED_FIELD = "report"
#: The sources the directive offers, each one a durable plant takes
#: (``lib.IncidentApplySources`` in ``a2a/lib/incidentoffers.go``). A test
#: holds each to the Go source.
SOURCES = ("kanban-triage",)
#: The longest conversation key the inject door takes, in runes, counted with
#: its ``inject:`` prefix (``injectMaxKeyRunes`` in ``a2a/gateway/inject.go``).
#: The thread form's ``thread/`` takes 7 of them. A test holds it to the Go
#: source.
MAX_KEY_RUNES = 128


@dataclass(frozen=True)
class ThreadPlant:
    """The fields of a thread-plant prompt: the stored rows' ``source``, the
    ``reports`` to plant in order, and the opening turn ``reply``."""

    source: str
    reports: tuple[str, ...]
    reply: str


def is_thread_plant(prompt: str) -> bool:
    """Whether the first line of ``prompt`` starts with :data:`DIRECTIVE`. A
    line with fields after the directive is one here too, so :func:`parse`
    refuses it and the text does not reach the agent."""
    return prompt.strip().partition("\n")[0].startswith(DIRECTIVE)


def parse(prompt: str) -> ThreadPlant | None:
    """The case ``prompt`` describes, or ``None`` for another prompt.

    Raises:
        ValueError: The directive is not alone on its line; a line is not a
            field; a field other than ``report`` is repeated; a field is
            missing or empty; or ``source`` is not one of :data:`SOURCES`.
    """
    if not is_thread_plant(prompt):
        return None
    lines = prompt.strip().splitlines()
    if lines[0].strip() != DIRECTIVE:
        raise ValueError(f"{DIRECTIVE}: the directive must be alone on the first line")
    fields: dict[str, str] = {}
    reports: list[str] = []
    for line in lines[1:]:
        line = line.strip()
        if not line:
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or key not in _FIELDS:
            raise ValueError(f"{DIRECTIVE}: {line!r} is not one of the fields {', '.join(_FIELDS)}")
        if not value.strip():
            raise ValueError(f"{DIRECTIVE}: {key} is empty")
        if key == _REPEATED_FIELD:
            # One line of the prompt holds one report, as in a pushed-report replay.
            reports.append(value.strip().replace(pushed_report.REPORT_LINE_BREAK, "\n"))
            continue
        if key in fields:
            raise ValueError(f"{DIRECTIVE}: {key} is given twice")
        fields[key] = value.strip()
    missing = [k for k in _REQUIRED_FIELDS if k not in fields and not (k == _REPEATED_FIELD and reports)]
    if missing:
        raise ValueError(f"{DIRECTIVE}: missing {', '.join(missing)}")
    if fields["source"] not in SOURCES:
        raise ValueError(
            f"{DIRECTIVE}: source must be one of {', '.join(SOURCES)}, the sources the door stores a durable "
            f"plant under, not {fields['source']!r}"
        )
    return ThreadPlant(source=fields["source"], reports=tuple(reports), reply=fields["reply"])


def conversation_key(run_id: str, case_id: str, repetition: str) -> str:
    """The inject thread of one case's repetition in one run: the door's thread
    form (``inject_transport.INJECT_THREAD_KEY_PREFIX``) around the run's
    usual conversation key.

    Raises:
        ValueError: The key is longer than :data:`MAX_KEY_RUNES`, which the
            door would refuse: the case id (or repetition) is too long for
            this directive.
    """
    key = inject_transport.INJECT_THREAD_KEY_PREFIX + inject_transport.conversation_key(run_id, case_id, repetition)
    if len(key) > MAX_KEY_RUNES:
        raise ValueError(
            f"{DIRECTIVE}: the thread's conversation key {key!r} is {len(key)} runes, over the inject door's "
            f"{MAX_KEY_RUNES}; shorten the case id {case_id!r} by at least {len(key) - MAX_KEY_RUNES}"
        )
    return key


def planted_entry(transport: str, conversation: str, root: str, index: int, source: str) -> dict[str, Any]:
    """:data:`planted_report.PLANTED_ENTRY` for the plant at ``index`` (from
    0, in the order of the ``report:`` lines)."""
    return {
        "name": planted_report.PLANTED_ENTRY,
        "args": {
            "transport": transport,
            "conversation": conversation,
            "root": root,
            "source": "planted",
            "index": index,
            "durable": True,
            "report_source": source,
        },
        "status": "completed",
    }
