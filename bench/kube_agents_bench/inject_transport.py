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

"""The inject transport behind ``AGENT_TRANSPORT=inject``.

The harness hands a case's prompt to the agent the way a customer hands it a
chat message under ``spec.mode: next``: one ``POST /inject`` on the A2A
gateway's inject side door, which enters ``handleInbound`` like a message from
any other backend -- routing, the session record, ``startTask``, the bus, and
the relay posting the reply back into the conversation. What the harness
grades is what the conversation received, which is the point: if a customer
would not see it, a verifier should not depend on it. The one thing read
past the conversation is the task's tool-call trace, which the relay keeps
off the chat by design and the read route's probe carries instead
(:data:`EVENT_ENTRY_ACTIVITY`), so a ``tool_called`` check grades the same
run on either transport.

This module is the door half: the three HTTP calls (submit; the read that
polls the transcript and, with ``probe=1``, the gateway's own record; and the
cancel), the fold of a conversation's transcript, the classification of how a
task ended, and one submit-and-await exchange. Environment, port-forwards,
retry classes and the mapping onto ``AgentResult`` stay in
:mod:`kube_agents_bench.harness`, which is the only importer.

The wait is written as "await the terminal of task id X" rather than "await
the task I submitted" (the A2A owner's instruction on #1661): when
agent-initiated delegation becomes a child task on the bus, the parent's
events will name the child's id and the same call awaits that instead. The
kanban poll that stands in for child tasks today is NOT here -- it lives in
the case runner, so it can be deleted without touching this module.

The gateway's inject door is dev and eval only. Every request carries the
bearer token the operator mints into a Secret beside the door, which the
harness reads the way the presubmit reads the agent's own API key; see
``a2a/gateway/inject.go`` and the test-backend section of
``docs/designs/spec-chatops-gateway.md``.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from collections.abc import Callable, Mapping
from typing import Any

__all__ = [
    "ANSWERED_WITHOUT_TASK_ENTRY",
    "OUTCOME_ANSWERED_WITHOUT_TASK",
    "answered_without_task_entry",
    "CANCEL_SUFFIX",
    "DEFAULT_AUTHOR",
    "ENTRY_EDIT",
    "INJECT_MATCHED_NOTE",
    "ENTRY_POST",
    "ENTRY_TASK",
    "ENTRY_TERMINAL",
    "ENTRY_CARDS_FIELD",
    "EVENT_ENTRY_ACTIVITY",
    "EVENT_ENTRY_EDIT",
    "EVENT_ENTRY_POST",
    "EVENT_ENTRY_STATUS",
    "EVENT_ENTRY_TASK",
    "ROUTE_ENTRY",
    "GRACE_MARGIN_SECONDS",
    "INFRASTRUCTURE_REASONS",
    "INTENTS",
    "INTENT_CONFIRM",
    "MEMORY_RESET_PATH",
    "MEMORY_SCOPE_FIELD",
    "MEMORY_SCOPE_HEX_LEN",
    "MEMORY_SCOPE_PREFIX",
    "OFFER_ID_FIELD",
    "OUTCOME_DEADLINE",
    "OUTCOME_NEVER_STARTED",
    "OUTCOME_NOT_ACCEPTED",
    "OUTCOME_PARKED",
    "OUTCOME_QUEUED",
    "OUTCOME_STREAM_TERMINAL",
    "OUTCOME_TERMINAL",
    "OUTCOME_UNCLASSIFIED",
    "PERSONA_REASONS",
    "PROBES_PER_POLL",
    "PROBE_BOUND_SECONDS",
    "PROBE_PARAM",
    "QUEUED_START_WAIT_SECONDS",
    "REASON_CANCELED_BEFORE_START",
    "REASON_PREFIX",
    "REFUSAL_NO_ANSWER",
    "REFUSAL_NO_CANCEL",
    "REFUSAL_NO_TASK",
    "REFUSAL_PUBLISH_FAILED",
    "REFUSAL_QUEUED",
    "REFUSAL_UNVERIFIED_AUTHOR",
    "RETRYABLE_STATUSES",
    "STATE_COMPLETED",
    "STATE_SUBMITTED",
    "STATE_WORKING",
    "TERMINAL_SOURCE_EXECUTOR",
    "TERMINAL_SOURCE_GATEWAY",
    "TERMINAL_SOURCE_NEVER_STARTED",
    "TERMINAL_SOURCE_SUPERVISOR",
    "TERMINAL_STATES",
    "BudgetBelowFloor",
    "Exchange",
    "Fold",
    "InjectTask",
    "InjectUnavailable",
    "Probe",
    "budget_floor",
    "check_budget",
    "conversation_key",
    "is_option_reply",
    "message_id",
    "parse_reason",
    "refusal_detail",
    "reset_inject_memory",
    "shows_a_run",
    "CONFIRM_ANSWERS",
    "STEER_ACKS",
    "distinct",
    "holds_steer_ack",
    "is_gateway_answer",
    "settled_lines",
    "shown_texts",
]

_log = logging.getLogger("kube_agents_bench.inject_transport")

# The gateway's three endpoints (``a2a/gateway/inject.go``).
INJECT_PATH = "/inject"
CONVERSATIONS_PATH = "/conversations/"
CANCEL_SUFFIX = "/cancel"
# Dev/eval-only memory reset route on the inject door (POST /memory/reset):
# clears personal conversational memory for an eval author (optionally scoped
# by MEMORY_SCOPE_FIELD) after a multi-conversation eval repetition finishes.
MEMORY_RESET_PATH = "/memory/reset"
MEMORY_SCOPE_FIELD = "memoryScope"
MEMORY_RESET_AUTHOR_FIELD = "author"
MEMORY_RESET_TIMEOUT_SECONDS = 15.0
MEMORY_SCOPE_PREFIX = "mc-"
MEMORY_SCOPE_HEX_LEN = 12
# The eval-only route's plant: POST ``CONVERSATIONS_PATH + <key> + PLANT_REPORT_SUFFIX``
# with ``{"text": ...}`` posts a report into the conversation the way the notify
# route posts a scheduled report, keeps it under a root task id the gateway
# mints, and answers with that ``root`` (:mod:`planted_report`). A door without
# the eval route answers the path as unknown.
PLANT_REPORT_SUFFIX = "/plant-report"
# The plant's optional mark (``plantReportRequest.AlertRun`` in
# ``a2a/gateway/inject_plant.go``): with ``{PLANT_ALERT_RUN_FIELD: true}`` beside
# the text, the door plants the report as the post of an alert route's run, and
# its answer has the same field. A door from before the mark drops the key and
# answers without it, so the answer says if the plant has the mark.
PLANT_ALERT_RUN_FIELD = "alertRun"

# The bearer credential the door requires on every request. There is no
# unauthenticated mode: the gateway refuses to arm the door without a token,
# because the NetworkPolicy in front of it does not govern the port-forward
# this transport arrives through.
AUTHORIZATION_HEADER = "Authorization"
BEARER_PREFIX = "Bearer "

# Where the token comes from, named in the refusal a wrong one produces. The
# operator renders it into a Secret beside the door, and the harness reads it
# the way the presubmit reads the agent's own API key out of
# platform-agent-secrets.
DEFAULT_TOKEN_SECRET_HINT = "<agent>-a2a-inject Secret's `token` key"

# The author the operator's rendered principal map admits (``a2aInjectAuthor``
# in the operator's A2A manifests). An author with no entry in the map is
# dropped at verification, so this is not cosmetic.
DEFAULT_AUTHOR = "devops-bench"

# How a run, a case and a repetition are joined into the conversation key and
# the backend message id: ``<run>/<case>/<rep>``. The run id is minted fresh
# per invocation and never pinned from the environment (the api path's
# ``AGENT_CONVERSATION_ID`` is not honoured here), so the key is fresh per
# case and repetition -- the gateway keeps a session record per conversation,
# and a shared key would have each task inherit the previous one's context or
# land as a steer on it -- and the message id is unique per invocation, which
# is what makes it a safe dedupe key at the door: a retry of the same POST
# carries the same id and is answered with the same task, while a pinned id
# would have the door answer a rerun with a previous invocation's task and
# its terminal. The gateway prefixes the key with ``inject:``.
KEY_SEPARATOR = "/"

# Appended to the backend message id of a cancel, so the ingress log shows
# which submission the cancel belongs to and still tells the two apart.
CANCEL_MESSAGE_ID_SUFFIX = "-cancel"
# The same for the cancel that takes a queued turn out of the session-cap
# line (InjectTask.leave_line), so the door's dedupe never answers a later
# cancel naming a task with it.
LEAVE_LINE_MESSAGE_ID_SUFFIX = "-leave-line"

# The submit body's ``intent`` (``injectRequest.Intent``): absent for a typed
# message, or ``confirm``, which submits the turn as a confirmed change (the
# task's ``changeRequested``). A door not armed for it (A2A_INJECT_CONFIRM)
# answers 400; the gateway refuses every other value, and so does this side.
INTENT_FIELD = "intent"
# The POST body's optional replyTo (``injectRequest.ReplyTo`` in
# ``a2a/gateway/inject.go``): the task a relayed report on the conversation
# was on, when the turn answers that report. The gateway attaches the report it
# kept under that root in this conversation to the turn; an inject
# conversation is not thread-keyed, so a turn without it carries none.
REPLY_TO_FIELD = "replyTo"
INTENT_CONFIRM = "confirm"
INTENTS = frozenset({INTENT_CONFIRM})
# The POST body's optional offerId (``injectRequest.OfferID`` in
# ``a2a/gateway/inject.go``, added by #10451): the conversation's live confirm
# offer, which the read route's probe reports under the same key
# (``probeReport.OfferID``), so
# a confirm names the change the agent offered (#4429). The door answers 400
# when it comes without the ``confirm`` intent or is not shaped as an id the
# gateway mints, and this side refuses the first before sending.
OFFER_ID_FIELD = "offerId"
# The POST body's optional clicked (``injectRequest.Clicked`` in
# ``a2a/gateway/inject.go``): the ``messageId`` of a report that the plant
# route planted on the conversation. The door then delivers the turn as a
# click on that report, and it sets the root of the report as the turn's
# replyTo. The door answers 400 when the field comes with a replyTo, an
# intent, a profile or parameters, or with a text that is not a fixed option
# reply. This side refuses each of them first (``InjectTask``).
CLICKED_FIELD = "clicked"
# The fixed option replies, as the gateway matches them (``optionReplyRE`` in
# ``a2a/lib/chattext/optionreply.go``): ``apply``, or ``apply Option <letter>``.
# The whole text must match.
OPTION_REPLY = re.compile(r"apply(?: Option [A-Z])?")


# Transcript entry kinds, as the gateway spells them.
ENTRY_POST = "post"
ENTRY_EDIT = "edit"
ENTRY_TASK = "task"
ENTRY_TERMINAL = "terminal"
# The chat message a post was laid out with (kube-agents.chat/v1), recorded by
# the door just ahead of the text posts it falls back to, with that text whole
# (``gateway/inject.go``, InjectEntryChat). Not a message: kept apart
# (`Fold.chats`) and never read into the deliverable.
ENTRY_CHAT = "chat"
ENTRY_CHAT_FIELD = "chat"
# On a chat entry that lays out a chain's final answer: the chain root's task
# id, the task the caller submitted (InjectEntry.AnswerTo). A question, a
# notice or an earlier turn's answer carries none.
ENTRY_ANSWER_TO_FIELD = "answerTo"
# A post or edit the door marks `report`: a relayed report (a kanban card's,
# delivered over the inject notify route), not the turn's reply. It is kept
# apart (`Fold.reports`) and never read into the deliverable, so a card report
# landing between one task's marker and the next is not graded as the answer.
ENTRY_REPORT_FIELD = "report"
ENTRY_REPLY_TO_FIELD = "replyTo"
# On a terminal entry: the chain's turn handed the ask to kanban cards
# (InjectEntry.Cards), so its own posts are the hand-off acknowledgement and a
# card's report is the answer. A door older than the field sets none.
ENTRY_CARDS_FIELD = "cards"
#: A post entry's mark that it continues the message posted just before it:
#: a chunk after the first of one long message (gateway InjectEntry.Continues,
#: #9076).
ENTRY_CONTINUES_FIELD = "continues"

# Trajectory entry names this transport records. The relay never posts
# `activity` artifacts to a conversation (they are debug and audit views), so
# the conversation itself shows no tool calls. What the fold records from it
# is what the agent said and the task's lifecycle: every executor state the
# read route showed (submitted, working) and the terminal, each as an entry
# named ``a2a.status-update`` with ``args.state`` and ``args.final``, the name
# and shape of the bus's own status-update events, so a transport that read
# the bus directly would record the same. ``scoring.py`` reads a final one as
# the record's liveness signal in place of a token count and duplicates the
# literal (importing this module would drag the transport into the scorer);
# ``test_scoring.py`` asserts the two agree, so change it in both files or in
# neither.
EVENT_ENTRY_POST = "inject.post"
EVENT_ENTRY_EDIT = "inject.edit"
EVENT_ENTRY_TASK = "inject.task"
EVENT_ENTRY_STATUS = "a2a.status-update"
# The ``status`` field of every trajectory entry this transport writes.
ENTRY_STATUS_DONE = "completed"

# The tool calls come from the read route instead. The executor publishes
# the persona's tool calls as the task's ``activity`` artifact (one data
# part per invocation: ``tool``, ``input``, ``callId``, ``status``,
# ``errorType``, ``durationMs``, ``at``; ``docs/designs/spec-a2a-payloads.md``),
# and the door's probe carries the trace beside the record (``activity``,
# the parts in stream order, present as ``[]`` when the run called nothing
# and absent on a door that cannot show it; ``activityDropped`` counting the
# oldest entries its cap cut). The fold maps each part to a trajectory entry
# in the api transport's shape, ``{"name": tool, "args": input, "result":
# None, "status": ...}`` (``ToolCall.to_dict``), so ``tool_called`` grades
# it with no change; hermes's ``tool_call`` wrapper arrives as one part
# whose ``input.calls[]`` names the tools it invoked (while its input fits
# the executor's cap: :data:`ACTIVITY_INPUT_TRUNCATED_KEY`), which is the
# shape the verifier already unwraps on the api path, so it is kept as one
# entry rather than split. A part's ``callId``, when it is a non-empty
# string, goes on its entry as ``call_id`` (:data:`ENTRY_CALL_ID_FIELD`),
# beside ``args`` and never in it, so a ``tool_called`` argument pattern
# reads the same input either way; it names the call for a reader joining
# the trajectory to other records of the same call, such as the worker
# adapter's log of a refused tool call. Whenever the probe body carried
# the key at all, even
# empty, the fold also writes one marker entry named ``a2a.activity`` with
# ``args.calls`` (entries written) and ``args.dropped`` (calls the door or
# the executor counted and did not carry). The marker states the DOOR's
# capability -- this record could have shown a tool call -- apart from
# whether the persona made one, and it is the presence of the marker, not
# of a call, that retires the scorer's not-applicable rule for checks that
# read the router's calls and not their results (``scoring._inject_blind``); the
# scorer duplicates the literal like the status entry's, and
# ``test_scoring.py`` asserts the two agree.
EVENT_ENTRY_ACTIVITY = "a2a.activity"
# The probe body's three keys for the trace (``probeReport`` in
# ``a2a/gateway/inject.go``).
PROBE_ACTIVITY_KEY = "activity"
PROBE_ACTIVITY_DROPPED_KEY = "activityDropped"
PROBE_PROGRESS_KEY = "progress"
# What the chain's turns cost, which the door sends only on a read that asks
# for it (``usage=chain``), since summing a delegation chain reads one stream
# per link (``ConversationState``): ``usage`` is the ``usage`` artifact summed
# over the front door's own turns, the root and every wake that continued its
# chain; ``childUsage`` the same over the chain's child tasks, the addressees
# the front door delegated to (the platform router that files the cards);
# each absent when none of its turns published usage, and both on a door
# older than the fields. ``usagePartial`` says a link's stream could not be
# read, so the sums are short of it. Each executor publishes a turn's usage
# before its terminal, so the harness asks after the terminal
# (:meth:`InjectTask._read_usage`), and once more while the answer is
# partial (:data:`USAGE_READ_ATTEMPTS`). Hermes reports the prompt whole,
# cached reads included, with no split, so the harness maps ``inputTokens``
# and ``outputTokens`` alone.
USAGE_PARAM = "usage"
USAGE_CHAIN = "chain"
PROBE_USAGE_KEY = "usage"
PROBE_CHILD_USAGE_KEY = "childUsage"
PROBE_USAGE_PARTIAL_KEY = "usagePartial"
# Whom the chain delegated to, each child's addressee once in order: a
# profile's name or platform. The door sends it on every read, ``[]`` when
# nothing was delegated and ``null`` for a task it could not find; a door
# older than the field omits the key, which reads as ``None`` here, "can't
# say", never as "delegated nothing" (``delegated_to`` errors on it).
PROBE_CHILD_ADDRESSEES_KEY = "childAddressees"
# The install's front door (``"session"`` or ``"platform"``) and the session
# pod that ran the read's task: its name, ``""`` for none, ``null`` when the
# read had no task, absent on a door older than the fields (#7653). A
# warm-pool pod carries no session-key annotation, so this is how the harness
# names the pod that ran a turn.
PROBE_ROUTE_KEY = "route"
PROBE_SESSION_POD_KEY = "sessionPod"
# The read route's live confirm offer (``probeReport.OfferID``, #10451): absent when
# the conversation has none, or its newest was used or has expired.
PROBE_OFFER_ID_KEY = OFFER_ID_FIELD
ROUTE_PLATFORM = "platform"
ROUTE_SESSION = "session"
#: The trajectory entry the harness writes for a turn whose door reported its
#: front door: ``args.route`` is what the door said. devops-bench keeps no
#: metadata block, so this is how the scorer learns the route a record ran on,
#: for a case that declares ``requires_route`` (``cases.REQUIRES_ROUTE_KEY``,
#: #7741). A door that reports no route writes none.
ROUTE_ENTRY = "harness_door_route"
#: The trajectory entry the harness writes for a follow-up message the
#: gateway answered without starting a task with one of its known answers
#: (:func:`is_gateway_answer`): a typed confirm's outcome line or refusal.
#: ``result.note`` is what the gateway said, which is also the turn's answer.
ANSWERED_WITHOUT_TASK_ENTRY = "harness_answered_without_task"
#: The ``outcome`` of a follow-up the gateway answered without a task
#: (:data:`ANSWERED_WITHOUT_TASK_ENTRY`): it ran no task, so it has no
#: terminal state and no session pod.
OUTCOME_ANSWERED_WITHOUT_TASK = "answered-without-task"
# How many child tasks the chain minted, every delegation counted, so two to
# platform read 2 where ``childAddressees`` names platform once. Sent on every
# read like the addressees: ``0`` when nothing was delegated, ``null`` for a
# task the door could not find, and absent on an older door, which reads as
# ``None``, "can't say", never as zero (``delegated_to`` errors on it).
PROBE_CHILD_COUNT_KEY = "childCount"
# Each child task the chain delegated, as the door read its stream: only on a
# read that asks for the chain (``usage=chain``, :meth:`InjectTask._read_usage`),
# ``[]`` when nothing was delegated, absent on every other read and on a door
# older than the field (#8119). It says what each child returned, not what the
# room was shown; the harness folds a child's text into what it grades only
# where the room was shown it (``harness._session_child_sections``).
PROBE_CHILDREN_KEY = "children"
USAGE_READ_ATTEMPTS = 2
# How the usage read went, on ``Fold.usage_read``, so a result with null
# buckets can say why (``tokens_note`` on the harness's result): no read was made (the
# exchange had no terminal from an executor); the read was skipped, the deadline
# having passed; the read raised; the door's answer did not cover the task;
# the door answered. ``USAGE_READ_CANCEL_UNCONFIRMED`` is the harness's: a
# graded timeout whose cancel settle reached no terminal, so no read followed.
USAGE_READ_NOT_MADE = "not-made"
USAGE_READ_SKIPPED = "skipped"
USAGE_READ_FAILED = "failed"
USAGE_READ_UNANSWERED = "unanswered"
USAGE_READ_ANSWERED = "answered"
USAGE_READ_CANCEL_UNCONFIRMED = "cancel-unconfirmed"
USAGE_INPUT_KEY = "inputTokens"
USAGE_OUTPUT_KEY = "outputTokens"
# How many web searches the worker counted for the turns a usage sums
# (``Usage.WebSearches`` in ``a2a/lib/payload.go``): above zero, and absent
# when the worker counted none or is older than the field. Read apart from
# the token counts (:func:`_web_searches`), so their buckets stay two.
USAGE_WEB_SEARCHES_KEY = "webSearches"
# The keys of one activity part, as the executors publish them, and the two
# status words with a meaning here: the api shape's default for a call the
# part gives no status for (``ToolCall.status`` before a result is folded
# in), and the bridge's one-entry stand-in for calls past its per-task
# budget, which is a count and not a call.
ACTIVITY_TOOL_KEY = "tool"
ACTIVITY_INPUT_KEY = "input"
ACTIVITY_STATUS_KEY = "status"
ACTIVITY_DROPPED_KEY = "dropped"
ACTIVITY_CALL_ID_KEY = "callId"
# The trajectory entry's field for the part's ``callId`` (above).
ENTRY_CALL_ID_FIELD = "call_id"
# The trajectory entry's field naming where a router call came from, written
# only on a part the hermes bridge labelled with the router's session
# (:data:`ACTIVITY_WORKER_KEY`): ``hermes-bridge``. A part with no label is
# the worker adapter's, a session or profile pod's, whose harness spells
# tools its own way; the verifier reads such a call under either harness's
# names (``session_tools``). The hermes bridge's cli executor leaves its
# parts unlabelled too; the api executor, its default, labels every part.
# ``session_tools`` duplicates the literals for the verifier and the scorer.
ENTRY_ORIGIN_FIELD = "origin"
ORIGIN_HERMES_BRIDGE = "hermes-bridge"
# The trajectory entry's mark, ``true``, for a call that arrived with no
# ``input`` and took none from the session pod's capture
# (:meth:`Fold.fill_inputs`). Its ``args`` are then ``{}`` because the
# executor sent none, not because the call had none: the core-agent
# executor publishes ``{tool, title, callId}`` and no input at all. An
# ``arguments`` pattern over such a call reads nothing, so a check on it
# would fail a call that matched or pass a ``none`` safeguard over one;
# the scorer sets those checks aside instead (``scoring._inject_lane_view``,
# which duplicates the name). A hermes call with no arguments also arrives
# without the key (its bridge omits an empty input), so the mark names the
# call rather than the record, and the scorer reads it per tool.
ENTRY_INPUT_ABSENT_FIELD = "input_absent"
ACTIVITY_STATUS_CALLED = "called"
ACTIVITY_STATUS_TRUNCATED = "truncated"
# The bridge caps one call's ``input`` and replaces an input over the cap
# wholesale with ``{"truncated": true, "bytes": N, "head": "..."}``. Such
# an entry is still a call to its tool, and is written as one; but a
# ``tool_call`` wrapper capped that way has lost its ``input.calls[]``, so
# the verifier cannot unwrap the tools it invoked, and a ``tool_called``
# naming one of them would fail on this transport where the api path
# passes. The bridge caps a wrapper per nested call first (the large
# ``arguments`` objects become stand-ins, then every one does, the names
# staying), and a wrapper that still does not fit, or whose ``calls`` holds
# an element that is not an object, is replaced whole. The marker counts
# these, and the scorer reads the count as a loss (below).
# The stand-in is recognised by its whole shape -- exactly these three
# keys with the flag true -- not by the flag alone, because the input is
# the persona's own arguments and a tool whose schema carries a boolean
# ``truncated`` would otherwise set the record aside on the run that used it.
ACTIVITY_INPUT_TRUNCATED_KEY = "truncated"
ACTIVITY_INPUT_TRUNCATED_KEYS = frozenset({ACTIVITY_INPUT_TRUNCATED_KEY, "bytes", "head"})
# The bridge labels each part with the session that made the call
# (``workerLabelLocked`` in ``a2a/hermes-bridge/activity_thinking.go``),
# under its ``api`` executor: its own session, the router's, as
# ``platform``, and a card worker's as ``card:<id> (<title>)`` or
# ``worker:<session>``. A worker's call is not the router's; folded in here
# untagged it would read as one, so a router-scoped ``tool_called`` on
# ``kanban_complete`` would fire on the worker closing its own card. Such a
# part is left out: the worker's calls reach the trajectory tagged with
# their agent from the session store (``worker_trajectory``) when the
# delegation wait found the cards, where the scorer grades the worker-scoped
# checks (and sets them aside on a record without them). The skip names the worker
# prefixes rather than the router's label, so a label this side does not
# know stays the router's and shows in the record instead of emptying it.
# A part with no label (a bridge older than the field, or the cli
# executor) is the router's; a label that is not a string is malformed.
ACTIVITY_WORKER_KEY = "worker"
ACTIVITY_WORKER_PREFIXES = ("card:", "worker:")
# The marker's argument names: the two it always carries, and three
# present only when non-zero -- parts or counts that could not be read,
# calls whose input the executor replaced with its truncation stand-in, and
# a trace that is stale: the read that ended the wait (the relay's terminal
# in its entries) carried no trace the fold could adopt, because its probe
# errored or omitted the key, so the trace is the previous read's and a
# call made in the window between could be missing. The last four are the
# LOSS arguments: each says the trajectory may not carry every call the
# persona made, so a ``tool_called`` graded over it could miss a call that
# happened. The scorer treats a marker with any of them non-zero as no
# marker for that purpose -- the check is set aside as not applicable
# rather than graded over a trace that lost calls -- and duplicates the
# names (``scoring.INJECT_ACTIVITY_LOSS_ARGS``); ``test_scoring.py``
# asserts the two agree. A count the body carries but this side cannot
# read (a string, an object, NaN, a negative) is itself a loss and lands on
# ``malformed`` rather than reading as zero, since zero is the value that
# vouches for the trace.
ACTIVITY_CALLS_ARG = "calls"
ACTIVITY_DROPPED_ARG = "dropped"
ACTIVITY_MALFORMED_ARG = "malformed"
ACTIVITY_INPUT_TRUNCATED_ARG = "input_truncated"
ACTIVITY_STALE_ARG = "stale"
# How many entries carry :data:`ENTRY_INPUT_ABSENT_FIELD`, present only when
# non-zero. Not a loss: the trace holds every call, and only checks that
# read a call's arguments lose anything, per call (the field above).
ACTIVITY_INPUT_ABSENT_ARG = "input_absent"
ACTIVITY_LOSS_ARGS = (
    ACTIVITY_DROPPED_ARG,
    ACTIVITY_MALFORMED_ARG,
    ACTIVITY_INPUT_TRUNCATED_ARG,
    ACTIVITY_STALE_ARG,
)

STATE_SUBMITTED = "submitted"
STATE_WORKING = "working"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_CANCELED = "canceled"
STATE_REJECTED = "rejected"
TERMINAL_STATES = frozenset({STATE_COMPLETED, STATE_FAILED, STATE_CANCELED, STATE_REJECTED})


def shows_a_run(state: str | None, final: bool) -> bool:
    """Whether one status event is an executor's evidence that a model ran.

    A final event, or ``working``, and nothing else. ``submitted`` is the
    bridge queueing the task; ``input-required`` and ``auth-required`` with
    no ``working`` before them are an executor parking it. :attr:`Fold.started`
    and the scorer's liveness rung (``scoring._a2a_run_evidence``, which
    re-declares the two literals rather than importing them) are both this
    rule, so the harness never grades a deadline fold the rung would then
    refuse as not a run.
    """
    return final is True or state == STATE_WORKING


# Who declared a terminal (``TerminalSource`` in a2a/gateway/adapter.go).
# Only the first is the agent's own outcome. A gateway-declared one is a task
# the gateway could not put on the bus; a supervisor one is the gateway's word
# about an executor that died or never ran, which the read route's fold reads
# off the subject the terminal arrived on; a never-started one is the
# gateway's never-started heal, a task that reached the bus and that no
# executor ever touched. None of the three is an answer, and grading any of
# them scores an install fault against the agent.
TERMINAL_SOURCE_EXECUTOR = "executor"
TERMINAL_SOURCE_GATEWAY = "gateway"
TERMINAL_SOURCE_SUPERVISOR = "supervisor"
TERMINAL_SOURCE_NEVER_STARTED = "gateway-never-started"

# How an executor says why a task ended: the terminal status event's message,
# written ``reason: <token>[ - detail]`` by the bridge (a2a/hermes-bridge) and
# the worker adapter (a2a/worker-adapter). The gateway passes it through
# verbatim on the terminal entry (``reason``); this side strips the prefix
# and takes the token up to the next space. No prefix means no token, and an
# unknown token is graded like any other failure -- the persona's.
REASON_PREFIX = "reason: "

# The executors' own reasons, named against their definitions. A failed
# terminal carrying one of these is not the persona's failure: the bridge was
# shut down or overflowed, the bus refused a publish, the subprocess could not
# be spawned, the worker was evicted. They classify as infrastructure, the
# same class as an exhausted transport retry, and are never graded.
REASON_BRIDGE_SHUTDOWN = "bridge-shutdown"
REASON_BRIDGE_QUEUE_OVERFLOW = "bridge-queue-overflow"
REASON_BUS_PUBLISH_FAILED = "bus-publish-failed"
REASON_SPAWN_FAILED = "spawn-failed"
REASON_BRIDGE_DIED = "bridge-died-without-terminal-event"
REASON_WORKER_EVICTED = "worker-evicted"
REASON_BUS_SUBSCRIBE_FAILED = "bus-subscribe-failed"
# The hermes turn gave up on the model provider's rate limit or billing (its
# retries exhausted the 429 window; exit 75, EX_TEMPFAIL, the code Hermes
# reserves for both, or the API server's X-Hermes-Failure-Reason header), or
# the API server still refused the turn at its concurrent-run cap once the
# bridge's retry ran out, or answered any other 429. A quota storm is the install's, not the persona's:
# the turn never got an answer to grade.
REASON_HERMES_RATE_LIMITED = "hermes-rate-limited"
# The bridge's api executor got no response from the pod's Hermes API server:
# the connection was still refused after the bridge's startup retry window,
# or the request failed in transport. No answer came back, so there is
# nothing to grade.
REASON_HERMES_API_UNREACHABLE = "hermes-api-unreachable"
# The API server refused the request with a 4xx other than 429 (a wrong key, a
# missing route, a malformed body), or with its gateway drain's 503 once the
# bridge's retry ran out: it answers before any agent runs, so the prompt
# never reached the persona.
REASON_HERMES_API_REFUSED = "hermes-api-refused"
# The hermes turn ran and the model provider failed it with its own server
# error once Hermes's retries ran out: the API server's X-Hermes-Failure-Reason
# header named server_error (a 500 or 502) or overloaded (a 503 or 529). The
# provider broke, not the persona: there is no answer to grade (#9785).
REASON_HERMES_PROVIDER_ERROR = "hermes-provider-error"
# The task waited out its deadline behind an earlier turn in the same session
# and was never sent: the persona never saw the prompt.
REASON_SESSION_BUSY = "session-busy"
# The bridge recovered a panic while handling the task and ended it failed
# with no answer: the bridge's own fault, not the persona's.
REASON_INTERNAL_PANIC = "internal-panic"
INFRASTRUCTURE_REASONS = frozenset(
    {
        REASON_BRIDGE_SHUTDOWN,
        REASON_BRIDGE_QUEUE_OVERFLOW,
        REASON_BUS_PUBLISH_FAILED,
        REASON_SPAWN_FAILED,
        REASON_BRIDGE_DIED,
        REASON_WORKER_EVICTED,
        REASON_BUS_SUBSCRIBE_FAILED,
        REASON_HERMES_RATE_LIMITED,
        REASON_HERMES_PROVIDER_ERROR,
        REASON_HERMES_API_UNREACHABLE,
        REASON_HERMES_API_REFUSED,
        REASON_SESSION_BUSY,
        REASON_INTERNAL_PANIC,
    }
)
# The persona's reasons, graded: the hermes turn exited non-zero, or ran past
# the bridge's own deadline; under the api executor, the API server answered
# with a 5xx other than its drain's refusal or a failed 200, an unparseable
# completion, a body that broke
# off mid-read, or a body over the bridge's read cap -- the turn's own failure, as a non-zero exit is for the subprocess, and
# under the cli executor a child's stdout over the same cap. On
# either executor, an answer the bridge withheld because it was the model's own
# reasoning under a `thought` or `thought:` line (#3206): the turn ran and produced no
# answer. Listed for the record and the tests; an unknown token lands in the
# same class, so nothing here is consulted to grade.
REASON_HERMES_EXITED_NONZERO = "hermes-exited-nonzero"
REASON_DEADLINE_EXCEEDED = "deadline-exceeded"
REASON_HERMES_API_FAILED = "hermes-api-failed"
REASON_HERMES_API_UNREADABLE = "hermes-api-unreadable"
REASON_HERMES_API_READ_FAILED = "hermes-api-read-failed"
REASON_HERMES_API_OVERSIZE = "hermes-api-oversize"
REASON_HERMES_CLI_OVERSIZE = "hermes-cli-oversize"
REASON_HERMES_UNSTRUCTURED_REASONING = "hermes-unstructured-reasoning"
PERSONA_REASONS = frozenset(
    {
        REASON_HERMES_EXITED_NONZERO,
        REASON_DEADLINE_EXCEEDED,
        REASON_HERMES_API_FAILED,
        REASON_HERMES_API_UNREADABLE,
        REASON_HERMES_API_READ_FAILED,
        REASON_HERMES_API_OVERSIZE,
        REASON_HERMES_CLI_OVERSIZE,
        REASON_HERMES_UNSTRUCTURED_REASONING,
    }
)
# The two canceled terminals. After this transport's own cancel the executor
# answers canceled-by-request, which is the graded timeout; a task the bridge
# cancelled out of its queue before ever spawning answers
# canceled-before-start, which is infrastructure -- nothing ran -- unless
# the harness's own stop for a session chain dropped it (the harness's
# ``_inject_infrastructure`` leaves that one to the stop hook).
REASON_CANCELED_BEFORE_START = "canceled-before-start"
REASON_CANCELED_BY_REQUEST = "canceled-by-request"

# Why the door answered a ``POST`` with no task id (``refusal`` on the reply,
# ``a2a/gateway/inject.go``). Branched on rather than matched in the note,
# which is prose the gateway is free to rewrite. All four are infrastructure
# for a turn that must start a task: in none of them did an agent see the
# prompt. A directive can request a turn that starts no task, and the harness
# then grades the answer: the stop of a stopped ask, and the click of
# ``option_click`` while a task runs.
REFUSAL_UNVERIFIED_AUTHOR = "unverified-author"
REFUSAL_PUBLISH_FAILED = "publish-failed"
REFUSAL_NO_TASK = "no-task"
REFUSAL_NO_ANSWER = "no-answer"
# Not like the four above: the turn waits in the gateway's session-cap line
# (#6882), with its queued notice in the reply's entries, and the task it
# starts when a session worker frees lands on the same conversation later
# (InjectTask.await_queued_start). It is infrastructure only when that never
# happens inside the line's bound.
REFUSAL_QUEUED = "queued"
# The cancel route's own: the turn ended without a cancel reaching the bus.
REFUSAL_NO_CANCEL = "cancel-not-published"
# The start of the note the door gives a message id it already accepted on the
# conversation, when it answers from its durable record (``injectMatchedNote``
# in ``a2a/gateway/inject_recovery.go``). Such an answer is deduplicated: see
# ``InjectTask.deduplicated``. A test holds this to the Go source.
INJECT_MATCHED_NOTE = "this message id was already accepted on this conversation; "

# The gateway's acknowledgements of a steer it sent onto a running task
# (``ackSteerQueued``, ``ackSteerSession`` and ``steerNoFirstEventAck`` in
# ``a2a/gateway/gateway.go``; the last is a format string, so only its text
# before the task id is matched). ``option_click`` reads a click answered
# with one of these as a steer. A test holds these texts to the Go source.
STEER_ACKS = (
    "✏️ got it, I'll take that next",
    "✏️ steering sent — the worker picks it up at its next turn boundary if the task is still running",
    "✏️ steering sent — task `",
)
# The gateway's answers to a typed ``Confirm proposal <code>`` that settle it
# or refuse it for good, from ``a2a/gateway/confirm.go`` by constant name:
# ``proposalGoneNotice`` (no such open proposal: lapsed, answered or
# replaced), ``proposalPressTheCardNotice``, ``proposalNotYoursNotice``,
# ``proposalLapsedLine``, ``proposalCancelledLine``, ``proposalFailedLine``,
# and the hook's default commit line, ``"✅ Done."``. A hook's own commit line
# (a schedule's "✅ Created schedule X.") isn't here: it is recognised by how
# ``settleProposal`` lays it out instead (:func:`is_gateway_answer`).
# ``proposalUncheckedLine`` is left out on purpose: it asks to try again, so
# it is retried like any other answer. A test holds these to the Go source.
CONFIRM_ANSWERS = (
    "That proposal has lapsed, been answered, or been replaced. Nothing was changed. Ask again if you still want the change.",
    "To confirm or cancel, press the button on the proposal itself. Nothing was changed.",
    "Only the person who asked for this change can confirm or cancel it.",
    "ℹ️ This proposal lapsed before it was confirmed. Nothing was changed. Ask again for a new one.",
    "❎ Cancelled. Nothing was changed.",
    "⚠️ This proposal could not be recorded, so it cannot be confirmed. Nothing was changed.",
    "✅ Done.",
)
# What each one means, in the words the run's record carries. The publish
# failure is its own class rather than part of the refusal above because it
# says something different about the install: the door and the principal map
# are fine and the bus is not.
_REFUSAL_DETAIL = {
    REFUSAL_UNVERIFIED_AUTHOR: (
        "the gateway refused the injection: its principal map does not carry the author"
    ),
    REFUSAL_PUBLISH_FAILED: (
        "the gateway failed to publish the submission: it minted the task and could not put it "
        "on the bus, so no executor can ever see the prompt"
    ),
    REFUSAL_NO_TASK: (
        "the gateway answered the turn without starting a task "
        "(a steer, a status answer, a stop, or a refused option click)"
    ),
    REFUSAL_NO_ANSWER: "the gateway did not say what it did with the prompt inside its own bound",
    REFUSAL_QUEUED: (
        "every session worker was busy, and the turn the gateway queued did not start inside "
        "the line's bound"
    ),
    REFUSAL_NO_CANCEL: (
        "the gateway put no cancel on the bus: it refused the task or could not publish one, so whatever the task was doing it is still doing"
    ),
}
_REFUSAL_UNKNOWN = "the gateway started no task for the prompt"


def refusal_detail(refusal: str) -> str:
    """The infrastructure reason behind a refusal code, or the generic one.

    An unknown code is a gateway newer than this harness; it reads as the
    generic reason rather than as an error of its own, because the fact that
    matters -- nothing ran -- is the same either way.
    """
    return _REFUSAL_DETAIL.get(refusal, _REFUSAL_UNKNOWN)


# Outcomes of one exchange.
#
# ``OUTCOME_TERMINAL``: the task ended and the fold says how; the harness
# then classifies the terminal (source, state, reason). ``OUTCOME_NOT_ACCEPTED``:
# the gateway answered the turn without starting a task. ``OUTCOME_NEVER_STARTED``:
# the read route showed the task active with nothing on its stream past the
# gateway's first-event grace -- no executor ever touched it; infrastructure.
# ``OUTCOME_QUEUED``: at the deadline the stream had never shown more than
# ``submitted`` -- the bridge queued the task behind its concurrency cap for
# the whole budget and never ran it; infrastructure, and the task is
# cancelled. ``OUTCOME_PARKED``: at the deadline the stream had shown a state
# past ``submitted`` but never ``working`` or a terminal -- an executor took
# the task and parked it (``input-required``, ``auth-required``) without
# running it; nothing ran, the scorer's rung 3 would refuse the record, so
# infrastructure, and the task is cancelled. ``OUTCOME_DEADLINE``: at the
# deadline the executor had reached ``working``; a graded timeout, and the
# task is cancelled. ``OUTCOME_UNCLASSIFIED``: the
# read at the deadline could not say -- the gateway could not look, or the
# record no longer held the task and no terminal was ever seen; infrastructure,
# nothing graded. ``OUTCOME_STREAM_TERMINAL``: the record still held the task
# but its stream had already folded to a terminal and the relay never posted
# it -- the relay acks a terminal before it clears the record, so a restart
# or a failed record write leaves exactly this, and on a key never reused no
# heal arrives. The terminal, its source, its reason and the result text are
# taken from the read's fold; graded like a finished run when the source is
# the executor's, infrastructure when it is the gateway's (the supervisor
# ended an executor that died or never ran); never cancelled.
#
# Every outcome that leaves an active task -- never-started, queued, parked,
# deadline, and an unclassifiable read -- is followed by a cancel naming the task the
# POST was answered with. The classification never comes from the cancel's
# answer; the cancel bounds a stray run (see :meth:`InjectTask.cancel`).
OUTCOME_TERMINAL = "terminal"
OUTCOME_NOT_ACCEPTED = "not-accepted"
OUTCOME_DEADLINE = "deadline"
OUTCOME_QUEUED = "queued"
OUTCOME_PARKED = "parked"
OUTCOME_NEVER_STARTED = "never-started"
OUTCOME_UNCLASSIFIED = "unclassified"
OUTCOME_STREAM_TERMINAL = "stream-terminal"

# The read route: ``GET /conversations/<key>?probe=1`` makes the gateway
# report its session record for the conversation and the state of the active
# task's stream -- a PURE READ, with nothing healed, routed or written
# (``ConversationProbe`` in a2a/gateway/adapter.go). Every poll this transport
# makes asks for it, because it is where the task's lifecycle is read from,
# and the classification is made here rather than there: the read reports
# active, the executor's state, the task's age and the gateway's grace, and
# this side decides. It has to be a read rather than a message, because every
# message a program could send to the gateway is itself a turn.
PROBE_PARAM = "probe"

# How far above the gateway's own first-event grace this transport's budget
# has to sit, in seconds. "Nobody took this task" is a window the gateway
# owns (``A2A_FIRST_EVENT_GRACE``): inside it an active task with nothing on
# its stream is legitimately pre-first-event, and a budget that expired there
# would cancel a task no executor has seen and have nothing to classify by.
# The floor is grace plus this margin, and a budget below it is refused
# before anything is started (:func:`check_budget`). Two minutes is well
# above any submit latency and small beside the grace's ten-minute default.
GRACE_MARGIN_SECONDS = 120.0

# How long to wait, after cancelling a task, for the executor's ``canceled``
# terminal. A bound on the executor confirming, not on any work; a task that
# does not confirm is graded on what it produced.
CANCEL_SETTLE_SECONDS = 60.0

# How long to wait, after a read has shown the task terminal on the stream,
# for the relay to post the terminal it is about to deliver. The relay's
# batch is normally a moment behind the stream; a relay that missed the event
# never delivers, and after this the stream's word is adopted as the
# executor's.
FINISHED_SETTLE_SECONDS = 30.0

# How long one ``GET /conversations`` asks the gateway to block for something
# new. Long enough that a quiet task costs one request a minute rather than
# one a second, and well under the gateway's own ceiling on the parameter.
POLL_WAIT_SECONDS = 30

# Ceilings on one HTTP round trip. The POST waits for the gateway to say what
# it did with the message, bounded by its turn timeout; the GET waits
# POLL_WAIT_SECONDS. Both get a margin over their server-side bound, so a
# client timeout means the connection died rather than that the server is
# still thinking.
SUBMIT_TIMEOUT_SECONDS = 120.0
# The margin a poll's client timeout gets over the wait it asked the server
# for. Without it, a GET near a deadline asks for `budget` seconds and times
# out after `budget` seconds, so the fractional second decides -- and a lost
# race reads as a dead tunnel, tearing down a healthy port-forward.
POLL_TIMEOUT_MARGIN_SECONDS = 30.0
# What the gateway allows one probe (its probeTimeout, a turn's bound), and how
# many a probed GET may run: one before the wait and one more after a wait
# that blocked. The client timeout covers both on top of the wait, or a bus
# slow enough to make a probe take longer than the margin would read as a
# dead tunnel and tear down a healthy port-forward.
PROBE_BOUND_SECONDS = 60.0
PROBES_PER_POLL = 2

# How long a turn the gateway queued at the session cap is waited on for its
# task to start: the gateway's bound on a wait in line (sessionCapWaitMax in
# a2a/gateway/session_cap_queue.go, five minutes) plus a margin for the retry
# that follows a freed slot. The gateway enforces its bound only when a
# waiter reaches the head of the line and tries for a slot (capKeepOrGiveUp,
# on retryCapHead's retry), so a waiter further back can wait longer than
# five minutes; this bound is the harness's backstop, after which it takes
# the turn out of the line itself (InjectTask.leave_line).
QUEUED_START_WAIT_SECONDS = 5 * 60 + 60.0
# What the gateway's queued notice carries, whatever its place in line
# (sessionQueuedNotice in a2a/gateway/session_cap_queue.go). Read only to keep
# the notice itself from passing for the gateway's refusal to start the turn.
QUEUED_NOTICE_MARK = "**queued**"

# How much of the conversation's last post a log line or an infrastructure
# message quotes, so a stalled task's last words are on the record without
# a whole report riding in an error string.
LAST_POST_EXCERPT_CHARS = 160

# Pause before re-issuing a poll the gateway answered with nothing. The GET
# blocks server-side already, so this only paces the pathological case of an
# endpoint answering empty at once.
POLL_PAUSE_SECONDS = 1.0

# HTTP statuses a request is re-sent on, with the same body. These clear on
# their own: the door is overloaded, or the tunnel's far end is between
# pods. Every other 4xx is this request being wrong, and re-sending it cannot
# change the answer; a 5xx outside this set is a bug at the door, which a
# retry only repeats. A dropped connection is retried like these. The same
# body matters on the opening POST: the retry carries the same backend
# message id, and the door answers it with the task the first attempt
# started rather than routing a second message (``injectSubmission`` in
# a2a/gateway/inject.go).
RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
RETRY_AFTER_HEADER = "Retry-After"



def shown_texts(entries: Any) -> list[str]:
    """The texts the conversation shows in ``entries``: posts and edits, not a relayed report."""
    return [
        str(entry.get("text") or "")
        for entry in entries or []
        if isinstance(entry, Mapping)
        and entry.get("kind") in (ENTRY_POST, ENTRY_EDIT)
        and entry.get(ENTRY_REPORT_FIELD) is not True
    ]


def answered_without_task_entry(conversation: str, note: str) -> dict[str, Any]:
    """:data:`ANSWERED_WITHOUT_TASK_ENTRY` for a follow-up on ``conversation``
    that the gateway answered with ``note`` and no task."""
    return {
        "name": ANSWERED_WITHOUT_TASK_ENTRY,
        "args": {"conversation": conversation},
        "result": {"note": note},
        "status": "completed",
    }


def holds_steer_ack(texts: Any) -> bool:
    """Whether any of ``texts`` holds one of the gateway's :data:`STEER_ACKS`."""
    return any(ack in str(text) for ack in STEER_ACKS for text in texts or [])


def distinct(texts: Any) -> list[str]:
    """``texts`` with repeats dropped, first occurrence kept, in order."""
    seen: set[str] = set()
    return [t for t in texts or [] if not (t in seen or seen.add(t))]


def settled_lines(entries: Any) -> list[str]:
    """The texts that ``entries`` show both as an edit and as a post: how the
    gateway's ``settleProposal`` answers a text card's typed confirm (it edits
    the card to the outcome line and posts the same line as the answer)."""
    shown = [e for e in entries or [] if isinstance(e, Mapping) and e.get(ENTRY_REPORT_FIELD) is not True]
    edits = {str(e.get("text") or "") for e in shown if e.get("kind") == ENTRY_EDIT}
    posts = [str(e.get("text") or "") for e in shown if e.get("kind") == ENTRY_POST]
    return distinct(t for t in posts if t and t in edits)


def is_gateway_answer(texts: Any, settled: Any = ()) -> bool:
    """Whether a follow-up's no-task answer is the gateway's own answer to it:
    one of :data:`CONFIRM_ANSWERS`, or a settled proposal's outcome line
    (:func:`settled_lines`). Anything else (a steer, a "still running" notice,
    a transient refusal) is not, and the caller retries it."""
    return bool(list(settled or [])) or any(a in str(t) for a in CONFIRM_ANSWERS for t in texts or [])

def conversation_key(run_id: str, case_id: str, repetition: str) -> str:
    """The conversation key for one case's repetition in one run, unprefixed."""
    return KEY_SEPARATOR.join((run_id, case_id, repetition))


def is_option_reply(text: str) -> bool:
    """Whether ``text`` is exactly a fixed option reply (:data:`OPTION_REPLY`)."""
    return OPTION_REPLY.fullmatch(text) is not None


def message_id(run_id: str, case_id: str, repetition: str) -> str:
    """The backend message id for the opening POST: the same triple."""
    return KEY_SEPARATOR.join((run_id, case_id, repetition))


def parse_reason(text: str) -> str:
    """The reason token in an executor's terminal message, or ``""``.

    ``reason: hermes-exited-nonzero - exit status 1`` yields
    ``hermes-exited-nonzero``; a message without the prefix yields nothing,
    and is graded as an unknown reason.
    """
    stripped = text.strip()
    if not stripped.startswith(REASON_PREFIX):
        return ""
    rest = stripped[len(REASON_PREFIX) :].strip()
    return rest.split(" ", 1)[0] if rest else ""


def _readable_count(value: Any) -> int | None:
    """A count as the door or the executor spells it, or ``None`` when it
    cannot be read: not a number, not finite (``json.loads`` admits ``NaN``,
    ``Infinity`` and ``1e999``), or below one. A float is read by its floor,
    and the bound is checked before the floor so that a fraction in (0, 1)
    does not floor to zero. ``None`` rather than zero, because zero is the
    value that vouches for the trace and an unreadable count is a loss, not
    an absence.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Only a float can be non-finite; asking ``math.isfinite`` about an int
    # past float range raises, and a JSON integer literal can be that big.
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 1:
        return None
    return int(value)


def _child_addressees(raw: Any) -> list[str] | None:
    """The probe's ``childAddressees`` as a list, or ``None`` when it can't say."""
    if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
        return None
    return list(raw)


@dataclass(frozen=True)
class ProbeChild:
    """One delegated child on the read route (:data:`PROBE_CHILDREN_KEY`).

    ``state`` is ``""`` when its stream holds no events, and ``unread`` says
    the door could not read the stream, so only the id and addressee are
    known. ``result`` is its result's text, ``reason`` its terminal message's,
    ``question`` the ask of a child paused input-required. ``terminal_source``
    is whose word a final child's end is, ``"executor"`` or ``"supervisor"``
    (the gateway or dispatcher wrote it), and ``""`` until it is final or on
    a door older than the field. Read it with ``state``: an executor that
    failed on its own account still reads ``"executor"``. The bench's fold of
    a child into a delegated section doesn't read it; a case may.
    """

    task_id: str
    addressee: str = ""
    state: str = ""
    final: bool = False
    unread: bool = False
    result: str = ""
    reason: str = ""
    question: str = ""
    terminal_source: str = ""


def _children(raw: Any) -> tuple[ProbeChild, ...] | None:
    """The probe's ``children``, or ``None`` when it sent no list. An entry
    that is no object or names no task id is dropped: it can't be folded
    under a header, and the rest still can."""
    if not isinstance(raw, list):
        return None
    out = []
    for entry in raw:
        if not isinstance(entry, dict) or not isinstance(entry.get("taskId"), str) or not entry["taskId"]:
            continue

        def text(key: str, entry: dict[str, Any] = entry) -> str:
            value = entry.get(key)
            return value if isinstance(value, str) else ""

        out.append(
            ProbeChild(
                task_id=entry["taskId"],
                addressee=text("addressee"),
                state=text("executorState"),
                final=entry.get("final") is True,
                unread=entry.get("unread") is True,
                result=text("result"),
                reason=text("reason"),
                question=text("question"),
                terminal_source=text("terminalSource"),
            )
        )
    return tuple(out)


def _child_count(raw: Any) -> int | None:
    """The probe's ``childCount``, or ``None`` when it can't say: absent, null,
    a bool, a float, or negative. A bad value is never read as zero, which
    would vouch for a chain that delegated nothing."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


def _usage_counts(raw: Any) -> dict[str, int | None] | None:
    """A usage object's two counts, ``{"input": n, "output": n}``, a count that
    cannot be read as ``None``; ``None`` whole when ``raw`` is no object."""
    if not isinstance(raw, dict):
        return None
    return {
        "input": _readable_count(raw.get(USAGE_INPUT_KEY)),
        "output": _readable_count(raw.get(USAGE_OUTPUT_KEY)),
    }


def _web_searches(raw: Any) -> int | None:
    """A usage object's web search count (:data:`USAGE_WEB_SEARCHES_KEY`),
    one or more, by the rule of the token counts (:func:`_readable_count`).
    ``None`` for every other input: ``raw`` is no object, it has no such key
    (what a worker that searched nothing sends), or the key holds zero or a
    value that cannot be read."""
    if not isinstance(raw, dict):
        return None
    return _readable_count(raw.get(USAGE_WEB_SEARCHES_KEY))


def budget_floor(grace_seconds: float) -> float:
    """The smallest budget that can be classified: the grace plus the margin."""
    return grace_seconds + GRACE_MARGIN_SECONDS


class BudgetBelowFloor(ValueError):
    """The configured budget sits inside the gateway's first-event grace.

    Raised before anything is started. A budget below the floor would expire
    while an active task with nothing on its stream is still legitimately
    pre-first-event, and the read at the deadline could not tell a slow
    install from one with no executor.
    """


def check_budget(configured: float, grace_seconds: float) -> float:
    """Return ``configured`` if it clears the floor; refuse otherwise."""
    floor = budget_floor(grace_seconds)
    if configured < floor:
        raise BudgetBelowFloor(
            f"the inject budget {configured:.0f}s is below the floor of {floor:.0f}s "
            f"(the gateway's first-event grace {grace_seconds:.0f}s plus a "
            f"{GRACE_MARGIN_SECONDS:.0f}s margin): a task no executor has taken cannot be "
            "classified inside the grace, so the run refuses to start rather than grade "
            "a slow install as a hung one"
        )
    return configured


class InjectUnavailable(RuntimeError):
    """The exchange never reached the gateway, or lost it.

    A refused connection, a tunnel that died, a retryable status from the
    endpoint, a body that is not JSON. Never the agent's answer: a task an
    executor took and ended ``failed`` is an outcome and is graded.

    ``retryable`` says whether the same exchange could plausibly succeed once
    the harness respawns the tunnel. A 4xx cannot -- the request is wrong, and
    sending it again produces the same refusal.

    ``answered`` says whether the door replied at all -- an HTTP status, or a
    body that was not the object expected -- as against a connection that
    was refused or lost before a reply. A POST the door answered with an
    error started nothing; one whose reply was lost may have, and the
    abandon path reads the difference (:attr:`InjectTask.unanswered_post`).
    """

    def __init__(
        self, message: str, *, retryable: bool = True, answered: bool = False, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        # The seconds a 503 asked the caller to wait (its Retry-After), as a
        # gateway standby answers; None when it named none.
        self.retry_after = retry_after
        self.answered = answered


@dataclass
class Fold:
    """A conversation materialised from the entries the gateway relayed.

    The transcript is what a chat user would have seen: posts the gateway
    made, edits rewriting the rolling progress line in place, and the two
    lifecycle entries bracketing each task.

    ``deliverable`` is the answer: every post this task produced that nothing
    rewrote, in order. Two rules make that the right set.

    The rolling status line is a post the relay rewrites as progress arrives
    (``⏳ submitted…`` becoming ``⚙️ working`` and so on), so an edited post is
    presentation and is excluded. Discriminating on "was this ever edited"
    rather than on the wording of the placeholder keeps the harness out of the
    business of recognising the relay's prose, which is free to change.

    And the answer can be more than one post. ``Gateway.post`` splits anything
    over its backend chunk cap into separate posts, so an agent report of any
    length arrives as several -- taking only the last would grade a long RCA
    on its closing fragment, which is how a report naming the right cause in
    its first paragraph fails a phrase check. They are joined with no
    separator, because that is what reassembles a chunked message exactly: the
    gateway cuts on a line break where it can and mid-text where it cannot, so
    anything inserted between chunks could fall inside the phrase a verifier
    is looking for.

    The fold also keeps the task's lifecycle as the read route showed it
    (``executor_states``), recording each new state as an ``a2a.status-update``
    trajectory entry, with the terminal as the final one.

    And it keeps the task's tool-call trace as the read route last showed
    it (``activity``): the probe carries the whole trace on every read that
    names the task, so the latest read's copy replaces the one before rather
    than adding to it, and the trajectory materialises it once, after the
    lifecycle entries -- the ``a2a.activity`` marker, then one entry per
    call in the api transport's shape (:data:`EVENT_ENTRY_ACTIVITY`). A fold
    whose reads never carried the key writes neither.
    """

    task_id: str
    entries: list[dict[str, Any]] = field(default_factory=list)
    posts: list[dict[str, Any]] = field(default_factory=list)
    # Relayed reports (ENTRY_REPORT_FIELD), in arrival order: never the reply.
    reports: list[dict[str, Any]] = field(default_factory=list)
    # Chat entries (ENTRY_CHAT), in arrival order: each the chat message a
    # post was laid out with, its text fallback, and whether it fell in this
    # task's window. Never the reply; ``answer_chat`` picks the answer's.
    chats: list[dict[str, Any]] = field(default_factory=list)
    edited: set[str] = field(default_factory=set)
    # The lifecycle and conversation entries, in the order they were folded.
    # :attr:`trajectory` is these plus the activity block.
    events: list[dict[str, Any]] = field(default_factory=list)
    # The trace as the last read that carried it showed it: ``None`` until a
    # probe body carries the ``activity`` key, then that read's parts (a
    # later read's replace them). ``activity_dropped`` is that read's
    # ``activityDropped``; ``activity_malformed`` counts parts that were not
    # objects and were not mapped. ``progress`` is the last progress line a
    # read carried.
    activity: list[dict[str, Any]] | None = None
    activity_dropped: int = 0
    activity_malformed: int = 0
    # Whether the read that ended the wait carried no trace the fold could
    # adopt, so ``activity`` is an earlier read's (:meth:`note_trace_stale`).
    activity_stale: bool = False
    # Inputs read from the session pod's own capture for parts that arrived
    # without one, by the part's index in ``activity``
    # (:meth:`fill_inputs`, :mod:`kube_agents_bench.session_trajectory`).
    captured_inputs: dict[int, Any] = field(default_factory=dict)
    progress: str = ""
    # The front door's and the chain's children's token counts, from the
    # read after the terminal that asks for them (:meth:`InjectTask._read_usage`);
    # ``None`` until it answers with them. ``usage_partial`` is that read's
    # word that a link could not be read, so the counts are short of it.
    usage: dict[str, int | None] | None = None
    child_usage: dict[str, int | None] | None = None
    usage_partial: bool = False
    # The front door's web search count from the same read's ``usage``
    # (:func:`_web_searches`), one or more: ``None`` until that read answers
    # with a usage that names a search.
    web_searches: int | None = None
    # How that read went (:data:`USAGE_READ_NOT_MADE` and its siblings).
    usage_read: str = USAGE_READ_NOT_MADE
    # Whom the chain delegated to (:data:`PROBE_CHILD_ADDRESSEES_KEY`), from
    # the latest read about this task that carried it, the polls' included
    # (:meth:`InjectTask._note`) and the read after the terminal last;
    # ``None`` until a read answers with it.
    child_addressees: list[str] | None = None
    # How many children the chain minted (:data:`PROBE_CHILD_COUNT_KEY`), kept
    # from the same reads as ``child_addressees``; ``None`` until one answers
    # with it.
    child_count: int | None = None
    # Each delegated child as the chain read after the terminal reported it
    # (:data:`PROBE_CHILDREN_KEY`); ``None`` until a read answers with it,
    # which only that read does.
    children: tuple[ProbeChild, ...] | None = None
    # The door's front door and the session pod that ran this task
    # (:data:`PROBE_SESSION_POD_KEY`), from the latest read about it that
    # carried them; ``session_pod_reported`` stays false on a door older than
    # the field.
    route: str = ""
    session_pod_reported: bool = False
    session_pod: str | None = None
    terminal: str = ""
    terminal_source: str = ""
    terminal_reason: str = ""
    # Whether this task's terminal entry carried the door's hand-off mark
    # (:data:`ENTRY_CARDS_FIELD`): the turn's own posts are its acknowledgement
    # of work handed to cards, not its answer. False on a door older than the
    # mark, which grades as before.
    handed_to_cards: bool = False
    # The result artifact's text as the read route's fold reported it, when
    # the terminal was adopted from the stream rather than posted by the
    # relay (:data:`OUTCOME_STREAM_TERMINAL`). The deliverable falls back to
    # it when the conversation received no answer post.
    stream_result: str = ""
    # Every executor state the read route showed for this task, in the order
    # seen: the lifecycle. Terminal states land here too, through
    # :meth:`mark_terminal`.
    executor_states: list[str] = field(default_factory=list)
    malformed: int = 0
    # Whether the entries being folded belong to this task yet. A conversation
    # carries every task's entries, and the task entry the gateway writes when
    # it mints one is the boundary.
    in_window: bool = False
    saw_task_marker: bool = False

    @property
    def final(self) -> bool:
        return self.terminal != ""

    @property
    def trajectory(self) -> list[dict[str, Any]]:
        """The record's trajectory: the lifecycle and conversation entries,
        then the activity block when any read carried the trace."""
        return [*self.events, *self.activity_entries()]

    @property
    def activity_shown(self) -> bool:
        """Whether any read carried the ``activity`` key: the door can show
        this task's tool calls, whether or not it made any."""
        return self.activity is not None

    def note_activity(self, parts: list[dict[str, Any]], dropped: int, malformed: int) -> None:
        """Adopt the trace one read carried, replacing the one before.

        The probe carries the whole trace (newest 1000 parts) on every read
        that names the task, so each read's copy supersedes the last; the
        final read's is the one the trajectory materialises.
        """
        self.activity = list(parts)
        self.activity_dropped = dropped
        self.activity_malformed = malformed
        self.activity_stale = False
        self.captured_inputs = {}

    def call_parts(self) -> list[tuple[int, dict[str, Any]]]:
        """The parts :meth:`activity_entries` writes as calls, each with its
        index in ``activity``, in stream order: not the bridge's truncated
        stand-in, not a card worker's, not one with no tool name."""
        out: list[tuple[int, dict[str, Any]]] = []
        for index, part in enumerate(self.activity or []):
            if part.get(ACTIVITY_STATUS_KEY) == ACTIVITY_STATUS_TRUNCATED:
                continue
            worker = part.get(ACTIVITY_WORKER_KEY)
            if worker is not None and (not isinstance(worker, str) or worker.startswith(ACTIVITY_WORKER_PREFIXES)):
                continue
            tool = part.get(ACTIVITY_TOOL_KEY)
            if isinstance(tool, str) and tool:
                out.append((index, part))
        return out

    def fill_inputs(self, inputs: dict[int, Any]) -> None:
        """Take the inputs the session pod's capture holds for parts that
        carry none, by part index (``session_trajectory.merge``)."""
        self.captured_inputs = dict(inputs)

    def note_trace_stale(self) -> None:
        """The read that ended the wait carried no trace this fold could adopt.

        The relay's terminal and the probe travel in the same reply, and the
        transcript half is good whatever the probe found, so a wait can end
        on a read whose probe errored or omitted the key. The trace then
        stands as of the previous probed read, up to a poll's wait earlier,
        and a call made in between is not in it; the marker says so
        (:data:`ACTIVITY_STALE_ARG`) rather than vouching for the trace.
        Nothing to say when no read ever carried a trace.
        """
        if self.activity is not None:
            self.activity_stale = True

    def activity_entries(self) -> list[dict[str, Any]]:
        """The activity block: the marker, then one entry per call.

        Each part becomes ``{"name": tool, "args": input, "result": None,
        "status": ...}``, the api transport's ``ToolCall.to_dict`` shape,
        with the part's own status word (``completed``, ``error``,
        ``interrupted``) or the api shape's ``called`` when the part has
        none, plus ``call_id`` (:data:`ENTRY_CALL_ID_FIELD`) when the part
        carries a non-empty ``callId``. A part with no ``input`` takes the
        one the session pod's capture holds for it (:meth:`fill_inputs`),
        or maps to empty args and carries :data:`ENTRY_INPUT_ABSENT_FIELD`;
        an input that is not an object is kept under the key it arrived by. The bridge's
        ``truncated`` stand-in for calls past its budget is a count and not
        a call: its ``dropped`` joins the door's ``activityDropped`` in the
        marker and no entry is written for it, and a part with no tool name
        is counted as malformed rather than written as a call to nothing.
        A part the bridge labels with a card worker's session is left out as
        the worker's call, not the router's (:data:`ACTIVITY_WORKER_KEY`); one
        it labels as the router's carries :data:`ENTRY_ORIGIN_FIELD`.
        Empty when no read carried the key.
        """
        mapped = self._map_activity()
        if mapped is None:
            return []
        calls, marker_args = mapped
        marker = {
            "name": EVENT_ENTRY_ACTIVITY,
            "args": marker_args,
            "result": None,
            "status": ENTRY_STATUS_DONE,
        }
        return [marker, *calls]

    @property
    def activity_summary(self) -> dict[str, Any] | None:
        """The marker's arguments -- calls written, calls dropped -- or
        ``None`` on a fold whose reads never carried the trace."""
        mapped = self._map_activity()
        return None if mapped is None else mapped[1]

    def _map_activity(self) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
        """The call entries and the marker's arguments, per :meth:`activity_entries`."""
        if self.activity is None:
            return None
        calls: list[dict[str, Any]] = []
        dropped = self.activity_dropped
        malformed = self.activity_malformed
        input_truncated = 0
        input_absent = 0
        for index, part in enumerate(self.activity):
            if part.get(ACTIVITY_STATUS_KEY) == ACTIVITY_STATUS_TRUNCATED:
                # The stand-in exists only because calls were dropped; a
                # count this side cannot read is still a loss, on
                # ``malformed`` rather than read as zero.
                count = _readable_count(part.get(ACTIVITY_DROPPED_KEY))
                if count is None:
                    malformed += 1
                else:
                    dropped += count
                continue
            worker = part.get(ACTIVITY_WORKER_KEY)
            if worker is not None and not isinstance(worker, str):
                malformed += 1
                continue
            if worker and worker.startswith(ACTIVITY_WORKER_PREFIXES):
                continue
            tool = part.get(ACTIVITY_TOOL_KEY)
            if not isinstance(tool, str) or not tool:
                malformed += 1
                continue
            raw_input = part.get(ACTIVITY_INPUT_KEY)
            if raw_input is None:
                # The part's own input wins whenever it has one (a gateway
                # that still publishes inputs); the session pod's capture
                # fills only a part that arrived without one.
                raw_input = self.captured_inputs.get(index)
            if isinstance(raw_input, dict):
                args = raw_input
                if (
                    set(args) == ACTIVITY_INPUT_TRUNCATED_KEYS
                    and args.get(ACTIVITY_INPUT_TRUNCATED_KEY) is True
                ):
                    input_truncated += 1
            elif raw_input is None:
                args = {}
            else:
                args = {ACTIVITY_INPUT_KEY: raw_input}
            status = part.get(ACTIVITY_STATUS_KEY)
            entry: dict[str, Any] = {
                "name": tool,
                "args": args,
                "result": None,
                "status": status if isinstance(status, str) and status else ACTIVITY_STATUS_CALLED,
            }
            if raw_input is None:
                entry[ENTRY_INPUT_ABSENT_FIELD] = True
                input_absent += 1
            if worker:
                entry[ENTRY_ORIGIN_FIELD] = ORIGIN_HERMES_BRIDGE
            call_id = part.get(ACTIVITY_CALL_ID_KEY)
            if isinstance(call_id, str) and call_id:
                entry[ENTRY_CALL_ID_FIELD] = call_id
            calls.append(entry)
        marker_args: dict[str, Any] = {
            ACTIVITY_CALLS_ARG: len(calls),
            ACTIVITY_DROPPED_ARG: dropped,
        }
        if malformed:
            marker_args[ACTIVITY_MALFORMED_ARG] = malformed
        if input_truncated:
            marker_args[ACTIVITY_INPUT_TRUNCATED_ARG] = input_truncated
        if input_absent:
            marker_args[ACTIVITY_INPUT_ABSENT_ARG] = input_absent
        if self.activity_stale:
            marker_args[ACTIVITY_STALE_ARG] = 1
        return calls, marker_args

    @property
    def deliverable(self) -> str:
        """The answer this task produced, as a customer would have read it.

        Ordinarily that is everything the conversation received for the task
        that nothing rewrote, reassembled. The window (:attr:`window_posts`)
        is decided when read rather than while folding: whether a post belongs to this task is only
        answerable once it is known whether this task's marker appeared at
        all, and a fold reading a bounded transcript may never see one. With a
        marker, the posts between it and the next task's; without, every post,
        which is over-wide but beats reporting no answer on a conversation
        that has one.

        When the terminal was adopted from the stream rather than posted by
        the relay, the stream's own result text wins over the posts. On that
        path the relay delivered nothing, so the only post in the window is
        the gateway's "submitted" placeholder -- which the relay never edited,
        because it was not there to edit it, so it survives the rewrite filter
        and would otherwise be graded as the agent's answer.
        """
        if self.stream_result:
            return self.stream_result
        return self.shown

    @property
    def shown(self) -> str:
        """What the room was shown for this task: its window's posts that
        nothing rewrote, reassembled as :attr:`deliverable` joins them, with
        no fallback to the stream's result, which the relay never posted. On
        the session route the window holds the delegated children's posts
        too, which is what decides whether a child's text was seen
        (``harness._session_child_sections``)."""
        return "".join(self.shown_posts)

    @property
    def shown_posts(self) -> list[str]:
        """The texts of :attr:`shown`, one per post, in order: a relayed
        child's answer is posts of its own, which the session's answer only
        quotes inside its own (``harness._session_child_sections``).

        A post that starts a new message, after a post that ended without a
        line break, carries one at its start, so the join keeps the two
        messages on separate lines, as a chat shows them (#9076). A post the
        door marked as continuing the one before (a chunk after the first of
        one long message, ``continues``) carries none, so the join rebuilds
        that message byte for byte, as the gateway split it."""
        texts: list[str] = []
        for post in self.window_posts:
            if post["messageId"] in self.edited:
                continue
            text = post["text"]
            if (texts and not post.get("continues") and texts[-1] and not texts[-1].endswith("\n")
                    and text and not text.startswith("\n")):
                text = "\n" + text
            texts.append(text)
        return texts

    @property
    def answer_chat(self) -> dict[str, Any] | None:
        """The chat message the answer was laid out with: ``{}`` for none,
        ``None`` when the transcript cannot say.

        The door records a chat entry just ahead of the text posts it falls
        back to (ENTRY_CHAT), and tags the one that lays out a chain's final
        answer with the chain root's task id, the task this fold reads
        (ENTRY_ANSWER_TO_FIELD). The answer's chat message is the last entry
        tagged with this task. A question, a notice or an earlier turn's
        answer carries no tag, so an answer posted as text alone reads as
        ``{}`` even when the window holds other laid-out messages.

        When the relay's terminal never came and the stream's result was
        adopted, the tagged entry still answers if the door recorded one (the
        answer posted before the gateway restarted); ``{}`` when it didn't.
        ``None`` when the answer's posts were rebuilt by the door after a
        restart (``recovered``), which keeps no chat entry, so the check says
        it cannot tell rather than fail. A door older than the tag records
        none, and reads as an answer laid out with none.
        """
        posts = [p for p in self.window_posts if p["messageId"] not in self.edited]
        if any(p.get("recovered") for p in posts):
            return None
        for chat in reversed(self.chats):
            if chat["answerTo"] and chat["answerTo"] == self.task_id:
                return dict(chat["chat"])
        return {}

    @property
    def window_posts(self) -> list[dict[str, Any]]:
        """The messages this task posted: its window when its marker appeared,
        every post otherwise. A post a later edit rewrote (the status
        placeholder) is still a message the thread shows."""
        windowed = [post for post in self.posts if post["inWindow"]]
        # A window that held only relayed reports is still this task's
        # window: falling back to every post would grade an earlier task's.
        if not windowed and any(report["inWindow"] for report in self.reports):
            return []
        return windowed or self.posts

    @property
    def gateway_declared(self) -> bool:
        """Whether the terminal is the gateway's word rather than an executor's.

        "The task failed" and "the gateway could not start the task" are the
        same state and mean opposite things: the first is what the executor
        did with the ask, the second is that no executor ever saw it. Grading
        the second as an answer scores a bus outage against the agent. Three
        sources say the second in different ways -- the gateway could not
        publish it, the supervisor ended an executor that died or never ran,
        and the never-started heal released one nobody took.
        """
        return self.terminal_source in (
            TERMINAL_SOURCE_GATEWAY,
            TERMINAL_SOURCE_SUPERVISOR,
            TERMINAL_SOURCE_NEVER_STARTED,
        )

    @property
    def never_started(self) -> bool:
        """Whether no executor ever took the task.

        Set from the read route -- active, nothing on the stream, age past
        the gateway's grace -- or from the gateway's own heal if a later turn
        released the task first. An install with no executor on the addressee
        (a `next` install whose bridge is not declared) lands here, and it is
        infrastructure rather than an agent that answered badly.
        """
        return self.terminal_source == TERMINAL_SOURCE_NEVER_STARTED

    @property
    def reason_token(self) -> str:
        """The executor's reason token for the terminal, or ``""``."""
        return parse_reason(self.terminal_reason)

    @property
    def infrastructure_terminal(self) -> str:
        """Why an executor-declared terminal is infrastructure, or ``""``.

        A failed terminal is not always the persona's failure. The bridge's
        and the worker adapter's own reasons (:data:`INFRASTRUCTURE_REASONS`)
        say the executor broke around the task; a rejected terminal says the
        submission carried nothing the executor could run; a
        canceled-before-start says the bridge dropped a queued task that
        never ran. None is an answer. Every other failed or canceled
        terminal, including one with a reason this side does not know, is
        graded. The harness overrides one case: a canceled-before-start
        after its own stop for a session chain goes to the stop hook.
        """
        if not self.final or self.gateway_declared:
            return ""
        if self.terminal == STATE_REJECTED:
            return "the executor rejected the task before running it"
        token = self.reason_token
        if token in INFRASTRUCTURE_REASONS:
            return f"the executor's own failure ({token})"
        if token == REASON_CANCELED_BEFORE_START:
            return "the bridge cancelled the task out of its queue before it ran"
        return ""

    @property
    def started(self) -> bool:
        """Whether an executor brought the task to ``working`` or a terminal.

        The bridge publishes ``submitted`` on accept and queues the task
        behind its workers; ``working`` is the first event a subprocess
        produces. A fold that never got there is a task an executor took and
        nobody ran, whether it sat at ``submitted`` or was parked at
        ``input-required`` or ``auth-required`` first. The rule is
        :func:`shows_a_run`, the one the scorer's liveness rung applies, so a
        deadline fold graded here is one the rung will grade too. The states
        are what the reads showed, plus ``working`` when the gateway reports
        the stream reached it behind a later state (:attr:`Probe.reached_working`),
        so a task that worked and was then parked between two reads is the
        graded timeout it was.
        """
        return self.final or any(shows_a_run(state, False) for state in self.executor_states)

    @property
    def queued_only(self) -> bool:
        """Whether the stream never showed more than ``submitted``.

        The bridge publishes ``submitted`` when it queues a task behind its
        concurrency cap and ``working`` only when it spawns, so a task whose
        lifecycle is submitted alone sat in the queue for as long as it was
        watched.
        """
        return bool(self.executor_states) and set(self.executor_states) <= {STATE_SUBMITTED}

    def apply(self, entry: Any) -> None:
        """Fold one transcript entry, in sequence order."""
        if not isinstance(entry, dict):
            self.malformed += 1
            return
        kind = entry.get("kind")
        if not isinstance(kind, str) or not isinstance(entry.get("seq"), int):
            self.malformed += 1
            return
        self.entries.append(entry)
        text = str(entry.get("text") or "")
        entry_message_id = str(entry.get("messageId") or "")

        if kind == ENTRY_EDIT and entry.get(ENTRY_REPORT_FIELD) is True and any(
            post["messageId"] == entry_message_id for post in self.posts
        ):
            # An edit marked report on an ordinary post still rewrites it.
            if entry_message_id:
                self.edited.add(entry_message_id)
        if kind in (ENTRY_POST, ENTRY_EDIT) and entry.get(ENTRY_REPORT_FIELD) is True:
            self.reports.append({
                "kind": kind, "messageId": entry_message_id, "text": text,
                "replyTo": str(entry.get(ENTRY_REPLY_TO_FIELD) or ""), "inWindow": self.in_window,
                "seq": entry["seq"],
            })
            self._record(EVENT_ENTRY_POST if kind == ENTRY_POST else EVENT_ENTRY_EDIT,
                         {"messageId": entry_message_id, ENTRY_REPORT_FIELD: True}, text)
        elif kind == ENTRY_CHAT:
            chat = entry.get(ENTRY_CHAT_FIELD)
            if not isinstance(chat, dict):
                self.malformed += 1
                return
            self.chats.append({"text": text, "chat": chat, "inWindow": self.in_window, "seq": entry["seq"],
                               "answerTo": str(entry.get(ENTRY_ANSWER_TO_FIELD) or "")})
        elif kind == ENTRY_POST:
            self.posts.append(
                {"messageId": entry_message_id, "text": text, "inWindow": self.in_window,
                 "seq": entry["seq"], "recovered": entry.get("recovered") is True,
                 "continues": entry.get(ENTRY_CONTINUES_FIELD) is True}
            )
            self._record(EVENT_ENTRY_POST, {"messageId": entry_message_id}, text)
        elif kind == ENTRY_EDIT:
            if entry_message_id:
                self.edited.add(entry_message_id)
            self._record(EVENT_ENTRY_EDIT, {"messageId": entry_message_id}, text)
        elif kind == ENTRY_TASK:
            # A conversation carries every task's entries. This task's own
            # marker opens its window and the next task's marker closes it.
            self.in_window = entry.get("taskId") == self.task_id
            if self.in_window:
                self.saw_task_marker = True
            self._record(EVENT_ENTRY_TASK, {"taskId": entry.get("taskId")}, None)
        elif kind == ENTRY_TERMINAL:
            # Only THIS task's terminal ends the wait. A conversation can
            # carry more than one task -- the case runner's follow-up turns
            # are further tasks on the same key -- and an earlier one's
            # terminal must not be read as this one's answer.
            if entry.get("taskId") == self.task_id:
                self.mark_terminal(
                    str(entry.get("state") or ""),
                    str(entry.get("source") or ""),
                    str(entry.get("reason") or ""),
                )
                if entry.get(ENTRY_CARDS_FIELD) is True:
                    self.handed_to_cards = True
        else:
            self.malformed += 1

    def note_executor_state(self, state: str) -> None:
        """Record a non-final state the read route showed, once per state."""
        if not state or state in self.executor_states or state in TERMINAL_STATES:
            return
        self.executor_states.append(state)
        self._record_status(state, final=False, text="")

    def mark_terminal(self, state: str, source: str, reason: str) -> None:
        """Record how the task ended, once; later calls do not overwrite."""
        if self.final or not state:
            return
        self.terminal = state
        self.terminal_source = source
        self.terminal_reason = reason
        self.executor_states.append(state)
        self._record_status(state, final=True, text=reason)

    def _record_status(self, state: str, *, final: bool, text: str) -> None:
        self.events.append(
            {
                "name": EVENT_ENTRY_STATUS,
                "args": {"state": state, "final": final},
                "result": text or None,
                "status": ENTRY_STATUS_DONE,
            }
        )

    def _record(self, name: str, args: dict[str, Any], result: str | None) -> None:
        self.events.append(
            {"name": name, "args": args, "result": result, "status": ENTRY_STATUS_DONE}
        )


@dataclass
class Probe:
    """One answer from the read route: the gateway's record, as it stands.

    Nothing here is a verdict; :meth:`InjectTask.await_terminal` classifies
    from it. ``executor_state`` is ``""`` when the task's stream holds no
    event at all.
    """

    backend: str = ""
    inject_only: bool = False
    grace_seconds: float = 0.0
    active: bool = False
    task_id: str = ""
    submitted_at: str = ""
    age_seconds: float = 0.0
    detached: bool = False
    executor_state: str = ""
    final: bool = False
    # Whether the stream ever showed ``working``, whatever ``executor_state``
    # shows now. The gateway reads it off the fold's history: two events can
    # land between two reads (working, then input-required), and the latest
    # state alone would hide the one that says a model ran. A door too old
    # to report it leaves it ``False``.
    reached_working: bool = False
    # The fold's terminal, when ``final``: whose word it is (``executor`` or
    # ``supervisor``, the two the session record carries), the result
    # artifact's text and the terminal's status message, as the read route
    # reports them.
    terminal_source: str = ""
    result: str = ""
    reason: str = ""
    # The task's tool-call trace as the stream holds it at this read: the
    # activity artifact's data parts in stream order, ``[]`` when the run
    # called nothing, ``None`` when the body had no ``activity`` key -- no
    # stream was read, or the door predates the field -- which is the
    # difference between "called nothing" and "cannot show". The door keeps
    # the newest 1000 and counts the rest in ``activity_dropped``; parts
    # that were not objects are dropped here and counted in
    # ``activity_malformed``. ``progress`` is the progress artifact's last
    # line, the one the relay's rolling edit shows.
    activity: list[dict[str, Any]] | None = None
    activity_dropped: int = 0
    activity_malformed: int = 0
    progress: str = ""
    # The task's token counts at this read, ``{"input": n, "output": n}`` from
    # the body's ``usage`` (:data:`PROBE_USAGE_KEY`), a count that cannot be
    # read as ``None``; ``None`` whole when the body had no usage.
    usage: dict[str, int | None] | None = None
    # The same for ``childUsage``, and the body's ``usagePartial``.
    child_usage: dict[str, int | None] | None = None
    usage_partial: bool = False
    # The web search count of the body's ``usage`` (:func:`_web_searches`),
    # one or more: ``None`` when the body's usage names no search.
    web_searches: int | None = None
    # The body's ``childAddressees`` (:data:`PROBE_CHILD_ADDRESSEES_KEY`):
    # ``None`` when the key was absent, null, or not a list of strings.
    child_addressees: list[str] | None = None
    # The body's ``childCount`` (:data:`PROBE_CHILD_COUNT_KEY`): ``None`` when
    # the key was absent, null, or not a non-negative integer.
    child_count: int | None = None
    # The body's ``children`` (:data:`PROBE_CHILDREN_KEY`): ``None`` when the
    # key was absent or not a list.
    children: tuple[ProbeChild, ...] | None = None
    # The body's ``route`` (:data:`PROBE_ROUTE_KEY`), ``""`` when absent, and
    # its ``sessionPod``: ``session_pod_reported`` says the key was there at
    # all, and ``session_pod`` is its value, ``None`` for null.
    route: str = ""
    session_pod_reported: bool = False
    session_pod: str | None = None
    last_post: str = ""
    error: str = ""
    # The conversation's A2A contextId, from the gateway's session record;
    # ``""`` when there is no record or the door predates the field. The
    # bridge's api executor runs the conversation's turns in the Hermes
    # session named after it, which is where the harness finds the kanban
    # cards a delegating turn filed (``harness._await_delegated_cards``).
    context_id: str = ""
    # The conversation's live confirm offer (:data:`PROBE_OFFER_ID_KEY`), the
    # id a confirm names; ``""`` when there is none or the door predates it.
    offer_id: str = ""

    @classmethod
    def from_body(cls, body: dict[str, Any]) -> Probe | None:
        """The probe a ``GET`` reply carries, or ``None`` when it carries none."""
        raw = body.get("probe")
        if not isinstance(raw, dict):
            return None

        def _num(name: str) -> float:
            value = raw.get(name)
            return float(value) if isinstance(value, (int, float)) else 0.0

        last_post = raw.get("lastPost")
        raw_activity = raw.get(PROBE_ACTIVITY_KEY)
        activity: list[dict[str, Any]] | None = None
        malformed = 0
        dropped = 0
        if isinstance(raw_activity, list):
            activity = [part for part in raw_activity if isinstance(part, dict)]
            malformed = len(raw_activity) - len(activity)
            # The door omits the count when nothing was cut. A count it
            # sent that cannot be read (a string, an object, NaN, Infinity,
            # 1e999 -- ``json.loads`` admits the last three -- or a
            # negative) is a loss the marker has to show, so it lands on
            # ``malformed`` rather than raising ``int()``'s ValueError out
            # of the poll loop (leaving the task running with nothing to
            # cancel it) or reading as the zero that vouches for the trace.
            if PROBE_ACTIVITY_DROPPED_KEY in raw:
                readable = _readable_count(raw.get(PROBE_ACTIVITY_DROPPED_KEY))
                if readable is None:
                    malformed += 1
                else:
                    dropped = readable
        return cls(
            backend=str(raw.get("backend") or ""),
            inject_only=bool(raw.get("injectOnly")),
            grace_seconds=_num("graceSeconds"),
            active=bool(raw.get("active")),
            task_id=str(raw.get("taskId") or ""),
            submitted_at=str(raw.get("submittedAt") or ""),
            age_seconds=_num("ageSeconds"),
            detached=bool(raw.get("detached")),
            executor_state=str(raw.get("executorState") or ""),
            final=bool(raw.get("final")),
            reached_working=bool(raw.get("reachedWorking")),
            terminal_source=str(raw.get("terminalSource") or ""),
            result=str(raw.get("result") or ""),
            reason=str(raw.get("reason") or ""),
            activity=activity,
            activity_dropped=dropped,
            activity_malformed=malformed,
            progress=str(raw.get(PROBE_PROGRESS_KEY) or ""),
            usage=_usage_counts(raw.get(PROBE_USAGE_KEY)),
            child_usage=_usage_counts(raw.get(PROBE_CHILD_USAGE_KEY)),
            usage_partial=raw.get(PROBE_USAGE_PARTIAL_KEY) is True,
            web_searches=_web_searches(raw.get(PROBE_USAGE_KEY)),
            child_addressees=_child_addressees(raw.get(PROBE_CHILD_ADDRESSEES_KEY)),
            child_count=_child_count(raw.get(PROBE_CHILD_COUNT_KEY)),
            children=_children(raw.get(PROBE_CHILDREN_KEY)),
            route=str(raw.get(PROBE_ROUTE_KEY) or ""),
            session_pod_reported=PROBE_SESSION_POD_KEY in raw,
            session_pod=raw[PROBE_SESSION_POD_KEY] if isinstance(raw.get(PROBE_SESSION_POD_KEY), str) else None,
            last_post=str(last_post.get("text") or "") if isinstance(last_post, dict) else "",
            error=str(raw.get("error") or ""),
            context_id=str(raw.get("contextId") or ""),
            offer_id=str(raw.get(PROBE_OFFER_ID_KEY) or ""),
        )

    @property
    def could_look(self) -> bool:
        """Whether the gateway read its record and the stream without error."""
        return self.error == ""

    def concerns(self, task_id: str) -> bool:
        """Whether the record's active task is the one being awaited."""
        return self.active and self.task_id == task_id

    @property
    def past_grace(self) -> bool:
        """Whether the active task is older than the gateway's grace."""
        return self.grace_seconds > 0 and self.age_seconds > self.grace_seconds

    def describe(self) -> str:
        """One line for a log or an error, naming what the gateway said."""
        if self.error:
            return f"could not look: {self.error}"
        if not self.active:
            text = "no active task on the record"
            if self.task_id and self.final:
                # A finished task read by id after the relay released it.
                text += (
                    f"; task {self.task_id} final ({self.executor_state or 'state unknown'}, "
                    f"{self.terminal_source or 'source unknown'})"
                )
            return text + self._describe_trace()
        text = f"active task {self.task_id}, executor state {self.executor_state or 'none'}"
        if self.final:
            text += f" (final, {self.terminal_source or 'source unknown'})"
        if self.detached:
            text += ", detached"
        text += f", {self.age_seconds:.0f}s old against a {self.grace_seconds:.0f}s grace"
        if self.submitted_at:
            text += f", submitted at {self.submitted_at}"
        text += self._describe_trace()
        if self.last_post:
            excerpt = self.last_post[:LAST_POST_EXCERPT_CHARS]
            if len(self.last_post) > LAST_POST_EXCERPT_CHARS:
                excerpt += "…"
            text += f"; last post: {excerpt!r}"
        return text

    def _describe_trace(self) -> str:
        """The trace and progress half of :meth:`describe`; empty on a door
        that carried neither."""
        text = ""
        if self.activity is not None:
            text += f"; {len(self.activity)} tool call(s) on the stream"
            if self.activity_dropped:
                text += f" (+{self.activity_dropped} the door did not carry)"
        if self.progress:
            text += f"; progress: {self.progress!r}"
        return text


@dataclass
class Exchange:
    """What one exchange produced: the folded conversation and why it ended."""

    fold: Fold
    outcome: str
    conversation: str
    task_id: str
    # The read route's last answer, when any poll carried one.
    probe: Probe | None = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect, turning it into an ``HTTPError`` instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


# Called with the port of every request that names one, before it is sent;
# returns why it must not go, or None. The harness sets it so that a tunnel
# port another process has taken over gets no request carrying a bearer
# token.
PORT_GUARD: Callable[[int], str | None] | None = None


class PortGuard(urllib.request.BaseHandler):
    """Refuses a request ``PORT_GUARD`` names before anything is sent.

    The refusal is a ``URLError`` over a ``ConnectionRefusedError``, so
    callers classify it as they do a connection that never opened.
    """

    def http_request(self, request: urllib.request.Request) -> urllib.request.Request:
        guard = PORT_GUARD
        port = urllib.parse.urlsplit(request.full_url).port
        if guard is not None and port:
            reason = guard(port)
            if reason:
                raise urllib.error.URLError(ConnectionRefusedError(reason))
        return request


# ProxyHandler({}): the destination is always a loopback port-forward, and
# urllib would otherwise honour http_proxy with no bypass for it. Same
# reasoning as the harness's own opener.
_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}), PortGuard)


def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    """A response's Retry-After in seconds, when it gives a number of them.

    The HTTP-date form is not read: nothing this transport talks to sends it.
    """
    raw = exc.headers.get(RETRY_AFTER_HEADER) if exc.headers is not None else None
    try:
        seconds = float(raw) if raw is not None else None
    except ValueError:
        return None
    return seconds if seconds is not None and seconds >= 0 else None


def _error_detail(exc: urllib.error.HTTPError) -> str:
    """The body of an error answer, or what stopped it arriving.

    The status line and headers are in hand by the time an ``HTTPError``
    exists; the body is read here, and a tunnel that drops before the small
    JSON body completes raises from that read. Raised inside ``_request``'s
    ``HTTPError`` clause, an ``IncompleteRead`` or ``ConnectionResetError``
    is not caught by the sibling clause that maps ``OSError``, so it is
    caught here: the status still decides how the failure is classified,
    and the loss is recorded in place of the detail.
    """
    try:
        return exc.read().decode("utf-8", errors="replace").strip()
    except (OSError, http.client.HTTPException) as lost:
        return f"(error body lost: {type(lost).__name__}: {lost})"


def _request(
    url: str, timeout: float, token: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    """One JSON round trip to the gateway, carrying the door's bearer token.

    Raises:
        InjectUnavailable: The gateway could not be reached, refused the
            token, or answered with something that is not a JSON object.
    """
    data = None
    headers = {AUTHORIZATION_HEADER: BEARER_PREFIX + token}
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = _error_detail(exc)
        if exc.code == 401:
            # Named, because the cause is one thing and the fix is one thing:
            # the token the harness holds is not the token the operator
            # rendered into the Secret beside the door.
            raise InjectUnavailable(
                f"the inject door refused the bearer token ({url}): read it from the "
                f"{DEFAULT_TOKEN_SECRET_HINT}",
                retryable=False,
                answered=True,
            ) from exc
        raise InjectUnavailable(
            f"HTTP {exc.code} from {url}: {detail}",
            retryable=exc.code in RETRYABLE_STATUSES,
            answered=True,
            retry_after=_retry_after(exc),
        ) from exc
    except (OSError, http.client.HTTPException, ValueError) as exc:
        # A ValueError is a body that was not JSON, which the door did
        # answer; it is folded in here as unanswered on purpose, so that the
        # abandon path still looks for a task rather than assuming none.
        raise InjectUnavailable(f"{type(exc).__name__} from {url}: {exc}") from exc
    if not isinstance(body, dict):
        raise InjectUnavailable(
            f"{url} returned non-object JSON: {type(body).__name__}",
            retryable=False,
            answered=True,
        )
    return body


class InjectTask:
    """One task through the gateway's front door: submit once, await its end.

    The submission is held across attempts so a retry that respawned the
    tunnel re-polls the conversation rather than sending the prompt a second
    time; a retry of the POST itself carries the same body and message id,
    which the door dedupes. The conversation is replayed from the start on
    each attempt, so a fold that began again is still complete.
    """

    def __init__(
        self,
        *,
        base_url: str,
        conversation: str,
        prompt: str,
        token: str,
        author: str = DEFAULT_AUTHOR,
        message_id: str = "",
        profile: str = "",
        parameters: dict[str, str] | None = None,
        intent: str = "",
        reply_to: str = "",
        clicked: str = "",
        offer_id: str = "",
        memory_scope: str = "",
    ) -> None:
        # Refused here, before anything is sent: a typo would otherwise cost a
        # lease to learn from the door's 400.
        if intent and intent not in INTENTS:
            raise ValueError(
                f"inject intent {intent!r} is not one the door takes: empty or one of {sorted(INTENTS)}"
            )
        if offer_id and intent != INTENT_CONFIRM:
            raise ValueError(f"an inject offerId goes only with the {INTENT_CONFIRM!r} intent")
        # The same for a click: the door answers each of these with a 400.
        if clicked and (reply_to or intent or profile or parameters):
            raise ValueError("an inject click takes no replyTo, no intent, no profile and no parameters")
        if clicked and not is_option_reply(prompt):
            raise ValueError(
                "the text of an inject click is a fixed option reply ('apply' or 'apply Option <letter>'), "
                f"not {prompt!r}"
            )
        self.base_url = base_url.rstrip("/")
        self.conversation = conversation
        self.prompt = prompt
        # The submit's intent: empty sends a typed message, as every turn was
        # sent before; "confirm" submits it as a confirmed change. Only the
        # opening submit carries it, never a stop or a cancel.
        self.intent = intent
        # The AgentProfile the opening turn is addressed to, and its
        # parameters (profile_hook, #5945); empty sends the turn as any other.
        self.profile = profile
        self.parameters = dict(parameters or {})
        # The task whose relayed report the turn answers (REPLY_TO_FIELD);
        # empty sends the turn under no report, as every turn was sent before.
        self.reply_to = reply_to
        # The planted report that the turn clicks (CLICKED_FIELD); empty sends
        # a typed message, as every turn was sent before.
        self.clicked = clicked
        # The offer a confirm names (OFFER_ID_FIELD); empty sends a confirm
        # naming none, or no confirm at all.
        self.offer_id = offer_id
        # Optional per-invocation memory isolation scope for dev/eval
        # multi-conversation runs (MEMORY_SCOPE_FIELD); empty leaves it unset.
        self.memory_scope = memory_scope
        # The entries of the door's answer to the POST. For a turn that
        # started no task, the gateway's reply is in them.
        self.answer_entries: list[dict[str, Any]] = []
        # Whether the door answered this POST as a repeat of a message id it
        # already had (``deduplicated``, or its durable "already accepted"
        # note); answer_entries is then empty.
        self.deduplicated = False
        # The conversation's session record (its contextId) as the last read
        # the door answered reported it, kept across a transport failure so a
        # caller that has to clean up after the turn still knows its session.
        self.last_context_id = ""
        self.token = token
        self.author = author
        # The backend message id, which the gateway's ingress log joins to the
        # correlationId and the door dedupes on. The run, case and repetition
        # go here, so the audit chain reaches the eval record with nothing
        # added (the A2A owner's ask on the design doc); empty lets the
        # gateway mint one, and then nothing is deduped.
        self.message_id = message_id
        self.task_id = ""
        self.note = ""
        # Why the door started nothing, when it started nothing: one of the
        # REFUSAL_* codes. The note beside it is the gateway's prose.
        self.refusal = ""
        # The gateway's own first-event grace, learned from the preflight
        # read or the submission, and whether the gateway runs on the inject
        # door alone. Neither is a deadline: the grace is the floor under
        # the budget and the yardstick a read's age is measured against.
        self.first_event_grace = 0.0
        self.inject_only = False
        self.backend = ""
        self.submitted_at = 0.0
        # Whether a cancel for this task reached the gateway (the route
        # answered), so a caller's record can say what was sent rather than
        # what was attempted.
        self.cancel_sent = False
        # Whether a POST has been sent that nothing answered: set across the
        # request in submit, so a reply that never arrives leaves it set.
        # recover_task_id reads only then; a door that answered, with a task
        # or a refusal, has nothing to recover.
        self.unanswered_post = False
        # For a turn the gateway queued at the session cap (REFUSAL_QUEUED):
        # the sequence the POST's reply started at, so the wait for the
        # queued turn's task reads the conversation from there, and the
        # queued notice's text. ``line_refusal`` is the post the gateway
        # made instead of starting it (the cap's refusal after the wait, a
        # stop, a restart), when it made one.
        self.queued_after = 0
        self.queued_notice = ""
        self.line_refusal = ""
        # Whether the door answered the cancel that takes this turn out of
        # the session-cap line (leave_line).
        self.left_line = False

    def preflight(self) -> Probe:
        """Read the conversation before anything is started.

        The key is fresh, so the record is empty; what the read returns is
        the gateway's grace and whether it runs on the door alone, which is
        what the budget check and the run's record need before the POST.
        Nothing is minted by asking.

        Raises:
            InjectUnavailable: The gateway could not be reached.
        """
        body = self._poll("", 0, 0)
        probe = Probe.from_body(body) or Probe(error="no probe in the reply")
        if probe.grace_seconds > 0:
            self.first_event_grace = probe.grace_seconds
        self.inject_only = probe.inject_only
        self.backend = probe.backend
        if probe.inject_only:
            _log.info(
                "inject: the gateway runs on the inject door alone (inject-only); "
                "no Discord token or Chat relay is armed"
            )
        return probe

    def live_offer(self) -> Probe | None:
        """One probed read of the conversation. Its :attr:`Probe.offer_id` is
        the live confirm offer: ``""`` for none, or a door that predates the
        field. ``None`` when the answer carried no probe; a probe whose
        :attr:`Probe.could_look` is false saw nothing either, so neither says
        there is no offer.

        Raises:
            InjectUnavailable: The gateway could not be reached.
        """
        return Probe.from_body(self._poll("", 0, 0))

    def submit(self) -> str:
        """POST the prompt and return the task id the gateway started.

        Returns ``""`` when the door started nothing: an author the principal
        map does not know, a submission the gateway could not publish, or a
        message that landed as a steer, a status query or a stop.
        :attr:`refusal` then carries which of those it was and ``note`` the
        gateway's own prose, and the caller decides what it means -- for a
        case's opening turn all of them are infrastructure, because no agent
        ever saw the prompt.

        A task id means the submission is on the bus, not merely that the
        gateway minted one: the door waits for the publish before it answers
        (``TaskObserver.TaskAccepted``), because a task that never reached a
        subject has no terminal to await and would burn the whole budget.

        Raises:
            InjectUnavailable: The gateway could not be reached.
        """
        if self.task_id:
            return self.task_id
        payload: dict[str, Any] = {
            "conversation": self.conversation,
            "author": self.author,
            "text": self.prompt,
        }
        if self.message_id:
            payload["messageId"] = self.message_id
        if self.profile:
            payload["profile"] = self.profile
            if self.parameters:
                payload["parameters"] = self.parameters
        if self.intent:
            payload[INTENT_FIELD] = self.intent
        if self.offer_id:
            payload[OFFER_ID_FIELD] = self.offer_id
        if self.reply_to:
            payload[REPLY_TO_FIELD] = self.reply_to
        if self.clicked:
            payload[CLICKED_FIELD] = self.clicked
        if self.memory_scope:
            payload[MEMORY_SCOPE_FIELD] = self.memory_scope
        self.unanswered_post = True
        try:
            body = _request(
                self.base_url + INJECT_PATH, SUBMIT_TIMEOUT_SECONDS, self.token, payload
            )
        except InjectUnavailable as exc:
            # An HTTP error is the door's answer, and a door that answered
            # with an error started nothing; only a reply that never came
            # leaves a task this side may not know about.
            self.unanswered_post = not exc.answered
            raise
        self.unanswered_post = False
        grace = body.get("firstEventGraceSeconds")
        if isinstance(grace, (int, float)) and grace > 0:
            self.first_event_grace = float(grace)
        # The gateway prefixes the key it was given, and every later GET has
        # to use the prefixed form; adopt what it handed back rather than
        # spelling the prefix here too.
        self.conversation = str(body.get("conversation") or self.conversation)
        self.note = str(body.get("note") or "")
        self.refusal = str(body.get("refusal") or "")
        self.task_id = str(body.get("taskId") or "")
        # A deduplicated answer (the door answering a repeat of a message id
        # from the first submission, in memory or from its durable record)
        # carries the whole transcript, every entry from the start, not this
        # turn's answer. Its entries say nothing about what this message got,
        # so none are kept as its answer.
        self.deduplicated = bool(body.get("deduplicated")) or self.note.startswith(INJECT_MATCHED_NOTE)
        self.answer_entries = (
            [] if self.deduplicated else [entry for entry in body.get("entries") or [] if isinstance(entry, dict)]
        )
        if self.refusal == REFUSAL_QUEUED:
            seqs, notice = [], ""
            for entry in body.get("entries") or []:
                if not isinstance(entry, dict) or not isinstance(entry.get("seq"), int):
                    continue
                seqs.append(entry["seq"])
                if entry.get("kind") == ENTRY_POST and entry.get(ENTRY_REPORT_FIELD) is not True and not notice:
                    notice = str(entry.get("text") or "")
            # A retried POST the door deduped may carry no entries; the
            # first reply's reading stands then.
            if seqs:
                self.queued_after = min(seqs) - 1
                self.queued_notice = notice
        if self.task_id:
            self.submitted_at = time.monotonic()
            if body.get("deduplicated"):
                _log.info(
                    "inject: the door answered a retried POST with the task it had already "
                    "started (%s on %s)",
                    self.task_id,
                    self.conversation,
                )
            else:
                _log.info(
                    "inject: submitted task %s on conversation %s", self.task_id, self.conversation
                )
        else:
            _log.warning(
                "inject: the gateway started no task on %s (%s): %s",
                self.conversation,
                self.refusal or "no refusal code",
                self.note,
            )
        return self.task_id

    def leave_line(self) -> bool:
        """Take a turn the gateway queued at the session cap out of its line.

        The cancel route naming no task, which on a conversation with a
        parked turn is the stop that removes it (routeParked in
        a2a/gateway/session_cap_queue.go). Sent for a queued turn this side
        gave up on, which the gateway would otherwise start later with
        nobody watching. Once: returns whether the door answered, and a
        later call returns the same without sending again. Best effort; a
        failure is logged.
        """
        if self.left_line:
            return True
        url = self.base_url + CONVERSATIONS_PATH + urllib.parse.quote(self.conversation, safe="") + CANCEL_SUFFIX
        payload: dict[str, Any] = {"author": self.author}
        if self.message_id:
            payload["messageId"] = self.message_id + LEAVE_LINE_MESSAGE_ID_SUFFIX
        try:
            _request(url, SUBMIT_TIMEOUT_SECONDS, self.token, payload)
        except InjectUnavailable as exc:
            _log.warning("inject: could not take the queued turn on %s out of the line: %s", self.conversation, exc)
            return False
        self.left_line = True
        _log.info("inject: took the queued turn on %s out of the line", self.conversation)
        return True

    def still_running(self, task_id: str) -> bool:
        """One read: whether the record still holds ``task_id`` as its
        active task and the stream shows it not ended.

        Raises:
            InjectUnavailable: The gateway could not be reached.
        """
        probe = Probe.from_body(self._poll(task_id, 0, 0))
        return probe is not None and probe.could_look and probe.concerns(task_id) and not probe.final

    def released(self, task_id: str) -> bool:
        """One read: whether the gateway looked and ``task_id`` no longer
        holds its record, or its stream shows it ended. A read that could not
        look (no probe, or ``could_look`` false) is not released, so a caller
        waiting for a worker to free stays on the safe side.

        Raises:
            InjectUnavailable: The gateway could not be reached.
        """
        probe = Probe.from_body(self._poll(task_id, 0, 0))
        if probe is None or not probe.could_look:
            return False
        return probe.final or not probe.concerns(task_id)

    def await_working(self, task_id: str, deadline: float) -> Fold:
        """Read ``task_id``'s lifecycle until an executor has it working,
        it ends, or ``deadline`` (``time.monotonic()``) passes.

        Returns the fold of what the reads showed, whose trajectory carries
        the task's ``a2a.status-update`` entries as any exchange's does:
        :attr:`Fold.started` says whether it reached working (or ended), and
        :attr:`Fold.final` whether it ended. Nothing is sent but reads.

        Raises:
            InjectUnavailable: The gateway could not be reached.
        """
        fold = Fold(task_id)
        while True:
            probe = Probe.from_body(self._poll(task_id, 0, 0))
            if probe is not None:
                self._note(fold, task_id, probe)
                if probe.could_look and probe.task_id == task_id and probe.final:
                    fold.mark_terminal(probe.executor_state, probe.terminal_source, probe.reason)
            if fold.started or time.monotonic() >= deadline:
                return fold
            time.sleep(POLL_PAUSE_SECONDS)

    @property
    def refusal_text(self) -> str:
        """Why this task started nothing, for a record: the gateway's own
        post when it refused a queued turn (:attr:`line_refusal`), otherwise
        the reason behind the refusal code (:func:`refusal_detail`), which
        for a queued turn with no post is the line's bound running out."""
        if self.refusal == REFUSAL_QUEUED and self.line_refusal:
            return f"the gateway did not start the turn it had queued, and said so: {self.line_refusal!r}"
        return refusal_detail(self.refusal)

    def await_queued_start(self, deadline: float) -> str:
        """The task a queued turn starts, or ``""`` when it never does.

        For a submission the door answered with :data:`REFUSAL_QUEUED`: the
        gateway parked the turn at the session cap, and when a worker frees
        it runs the turn again, which starts a task on this conversation as a
        chat user's queued turn would. That task is the first ``task`` entry
        after the queued notice. A post with no task before it is the
        gateway saying it will not start the turn (the cap's refusal after
        the line's wait, a stop, a restart): it is kept in
        :attr:`line_refusal` and the wait ends. So does ``deadline``
        (``time.monotonic()``), with neither.

        Raises:
            InjectUnavailable: The gateway could not be reached.
        """
        if self.task_id:
            return self.task_id
        after = self.queued_after
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _log.warning("inject: the queued turn on %s did not start in time", self.conversation)
                return ""
            body = self._poll("", after, remaining, probe=False)
            for entry in body.get("entries") or []:
                if not isinstance(entry, dict) or not isinstance(entry.get("seq"), int):
                    continue
                after = max(after, entry["seq"])
                kind = entry.get("kind")
                text = str(entry.get("text") or "")
                if kind == ENTRY_TASK and entry.get("taskId"):
                    self.task_id = str(entry["taskId"])
                    self.submitted_at = time.monotonic()
                    _log.info(
                        "inject: the queued turn on %s started task %s", self.conversation, self.task_id
                    )
                    return self.task_id
                if (kind == ENTRY_POST and entry.get(ENTRY_REPORT_FIELD) is not True
                        and text != self.queued_notice and QUEUED_NOTICE_MARK not in text):
                    self.line_refusal = text
                    _log.warning(
                        "inject: the queued turn on %s was not started: %s",
                        self.conversation,
                        text[:LAST_POST_EXCERPT_CHARS],
                    )
                    return ""

    def recover_task_id(self) -> str:
        """The conversation's active task id from one read, or ``""``.

        For an exchange whose POST was answered by nobody: the door runs a
        claimed turn on a context the client's disconnect does not cancel,
        so a task can have started that this side never learned the id of,
        and a cancel has to name it. The read route's probe names the
        record's active task. Best effort over the transport that has just
        failed; a read that fails or finds no active task recovers nothing,
        and says so in the log. Nothing is read unless a POST went
        unanswered: a door that refused the submission, or was never sent
        one, started nothing this side does not know about.
        """
        if self.task_id:
            return self.task_id
        if not self.unanswered_post:
            return ""
        try:
            body = self._poll("", 0, 0)
        except InjectUnavailable as exc:
            _log.warning(
                "inject: could not read %s to recover a task id: %s", self.conversation, exc
            )
            return ""
        probe = Probe.from_body(body)
        if probe is None or not probe.active or not probe.task_id:
            _log.info("inject: no active task on %s to recover an id from", self.conversation)
            return ""
        _log.info("inject: recovered task %s on %s from the read", probe.task_id, self.conversation)
        self.task_id = probe.task_id
        return self.task_id

    def await_terminal(
        self,
        task_id: str,
        *,
        deadline: float,
        on_poll: Callable[[Fold], float | None] | None = None,
    ) -> Exchange:
        """Await the terminal of ``task_id`` (:meth:`_await_terminal`), then,
        for a task that ended, read the front door's usage once
        (:meth:`_read_usage`).
        """
        exchange = self._await_terminal(task_id, deadline=deadline, on_poll=on_poll)
        if exchange.outcome in (OUTCOME_TERMINAL, OUTCOME_STREAM_TERMINAL):
            self._read_usage(exchange.fold, task_id, deadline)
        return exchange

    def _await_terminal(
        self,
        task_id: str,
        *,
        deadline: float,
        on_poll: Callable[[Fold], float | None] | None = None,
    ) -> Exchange:
        """Await the terminal of ``task_id``, folding what the relay posts.

        A function of a task id rather than of "the task I submitted", so the
        day a parent task's events name a child's id, awaiting the child is
        this same call.

        Every poll carries ``probe=1``, and the read route's answer is where
        the task's lifecycle comes from and where two classifications are
        made before the deadline: an active task with nothing on its stream
        past the gateway's grace is one no executor took
        (:data:`OUTCOME_NEVER_STARTED`), and a task the stream shows terminal
        before the relay has posted it is finished (:meth:`_finish`, which
        adopts the fold if the relay never posts). At the deadline one more
        read classifies the rest (:meth:`_classify`).
        Nothing is ever sent to find out, because anything sent would be a
        turn.

        Args:
            task_id: The task whose terminal ends the wait.
            deadline: ``time.monotonic()`` instant after which the wait ends
                on the read route's answer. The budget behind it clears the
                floor (:func:`check_budget`).
            on_poll: Called with the fold before the first read and after
                each read that did not end the wait; what it returns caps
                how long the next read may block, in seconds (``None``: the
                usual long poll). The harness's mid-turn stop sends from
                here, and caps the reads so its delay is kept to a second or
                so rather than a long poll's 30 (:mod:`stop_hook`).

        Raises:
            InjectUnavailable: The gateway could not be reached or was lost.
        """
        fold = Fold(task_id)
        after = 0
        probe: Probe | None = None
        poll_cap = on_poll(fold) if on_poll is not None else None
        while True:
            if fold.final:
                return self._ended(fold, task_id, probe)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._classify(fold, task_id, after)
            body = self._poll(task_id, after, remaining if poll_cap is None else min(remaining, poll_cap))
            after, fresh = self._absorb(fold, body, after)
            answered = Probe.from_body(body)
            adopted = False
            if answered is not None:
                probe = answered
                self.last_context_id = answered.context_id or self.last_context_id
                adopted = self._note(fold, task_id, answered)
                if answered.could_look and answered.concerns(task_id) and not fold.final:
                    if answered.final:
                        if not adopted:
                            # The stream's terminal arrived in this read
                            # and its probe carried no trace to adopt; the
                            # settle that follows polls unprobed, so no
                            # later read refreshes it either.
                            fold.note_trace_stale()
                        return self._finish(fold, task_id, after, answered)
                    if answered.executor_state == "" and answered.past_grace:
                        return self._never_started(fold, task_id, answered)
            if on_poll is not None:
                poll_cap = on_poll(fold)
            if fold.final and not adopted:
                # The relay's terminal arrived in this read and its probe
                # carried no trace to adopt: whatever trace the fold holds
                # is an earlier read's, and the marker must say so.
                fold.note_trace_stale()
            if not fresh and not fold.final:
                time.sleep(POLL_PAUSE_SECONDS)

    def _ended(self, fold: Fold, task_id: str, probe: Probe | None) -> Exchange:
        outcome = OUTCOME_NEVER_STARTED if fold.never_started else OUTCOME_TERMINAL
        return Exchange(fold, outcome, self.conversation, task_id, probe)

    def _read_usage(self, fold: Fold, task_id: str, deadline: float) -> None:
        """A probed read for the chain's usage, after the terminal.

        Each executor publishes a turn's usage before its terminal, so a read
        made now carries every turn's; it asks the door for the chain's sums
        (:data:`USAGE_PARAM`), which the per-poll probe leaves out. An answer
        the door marks partial (a link it could not read) is kept but read
        once more, up to :data:`USAGE_READ_ATTEMPTS`, and a later full answer
        replaces it. Made only inside the wait's deadline and bounded by what
        is left of it, so a run already past its budget, or a cancel past its
        settle bound, spends no time on it. Best effort: a read that fails, or
        a door that sends no usage, leaves the counts as they stand. How the
        read went is kept on ``fold.usage_read``; once the door has answered,
        a later attempt that is skipped or fails does not replace that.
        """
        seqs = [e.get("seq") for e in fold.entries]
        after = max((seq for seq in seqs if isinstance(seq, int)), default=0)
        params: dict[str, Any] = {
            "after": after,
            "wait": 0,
            "task": task_id,
            PROBE_PARAM: 1,
            USAGE_PARAM: USAGE_CHAIN,
        }
        url = (
            self.base_url
            + CONVERSATIONS_PATH
            + urllib.parse.quote(self.conversation, safe="")
            + "?"
            + urllib.parse.urlencode(params)
        )
        for _ in range(USAGE_READ_ATTEMPTS):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._note_usage_read(fold, USAGE_READ_SKIPPED)
                return
            timeout = min(remaining, POLL_TIMEOUT_MARGIN_SECONDS + PROBES_PER_POLL * PROBE_BOUND_SECONDS)
            try:
                answered = Probe.from_body(_request(url, timeout, self.token))
            except InjectUnavailable as exc:
                _log.info("inject: could not read the usage of %s after its terminal: %s", task_id, exc)
                self._note_usage_read(fold, USAGE_READ_FAILED)
                return
            if answered is None or not answered.could_look or answered.task_id != task_id:
                self._note_usage_read(fold, USAGE_READ_UNANSWERED)
                return
            fold.usage_read = USAGE_READ_ANSWERED
            if answered.child_addressees is not None:
                fold.child_addressees = answered.child_addressees
            if answered.child_count is not None:
                fold.child_count = answered.child_count
            if answered.children is not None:
                fold.children = answered.children
            if answered.route:
                fold.route = answered.route
            if answered.session_pod_reported:
                fold.session_pod_reported, fold.session_pod = True, answered.session_pod
            if answered.usage is None and answered.child_usage is None and not answered.usage_partial:
                return
            fold.usage = answered.usage
            fold.child_usage = answered.child_usage
            fold.usage_partial = answered.usage_partial
            fold.web_searches = answered.web_searches
            if not answered.usage_partial:
                return
            _log.info("inject: the usage of %s is partial; reading it once more", task_id)

    @staticmethod
    def _note_usage_read(fold: Fold, how: str) -> None:
        """Record how the usage read went, unless the door has answered one."""
        if fold.usage_read != USAGE_READ_ANSWERED:
            fold.usage_read = how

    def _never_started(self, fold: Fold, task_id: str, probe: Probe) -> Exchange:
        """The read showed nothing on the stream past the grace: nobody took it."""
        _log.warning(
            "inject: no executor has touched task %s on %s: %s",
            task_id,
            self.conversation,
            probe.describe(),
        )
        fold.mark_terminal(STATE_FAILED, TERMINAL_SOURCE_NEVER_STARTED, "")
        return Exchange(fold, OUTCOME_NEVER_STARTED, self.conversation, task_id, probe)

    def _note(self, fold: Fold, task_id: str, probe: Probe) -> bool:
        """Record what a read showed of this task's lifecycle and its trace.

        The trace is taken from any read the door answered about THIS task
        (``taskId`` on the probe is the task the read describes: the one the
        poll named, whether or not the record still holds it as active),
        final or not, because the probe carries the whole trace on each read
        and the last one -- the read that showed the terminal, after the
        relay released the task -- is the complete one. The lifecycle is
        taken only while the task is active and not final, as before.

        Returns whether this read's trace was adopted, so a caller whose
        wait ends on this read can tell a trace of this instant from an
        earlier read's (:meth:`Fold.note_trace_stale`).
        """
        adopted = False
        if probe.grace_seconds > 0:
            self.first_event_grace = probe.grace_seconds
        if probe.could_look and probe.task_id == task_id:
            if probe.activity is not None:
                fold.note_activity(probe.activity, probe.activity_dropped, probe.activity_malformed)
                adopted = True
            if probe.progress:
                fold.progress = probe.progress
            # The door sends it on every read, from the record, and a chain
            # only grows, so the latest read about this task is the fullest:
            # kept here so a run whose read after the terminal never lands
            # (the deadline, a transient error) still has it.
            if probe.child_addressees is not None:
                fold.child_addressees = probe.child_addressees
            if probe.child_count is not None:
                fold.child_count = probe.child_count
            if probe.route:
                fold.route = probe.route
            if probe.session_pod_reported:
                fold.session_pod_reported, fold.session_pod = True, probe.session_pod
        if probe.could_look and probe.concerns(task_id) and not probe.final and not fold.final:
            if probe.reached_working:
                # The read shows the latest state; ``working`` may have come
                # and gone between two reads, and it is the state that
                # decides parked from the graded timeout. The gateway says
                # whether it was ever there; it goes on the lifecycle before
                # the state the stream shows now (a repeat is dropped).
                fold.note_executor_state(STATE_WORKING)
            fold.note_executor_state(probe.executor_state)
        return adopted

    def _absorb(self, fold: Fold, body: dict[str, Any], after: int) -> tuple[int, bool]:
        """Fold one ``GET`` reply; return the next ``after`` and whether it had entries."""
        entries = body.get("entries")
        fresh = isinstance(entries, list) and bool(entries)
        if isinstance(entries, list):
            for entry in entries:
                fold.apply(entry)
        # The gateway's own sequence rather than the fold's high-water mark:
        # it keeps counting across the evictions that bound its transcript,
        # and following its number is what stops a poll re-reading entries
        # or stalling on a gap it can never fill.
        last_seq = body.get("lastSeq")
        if isinstance(last_seq, int) and last_seq > after:
            after = last_seq
        elif isinstance(last_seq, int) and last_seq < after:
            # The door's numbering restarted below the cursor: a gateway
            # rolled back to one that numbers each conversation from 1, or
            # that no longer holds it. Its entries are all new to this
            # reader, so read from the start rather than filter them all
            # out as seen. A door that numbers from its serving start never
            # answers below a cursor it issued (#7456).
            after = 0
        # The terminal is answered out of band as well as in the entries, so
        # a reader that arrived after the event still learns it rather than
        # waiting for one that has been and gone.
        terminal = body.get("terminal")
        if isinstance(terminal, str) and terminal and not fold.final:
            fold.mark_terminal(terminal, "", "")
        return after, fresh

    def _classify(self, fold: Fold, task_id: str, after: int) -> Exchange:
        """The deadline read: ask the gateway what its record holds, send nothing.

        One read, and one of six answers. A terminal the fold now has, or
        the stream shows: finished. Nothing on the stream past the grace: no
        executor took it. Only ``submitted`` ever: queued behind the bridge's
        cap for the whole budget, whether or not a cancel is already pending
        on the record -- nothing ran either way, and grading it would put a
        record with no run on it in front of the scorer. Past ``submitted``
        but never ``working``: an executor parked it, and the same holds.
        ``working`` at any point, detached or not: a graded timeout.
        Anything else -- the record no longer holds the task and this side
        never saw a terminal, or the gateway could not look and no earlier
        read saw an executor state either -- cannot be classified. A read
        failure on this one request does not discard what the probed polls
        before it saw: a task working at the last look is working at the
        budget, one only ever queued is queued.
        """
        body = self._poll(task_id, after, 0)
        after, _ = self._absorb(fold, body, after)
        probe = Probe.from_body(body) or Probe(error="no probe in the reply")
        if not self._note(fold, task_id, probe):
            # This read ends the wait whatever it classifies -- a terminal
            # the entries carried, or a graded timeout on the polls before
            # it -- so a trace it could not refresh is an earlier read's,
            # and the persona was still running in between.
            fold.note_trace_stale()
        _log.info(
            "inject: deadline read on %s for %s: %s", self.conversation, task_id, probe.describe()
        )
        if fold.final:
            return self._ended(fold, task_id, probe)
        if not probe.could_look:
            return self._classify_from_the_polls(fold, task_id, probe)
        if not probe.concerns(task_id):
            return Exchange(fold, OUTCOME_UNCLASSIFIED, self.conversation, task_id, probe)
        if probe.final:
            return self._finish(fold, task_id, after, probe)
        if probe.executor_state == "":
            if probe.past_grace:
                return self._never_started(fold, task_id, probe)
            # Inside the grace at the deadline: the budget sat below the
            # floor, which check_budget refuses, so this is a gateway whose
            # reported grace changed under the run. Not classifiable.
            return Exchange(fold, OUTCOME_UNCLASSIFIED, self.conversation, task_id, probe)
        return Exchange(fold, self._deadline_outcome(fold), self.conversation, task_id, probe)

    @staticmethod
    def _deadline_outcome(fold: Fold) -> str:
        """Which of the three deadline outcomes an active task's lifecycle is.

        ``Fold.started`` is the scorer's rung-3 predicate: a fold it grades
        as a deadline is a record the rung accepts, and a fold short of it
        is infrastructure -- queued when the stream never left
        ``submitted``, parked when an executor took it further and never ran
        it.
        """
        if fold.queued_only:
            return OUTCOME_QUEUED
        if not fold.started:
            return OUTCOME_PARKED
        return OUTCOME_DEADLINE

    def _classify_from_the_polls(self, fold: Fold, task_id: str, probe: Probe) -> Exchange:
        """The deadline read could not look: classify from the reads before it.

        Every poll was probed, so the fold holds the lifecycle up to the last
        look, seconds before this one. A one-off KV or stream-read failure on
        the gateway's side is not evidence about the task, and discarding
        what the polls saw would cancel a working task and file the run as
        infrastructure. Never-started needs the record's age, which only the
        probe carries, so a task with no executor state seen stays
        unclassifiable.
        """
        seen = [state for state in fold.executor_states if state]
        if not seen:
            return Exchange(fold, OUTCOME_UNCLASSIFIED, self.conversation, task_id, probe)
        _log.warning(
            "inject: the deadline read on %s could not look (%s); classifying %s from the "
            "%d earlier reads, the last of which saw %s",
            self.conversation,
            probe.error,
            task_id,
            len(seen),
            seen[-1],
        )
        return Exchange(fold, self._deadline_outcome(fold), self.conversation, task_id, probe)

    def _finish(self, fold: Fold, task_id: str, after: int, probe: Probe) -> Exchange:
        """A read showed the task terminal on the stream: wait for the relay.

        Unprobed polls for :data:`FINISHED_SETTLE_SECONDS`, so the relay's
        deliverable and terminal land in the fold in the order a chat user
        would have read them (:data:`OUTCOME_TERMINAL`). If the relay never
        delivers -- it acked the terminal and lost the record write, or the
        pod restarted between the two -- the read's fold is adopted whole:
        the terminal with the source the gateway attributed it to, its
        reason, and the result artifact's text as the deliverable
        (:data:`OUTCOME_STREAM_TERMINAL`). The caller grades an executor's
        terminal and classifies the gateway's as infrastructure; neither is
        cancelled, because nothing is running.
        """
        settle = time.monotonic() + FINISHED_SETTLE_SECONDS
        while not fold.final:
            remaining = settle - time.monotonic()
            if remaining <= 0:
                break
            body = self._poll(task_id, after, remaining, probe=False)
            after, fresh = self._absorb(fold, body, after)
            if not fresh and not fold.final:
                time.sleep(POLL_PAUSE_SECONDS)
        if fold.final:
            return Exchange(fold, OUTCOME_TERMINAL, self.conversation, task_id, probe)
        _log.warning(
            "inject: the relay posted no terminal for %s within %.0fs of the stream's; "
            "adopting the stream's fold: %s",
            task_id,
            FINISHED_SETTLE_SECONDS,
            probe.describe(),
        )
        fold.stream_result = probe.result
        fold.mark_terminal(
            probe.executor_state or STATE_FAILED,
            probe.terminal_source or TERMINAL_SOURCE_EXECUTOR,
            probe.reason,
        )
        return Exchange(fold, OUTCOME_STREAM_TERMINAL, self.conversation, task_id, probe)

    def _poll(self, task_id: str, after: int, budget: float, *, probe: bool = True) -> dict[str, Any]:
        """One blocking GET for whatever is new on the conversation."""
        wait = max(0, min(POLL_WAIT_SECONDS, int(budget)))
        params: dict[str, Any] = {"after": after, "wait": wait}
        if task_id:
            params["task"] = task_id
        if probe:
            params[PROBE_PARAM] = 1
        query = urllib.parse.urlencode(params)
        url = (
            self.base_url
            + CONVERSATIONS_PATH
            + urllib.parse.quote(self.conversation, safe="")
            + "?"
            + query
        )
        # The margin is over what the SERVER was asked to wait, not over the
        # caller's remaining budget: a client timeout should mean the
        # connection died, never that the gateway answered a moment late --
        # and a probed read may also spend the gateway's probe bound twice,
        # before the wait and after one that blocked, on top of the wait.
        timeout = wait + POLL_TIMEOUT_MARGIN_SECONDS
        if probe:
            timeout += PROBES_PER_POLL * PROBE_BOUND_SECONDS
        return _request(url, timeout, self.token)

    def cancel(self, task_id: str = "", *, settle: float | None = None) -> Exchange | None:
        """Stop the conversation's task, and read what the stop found.

        The explicit cancel route, not the stop text. A control action must
        not depend on a phrase list the gateway is free to change, and an ask
        that happened to be the word "stop" would be indistinguishable from
        one. What lands on the bus is the same ``kind: cancel`` envelope the
        text path publishes.

        Sent only after a read has classified the task, never before, and in
        every outcome that leaves an active task: working at the budget (a
        graded timeout), queued or parked for the whole budget, never taken
        by any executor, and a read that could not classify. The classification is
        the read's; nothing here changes it. The cancel names ``task_id`` --
        the id the opening POST was answered with -- so the gateway publishes
        it whether or not its record still holds the task: for a task nobody
        took, the gateway's own never-started heal releases the record on
        this very turn, while the submission is still on the bus, and the
        bridge's durable consumer delivers from the start of the stream, so
        a bridge that binds later within retention would otherwise run the
        stale prompt. The bridge's worker replays the task's ``in`` subject
        before it spawns and answers a cancel it finds there with
        ``canceled-before-start`` and no spawn, the terminal a task still
        queued behind the cap gets too; a cancel that lands after that read
        kills the run inside the bridge's kill grace with a
        ``canceled-by-request`` terminal. Either way the cancel bounds the
        stray run and leaves the record. The terminal that follows, if an executor
        confirms inside ``settle``, is ``canceled`` with the executor's
        reason.

        Returns:
            What the read after the cancel found, when a task id was named
            and ``settle`` is positive: the exchange as it stands at the end
            of the settle, terminal when an executor confirmed inside it and
            otherwise the fold as it was. ``None`` when the cancel itself
            could not be delivered, when there was no task to read, or when
            that read failed. Best effort throughout: a cancel that cannot be
            delivered is logged, because the caller is already abandoning the
            task.
        """
        task_id = task_id or self.task_id
        # Resolved here rather than in the signature, so the module constant
        # is read at call time (a default argument is bound once, at import).
        if settle is None:
            settle = CANCEL_SETTLE_SECONDS
        url = (
            self.base_url
            + CONVERSATIONS_PATH
            + urllib.parse.quote(self.conversation, safe="")
            + CANCEL_SUFFIX
        )
        payload: dict[str, Any] = {"author": self.author}
        if task_id:
            payload["taskId"] = task_id
        if self.message_id:
            payload["messageId"] = self.message_id + CANCEL_MESSAGE_ID_SUFFIX
        try:
            body = _request(url, SUBMIT_TIMEOUT_SECONDS, self.token, payload)
        except InjectUnavailable as exc:
            _log.warning("inject: the cancel for task %s did not land: %s", task_id, exc)
            return None
        # A 200 says the door answered, not that a cancel reached the bus: the
        # gateway refuses a task the conversation never held, one whose
        # history entry predates its correlation ids, and one whose publish
        # failed, and answers each with a posted line. The door reports which
        # as a code beside the flag, so this never matches on that prose --
        # and a caller that recorded "cancel published" on the strength of
        # the 200 would tell a reader a stray run was bounded when it is
        # still running.
        self.cancel_sent = bool(body.get("cancelPublished"))
        if self.cancel_sent:
            _log.info("inject: cancelled task %s on %s", task_id, self.conversation)
        else:
            _log.warning(
                "inject: the door published no cancel for task %s on %s (%s): %s",
                task_id,
                self.conversation,
                body.get("refusal") or "no code",
                body.get("note") or "no note",
            )
        if not task_id or settle <= 0:
            return None
        try:
            return self.await_terminal(task_id, deadline=time.monotonic() + settle)
        except InjectUnavailable as exc:
            _log.warning("inject: could not read what the cancel of %s found: %s", task_id, exc)
            return None


def reset_inject_memory(
    base_url: str,
    token: str,
    *,
    author: str = DEFAULT_AUTHOR,
    memory_scope: str = "",
) -> dict[str, Any]:
    """Clear personal conversational memory for an eval author on the inject door.

    Posts ``{"author": author, "memoryScope": memory_scope}`` (omitting
    ``memoryScope`` when empty) to :data:`MEMORY_RESET_PATH` with the door's
    bearer token.
    """
    payload: dict[str, Any] = {MEMORY_RESET_AUTHOR_FIELD: author}
    if memory_scope:
        payload[MEMORY_SCOPE_FIELD] = memory_scope
    return _request(
        base_url.rstrip("/") + MEMORY_RESET_PATH,
        MEMORY_RESET_TIMEOUT_SECONDS,
        token,
        payload,
    )
