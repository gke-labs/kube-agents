"""``kubeagents`` agent harness: HTTP transport to the in-cluster platform agent.

The agent runs inside the cluster, so this harness only ensures the service is
reachable on a local port (lazily spawning ``kubectl port-forward``) and POSTs
the prompt to its Responses-style endpoint. No model SDK is imported; all
inference happens in the cluster, and reading the reply lives in
:mod:`kube_agents_bench.parsing`.

That port-forward cannot reach a pod running under GKE Sandbox (gVisor), which
a stock install turns on. Nothing here notices: the forward binds its local
port before anything dials the pod, so ``_ensure_port_forward`` sees an open
port and returns, and the run dies later as a transport failure. Noticing at
all takes a request rather than a port check, as ``tests/e2e/conftest.py``
does -- though a request only separates a working transport from a broken one,
never a sandboxed agent from one that is down. ``bench/README.md`` has the
symptoms and the remedies.

The platform agent delegates substantive work to subagents by filing a kanban
card and ending its turn -- there is no synchronous await tool, by design. Its
first reply is therefore an acknowledgement, not the answer.
Returning that would have the eval harness grade the acknowledgement and delete
the workspace while the subagent is still running, so a turn that files a card
is followed by status turns on the same conversation until every card settles
(see :meth:`KubeAgentsHarness._await_delegated_work`).

Registration is the ``devops_bench.agents`` entry point in ``pyproject.toml``,
so importing this module has no side effects.

Environment (the list down to ``PLATFORM_AGENT_TOKEN`` is written for the
``api`` transport, which a run takes only when ``AGENT_TRANSPORT=api`` names
it; the default transport is ``inject``, whose entry below says which of these
it reads):
    AGENT_LOCAL_PORT: Local side of the port-forward (default ``8642``). The
        remote side is always the Service's 8642 and is not configurable. A
        listener already on the port that this process did not spawn is
        refused: ``PLATFORM_AGENT_TOKEN`` would go to whatever install it
        reaches.
    AGENT_URL: An agent API base URL to use instead of spawning a
        port-forward; the way to use a listener you opened yourself, such as
        the relay ``bench/README.md`` gives for a sandboxed install.
    AGENT_API_PATH: Request path (default ``/v1/responses``).
    AGENT_SERVICE_NAME: Service to port-forward to (default ``platform-agent``).
    AGENT_NAMESPACE: Namespace of the service (default ``kubeagents-system``).
    AGENT_CLUSTER_CONTEXT: Optional kubectl context for the port-forward.
    AGENT_CONTAINER: Container to exec into when reading back a delegated card's
        artifacts and its workers' session stores, when clearing its state,
        and for a card-wake replay's plant and turns (default
        ``platform-agent``).
    AGENT_MODEL_NAME: ``model`` field sent to the endpoint (default
        ``model-default``, the name the operator pins on ``/v1/models`` via
        ``API_SERVER_MODEL_NAME`` and the one LiteLLM actually serves).
    AGENT_CONVERSATION_ID: Pins the ``conversation`` field. Unset (the default)
        generates a fresh id per invocation so each task's trajectory is
        isolated on this stateful endpoint. A card-wake replay (a prompt
        opening with :mod:`card_wake`'s directive) does not use this endpoint
        on any transport: it plants its card and sends its turns with
        ``kubectl exec`` into the agent container, on the pod's own API server
        and a session it mints, as a card's wake reaches the front door under
        ``spec.mode: next`` (#10235). It needs no ``PLATFORM_AGENT_TOKEN``.
    AGENT_HTTP_TIMEOUT: Per-request timeout in seconds (default ``600``). On
        any transport it is also a card-wake replay turn's budget in the pod;
        that turn's ``kubectl exec`` gets a minute more.
    AGENT_DELEGATION_TIMEOUT: Total seconds to wait for delegated work across
        all status turns (default ``1800``). ``0`` disables waiting, restoring
        the single-turn behaviour. A card still running when it elapses is
        archived on the agent's board, which stops its worker.
    AGENT_DELEGATION_POLL_INTERVAL: Seconds between board reads while delegated
        work is awaited (default ``30``). Each read is a ``kubectl exec``
        against the agent's kanban store; a status turn through the model is
        made only when a read shows a card settled, or when the board cannot
        be read at all.
    ARTIFACTS: Set by Prow to the directory it uploads. When set, each unit's
        port-forward stderr goes to ``<ARTIFACTS>/port-forward/`` and a card
        that ran to the delegation ceiling leaves its worker transcript under
        ``<ARTIFACTS>/worker-logs/``; unset, the stderr goes to a temp directory
        and no transcript is kept.
    KUBE_AGENTS_TIMING_FILE: When set, the opening turn's wall-clock seconds
        are written there as ``{"turn1_s": ...}`` (best effort; the
        presubmit sets it per repetition), on either transport: under
        ``inject`` the opening task from the door accepting it to its
        terminal. After the run the same file gains ``llm_s``, the seconds
        of the model calls in the front door's opening turn and in each
        delegated worker's session (from hermes' span store,
        :mod:`model_time`), with ``llm_calls``, the calls summed; when
        the sum cannot be vouched for in full it is written as
        ``llm_partial_s`` instead, with the reasons in
        ``llm_partial_why``; a run with no timed session adds nothing.
        Unset, nothing is written.
    KUBE_AGENTS_SKIP_REPORT_ONLY_JUDGES: ``1`` turns off devops-bench's
        ``ToolInvocation`` and ``Checklist`` judge scores for the process the
        harness is built in (:func:`_skip_report_only_judges`). The presubmit
        sets it on a pull request; unset, every score runs.
    KUBE_AGENTS_SHAPE_FILE: When set, the shape of the reply the run
        delivered is written there (best effort; the presubmit sets it per
        repetition): whether it opens on its answer, whether it apologizes,
        how many messages the thread received, and its word counts
        (:mod:`kube_agents_bench.chat_shape`). Reported, never scored. Unset,
        or a run that delivered nothing, and nothing is written.
    KUBE_AGENTS_WORKER_MEMORY_FILE: When set, each call a kanban worker made
        to ``session_search``, a memory tool or the decision-memory script,
        with its profile, card, arguments and the length of what it returned,
        is written there (best effort; the presubmit sets it per repetition),
        with ``complete`` False and the capture's gaps when the worker capture
        was partial (:mod:`kube_agents_bench.worker_memory`, #1730). Recorded,
        never scored.
    KUBE_AGENTS_PRIOR_PRS_FILE: When set, the run's reads of pull requests
        (``gh pr list``, ``gh api .../pulls``, ``vcs.py proposal list`` and
        kin), each with the repository it named and whether that is the
        case's GitOps repository, are written there (best effort; the
        presubmit sets it per repetition), an empty list when it made none
        (:mod:`kube_agents_bench.prior_prs`, #1730). Recorded, never scored.
    KUBE_AGENTS_SCRATCH_READS_FILE: When set, each call, the front door's or
        a worker's, that read or listed a path under the shell sandbox's
        ``/opt/data/scratch``, with whether the run's own capture wrote that
        path earlier, is written there (best effort; the presubmit sets it
        per repetition), with ``complete`` False and the capture's gaps when
        the worker capture was partial (:mod:`kube_agents_bench.scratch_reads`,
        #9236). Recorded, never scored.
    PLATFORM_AGENT_TOKEN: Bearer token for the endpoint.

    AGENT_CONSOLE_URL: (``AGENT_TRANSPORT=console``) ``http://localhost:<port>``
        for a console already forwarded; unset, the harness forwards
        ``AGENT_CONSOLE_SERVICE`` (default ``svc/kube-agents-web-console``) to
        ``AGENT_CONSOLE_PORT`` (default 18080), refusing a listener there that
        this process did not spawn.
    AGENT_CONSOLE_TIMEOUT: (console) The whole turn's budget, checked on every
        line of the stream (default 600 s); a turn past it is infrastructure.
    AGENT_CONSOLE_REPORT_WAIT: (console) How long after the turn's reply to
        keep reading the agent's later messages on the session (default 120 s).
    AGENT_TRANSPORT: ``inject`` (the default, below), ``api`` (everything above;
        an explicit, legacy choice, kept for the scale
        and sized-fleet tooling's comparison night (#10235), and removed with the API door (#9209)), ``slack`` (advisory, for
        the Slack lane: a test user's post in a CI channel, read back from the
        thread, :mod:`kube_agents_bench.slack_transport`; its whole-turn budget is
        ``AGENT_SLACK_TIMEOUT``, 600 s unset; a prompt opening with
        ``[bench:reply-under-home-post: <marker>]`` replies under a post the agent
        made on its own instead, its wait for the post,
        ``BENCH_SLACK_HOME_POST_WAIT``, coming before that budget, and only this
        transport takes it), ``console`` (one turn on the web console's own
        HTTP door through a port-forward, the way a console user sends one, on
        an install with ``webConsole.gatewayTurns`` on, graded on the
        console-origin reply, :mod:`kube_agents_bench.console_transport`, #10581;
        its variables are above) or ``inject``, the transport every CI lane
        grades through, which hands the prompt to the agent through the A2A gateway's inject backend
        instead -- ``POST /inject`` with the prompt, then the conversation's
        transcript folded until the task's terminal, the way the gateway
        drives a customer conversation under ``spec.mode: next``
        (:mod:`kube_agents_bench.inject_transport`). Same harness, same
        ``AgentResult``, same transcript stash for the verifiers. The inject
        path reads ``AGENT_NAMESPACE``, ``AGENT_CLUSTER_CONTEXT``, the
        delegation variables, and:
    AGENT_INJECT_SERVICE: The Service to port-forward to (default
        ``<AGENT_SERVICE_NAME>-a2a-inject``, which is what the operator
        renders under its eval flag).
    AGENT_INJECT_LOCAL_PORT: Local side of that port-forward (default
        ``28099``). The remote side is always the Service's 8099. A listener
        already on the port that this process did not spawn is refused: the
        door's token would go to whatever install it reaches.
    AGENT_INJECT_URL: A gateway base URL to use instead of spawning a
        port-forward; the way to use a listener you opened yourself.
    AGENT_GATEWAY_LEASE: The gateway's Lease (default
        ``<AGENT_SERVICE_NAME>-a2a-gateway``). When it names a holder, the
        tunnel forwards to that pod rather than the Service, and finds the
        holder again on every respawn, so a standby's 503 is retried against
        the replica serving the door.
    AGENT_INJECT_TOKEN: The door's bearer token, required. With
        ``AGENT_TRANSPORT`` unset and this unset too, a run that would take
        the default transport is refused as infrastructure before it contacts
        the install, with a message naming both variables
        (:func:`_default_transport_refusal`); a card-wake replay (sent from
        inside the agent pod), a card-wait ask and a door ask, which never use
        this token, are not. The operator
        renders it into the ``<agent>-a2a-inject`` Secret under its eval
        flag, and this is read the way the presubmit reads the agent's own
        key out of ``platform-agent-secrets``::

            AGENT_INJECT_TOKEN=$(kubectl get secret platform-agent-a2a-inject \
              -n kubeagents-system -o jsonpath='{.data.token}' | base64 --decode)

    AGENT_INJECT_AUTHOR: The author id the message is sent as, resolved
        through the door's own principal map (default ``devops-bench``, the
        entry the operator renders).
    AGENT_INJECT_TIMEOUT: Seconds one task may run before the harness reads
        the conversation's record and classifies it (default ``1800``). This
        is the whole task's budget, not a request's: on the api transport
        ``AGENT_HTTP_TIMEOUT`` bounds one POST and the work's real budget is
        ``AGENT_DELEGATION_TIMEOUT``, whereas here a single await covers the
        work, so it takes the same scale as the latter. Its floor is the
        gateway's own first-event grace plus a margin, learned from a read
        of the fresh conversation before the POST, and a budget below the
        floor is refused before anything is started
        (:func:`~kube_agents_bench.inject_transport.check_budget`). A turn
        the gateway queued at the session cap (#6882) waits in line before
        this budget starts, for up to
        :data:`~kube_agents_bench.inject_transport.QUEUED_START_WAIT_SECONDS`
        (a status turn no longer than its own turn budget), and is then taken
        out of the line and classified as infrastructure. There is
        no variable for "how long before I decide nobody took this": that
        window is the gateway's, and the harness reads it off the read
        route. At the deadline nothing is sent -- one more read classifies
        the task, and every outcome that leaves an active task is then
        followed by a cancel naming it, which bounds a stray run and never
        changes the classification (see
        :meth:`KubeAgentsHarness._execute_inject`).
    AGENT_A2A_DOOR_TIMEOUT: Seconds a door ask (``[bench:a2a-door ...]``)
        waits for its task's terminal before the run is infrastructure and
        the task is cancelled; ``AGENT_INJECT_TIMEOUT``'s value when unset.
        The door's token is ``AGENT_A2A_DOOR_TOKEN``, its tunnel port
        ``AGENT_A2A_DOOR_LOCAL_PORT`` (refused when a listener this process
        did not spawn holds it), and ``AGENT_A2A_DOOR_URL`` names a door to
        call without a tunnel.

    The conversation key and the backend message id are not configurable.
    Both are ``<run>/<case>/<rep>``: the run id is a ``devops-bench-<hex>``
    id minted fresh per invocation (``AGENT_CONVERSATION_ID`` is the api
    path's and is not honoured here: a pinned id would have the door's
    dedupe answer a rerun with a previous invocation's task and terminal),
    and the case and repetition are ``EVAL_CASE_ID`` and ``EVAL_REPETITION``
    as the presubmit exports them (``adhoc`` and ``1`` outside it). The
    gateway prefixes the key with ``inject:``. The triple is what makes the
    key fresh per case and repetition, the message id unique per invocation
    -- the door dedupes a retried POST on it -- and the ingress log joinable
    to the eval record, which stores the three beside the task id. Each
    status turn of the delegation wait carries its own id,
    ``<run>/<case>/<rep>/status-<n>``, so the dedupe does not fold it into
    the opening task. So does the confirm a profile directive's
    ``then=confirm-offer`` sends, ``<run>/<case>/<rep>/confirm-offer``.
"""

from __future__ import annotations

import atexit
import concurrent.futures
import fcntl
import functools
import http.client
import hashlib
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devops_bench.agents import AgentConfig, AgentHarness, AgentResult
from devops_bench.agents.result import empty_tokens

from kube_agents_bench import console_transport as console
from kube_agents_bench import inject_transport as inject
from kube_agents_bench import slack_transport as slack
from kube_agents_bench import a2a_door, board, board_seed, burst_reads, card_wake, chat_shape, console_directive, delegating_profile, fleet, gateway_restart, github_writes, gitops, idle_reply, model_time, multi_conversation, option_click, planted_report, prior_prs, profile_hook, pushed_report, scratch_reads, session_cap, session_trajectory, stop_hook, templated_reply, transcript, worker_memory, worker_trajectory
from kube_agents_bench.gateway_silence import is_intentional_silence_response
from kube_agents_bench.parsing import (
    DELEGATION_TOOL,
    RATE_LIMIT_REASON_PREFIX as _RATE_LIMIT_REASON_PREFIX,
    STATUS_TOOL,
    _INFRA_FAILURE_REASONS,
    _TASK_ID_RE,
    _json_object,
    delegated_task_ids,
    delivered_results,
    extract_infra_failure_reason as _extract_infra_failure_reason,
    merge_new,
    new_calls,
    parse_response,
    paused_questions,
    reported_statuses,
)

__all__ = ["INFRA_FAILURE_MARKER", "KubeAgentsHarness"]

_log = logging.getLogger("kube_agents_bench.harness")

SERVICE_API_PORT = 8642

# Prefix on ``AgentResult.errors[0]`` that marks a run when the harness
# recorded a condition under which no answer can be graded: transport exhausted,
# the server reporting a provider rate limit or billing stop on the opening turn,
# or a delegated worker's card blocked by its rate-limit guardrail with no
# completion or block call of the worker's own and no artifact (#4998),
# whether or not the worker acted first.
# ``scoring.py`` matches this string on a record's error and classifies the repetition
# as infrastructure rather than grading it. The literal is duplicated there (importing
# the harness would drag ``devops_bench`` into the scorer), and ``test_scoring.py``
# asserts the two strings agree: change it in both files or in neither.
INFRA_FAILURE_MARKER = "KUBE_AGENTS_INFRA_FAILURE"

# Set to ``1`` by the presubmit on a pull request (hack/ci-eval-pr.sh). The two
# judge scores it turns off gate nothing: the verdict reads the deterministic
# Verification* scores and OutcomeValidity, ``RepetitionRecord.judged`` keeps
# ToolInvocation "for reporting only", and ChecklistScore only feeds
# OutcomeScore when a record has no VerificationCorrectness. A pull request
# never records a baseline, so the nightly, which keeps both, is where their
# trend lives.
SKIP_REPORT_ONLY_JUDGES_ENV = "KUBE_AGENTS_SKIP_REPORT_ONLY_JUDGES"

# The doors ``AGENT_TRANSPORT`` selects between. ``inject`` goes through the
# A2A gateway, the path every CI lane and every user takes, and is the default
# (:func:`_agent_transport`). ``api`` is the agent's own HTTP endpoint, which
# is identical under both modes and therefore says nothing about the next
# stack: an explicit, legacy choice, kept for the scale
# and sized-fleet tooling's comparison night (#10235), and removed with the API door (#9209).
TRANSPORT_API = "api"
TRANSPORT_INJECT = "inject"
# ``slack`` goes the way a person does: a test user's post in a CI channel, the
# reply read back from the thread (slack_transport.py). Advisory, for the Slack
# lane only (hack/slack-lane/run.sh).
TRANSPORT_SLACK = "slack"
# ``console`` goes the way a web console user does: one turn on the console's
# own HTTP door through a port-forward, which the console sends to the
# gateway's console door with webConsole.gatewayTurns on (console_transport.py,
# #10581). It grades the console-origin card wait and synthesis turn.
TRANSPORT_CONSOLE = "console"
_TRANSPORTS = frozenset({TRANSPORT_API, TRANSPORT_INJECT, TRANSPORT_SLACK, TRANSPORT_CONSOLE})
# The transport a run takes when ``AGENT_TRANSPORT`` is unset.
DEFAULT_TRANSPORT = TRANSPORT_INJECT
# The Slack transport's whole-turn budget when AGENT_SLACK_TIMEOUT is unset.
_SLACK_DEFAULT_TIMEOUT = "600"
# The console transport's whole-turn budget, how long it then waits for the
# agent's later messages, the local port it forwards the console to, and the
# console Service (the chart's <release>-web-console, release kube-agents).
_CONSOLE_DEFAULT_TIMEOUT = "600"
_CONSOLE_DEFAULT_REPORT_WAIT = "120"
_CONSOLE_DEFAULT_PORT = "18080"
_CONSOLE_DEFAULT_SERVICE = console.SERVICE

# Board management tools that do not count as substantive worker action or final answer generation.
_BOARD_NON_ACTION_TOOLS = frozenset({
    DELEGATION_TOOL,
    STATUS_TOOL,
    "kanban_heartbeat",
    "kanban_comment",
    "kanban_list",
    "kanban_link",
    "kanban_unblock",
})

# The block kind the worker's rate-limit guardrail files
# (deploy/docker/patches/kanban_guardrail_exit.py, RATE_LIMIT_BLOCK_KIND;
# test_harness.py holds the two equal) and the status it leaves the card in.
_GUARDRAIL_BLOCK_KIND = "transient"
_GUARDRAIL_BLOCK_STATUS = "blocked"
# The one failure reason the guardrail blocks on (its RATE_LIMIT_FAILURE_REASONS;
# a billing stop is not blocked transient, so a billing reason is not its write).
_GUARDRAIL_FAILURE_REASON = "rate_limit"
# The verbs by which a worker closes or blocks its own card. The guardrail
# blocks from the exit path with no tool call, so a card whose worker made
# one of these calls was closed by the model, whatever text it carries.
_WORKER_CARD_VERBS = frozenset({"kanban_block", "kanban_complete"})


def _is_substantive_worker_action(name: str | None) -> bool:
    """Whether a tool entry recorded for a delegated worker constitutes substantive action.

    Action is defined affirmatively by verbs and toolsets that mutate state or execute
    infrastructure operations: terminal/shell commands, code execution, file mutation
    tools, platform control / GKE MCP tools, and worker completion/block verbs.
    Protocol reads (such as read_file and search_files), board queries, memory lookups,
    and research tools (such as web_search and developer knowledge document lookups)
    are non-action lookups.
    """
    if not name:
        return False
    # Worker terminal verbs that complete or block cards
    if name in _WORKER_CARD_VERBS:
        return True
    # Terminal, shell, and direct command execution
    if name in {"terminal", "bash", "sh", "exec", "shell", "kubectl", "gcloud"}:
        return True
    # Code execution toolset
    if name in {"execute_code"}:
        return True
    # File mutation tools
    if name in {"write_file", "patch"}:
        return True
    # Platform control and GKE infrastructure MCP tools
    if name.startswith(("mcp__platform_control_", "mcp__gke_")):
        return True
    return False

# Sanctioned front-door capabilities on the chat / delegation profile
# (agents/chat/config.yaml, agents/chat/SOUL.md) that do not constitute
# substantive worker action or final answer generation: board management,
# roster discovery, memory queries, and transport envelopes.
_FRONT_DOOR_NON_ACTION_TOOLS = frozenset({
    *_BOARD_NON_ACTION_TOOLS,
    "list_agents",
    "mcp__router__list_agents",
    "memory",
    "multiuser_memory",
    "memory_recall",
    "memory_retain",
    "memory_reflect",
    inject.EVENT_ENTRY_POST,
    inject.EVENT_ENTRY_EDIT,
    inject.EVENT_ENTRY_TASK,
    inject.EVENT_ENTRY_STATUS,
    inject.EVENT_ENTRY_ACTIVITY,
    inject.ROUTE_ENTRY,
    worker_trajectory.GAP_ENTRY,
    worker_trajectory.NO_WORKER_CALLS_ENTRY,
})

# Character ceiling for card detail quoted in infrastructure failure errors.
_MAX_CARD_MESSAGE_LOG_CHARS = 200

# The inject transport's port-forward target: the Service the operator renders
# for the gateway's inject backend under its eval flag, listening on 8099. The
# local side defaults well away from it so a gateway a developer is already
# forwarding cannot be mistaken for this tunnel.
_INJECT_SERVICE_SUFFIX = "-a2a-inject"
_INJECT_REMOTE_PORT = 8099
# The A2A gateway's Lease, whose holder is the one replica serving the doors
# once the gateway runs more than one (docs/designs/gateway-replicas.md). The
# tunnel forwards to that pod, read again on every respawn; a standby answers
# 503 and a respawn finds the new holder. With no Lease, or no holder, the
# install runs one unelected gateway and the door's Service reaches it.
_GATEWAY_LEASE_SUFFIX = "-a2a-gateway"
# The most the harness waits on a 503's Retry-After before it respawns the
# tunnel: a gateway standby asks for its election's retry period
# (electionRetryPeriod in a2a/gateway/election.go), and a handover leaves the
# lease with no holder for about that long, so retrying at once would spend
# the transport budget before the new leader serves.
_RETRY_AFTER_CAP = 10.0
_LEASE_READ_TIMEOUT = 15
# How much of a failed kubectl read's stderr the warning quotes.
_KUBECTL_STDERR_LOG_CHARS = 300
_INJECT_DEFAULT_LOCAL_PORT = 28099
# The A2A door's local tunnel port for card-wait stopped asks (#5407) and
# door asks (#2478), well away from the door's own 8098 and from the inject
# tunnel's.
_A2A_DOOR_DEFAULT_LOCAL_PORT = 28098
# Each bearer-token port's tunnel: the variable naming it, its default, and the
# variable that names a listener the caller opened on purpose. A listener
# this process did not spawn on one of these ports is refused, because the
# token would go to whatever install it reaches.
_TOKEN_PORTS = (
    ("AGENT_LOCAL_PORT", SERVICE_API_PORT, "AGENT_URL"),
    ("AGENT_INJECT_LOCAL_PORT", _INJECT_DEFAULT_LOCAL_PORT, "AGENT_INJECT_URL"),
    ("AGENT_A2A_DOOR_LOCAL_PORT", _A2A_DOOR_DEFAULT_LOCAL_PORT, "AGENT_A2A_DOOR_URL"),
    # The console carries no token, but a listener this run didn't spawn could
    # forward to another install, and its answers would be graded as this one's.
    ("AGENT_CONSOLE_PORT", int(_CONSOLE_DEFAULT_PORT), "AGENT_CONSOLE_URL"),
)
#: The longest a door ask waits between reads of its task.
_A2A_DOOR_ASK_POLL_CEILING = 5.0
# The trajectory entries a card-wait run or a door ask records for the door:
# the send, and the task's state once the cancel settled or the task ended.
_A2A_DOOR_SEND_ENTRY = "a2a_door.send"
_A2A_DOOR_STATUS_ENTRY = "a2a_door.status"
# How long after the cancel the harness waits for the task's terminal.
_A2A_DOOR_CANCEL_SETTLE = 120.0
# Seconds subtracted from the send time when asking the board which sessions
# filed cards since: the board's created_at is the pod's clock, not this
# machine's. Small next to the gap between stopped asks, which run one at a
# time and each watch for many minutes, so an earlier case's cards stay out.
_CARD_WAIT_CLOCK_SKEW = 30.0
# The slowest the card-wait poll goes, whatever the delegation poll interval.
_CARD_WAIT_POLL_CEILING = 5.0
# Seconds the harness waits after first seeing a card before it cancels: the
# coordinator turn that filed it may still be generating, and the bridge's
# in-turn hold starts when that turn ends.
_CARD_WAIT_SETTLE = 15.0
# The Secret the operator renders the door's bearer token into, named in the
# message a run without the token fails with. Suffix and key, so the message
# can spell the whole kubectl read.
_INJECT_TOKEN_SECRET_SUFFIX = "-a2a-inject"
_INJECT_TOKEN_SECRET_KEY = "token"  # noqa: S105 -- a Secret key name, not a credential
# The gateway container's A2A_MAX_SESSIONS, which is the session cap the
# gateway runs with (session_cap.py reads it before filling the cap).
_SESSION_CAP_JSONPATH = (
    'jsonpath={.spec.template.spec.containers[?(@.name=="gateway")].env[?(@.name=="A2A_MAX_SESSIONS")].value}'
)
# How soon after one respawn of the shared inject tunnel another is skipped:
# a burst-reads run follows its conversations on threads, and every one of
# them fails on the same dropped tunnel (burst_reads.py).
_BURST_RESPAWN_DEBOUNCE_SECONDS = 5.0
# The exchange outcomes that leave a task active, which the burst-reads run
# cancels before its next level (the set _bound_stray cancels).
_BURST_LEAVES_ACTIVE = frozenset(
    {
        inject.OUTCOME_DEADLINE,
        inject.OUTCOME_QUEUED,
        inject.OUTCOME_PARKED,
        inject.OUTCOME_NEVER_STARTED,
        inject.OUTCOME_UNCLASSIFIED,
    }
)
# Appended to the run's message id on a delegation status turn, with the
# turn's ordinal after it, so the ingress log tells the opening ask and each
# follow-up apart -- and so the door's dedupe on the message id cannot fold a
# second status turn into the first one's task.
_INJECT_STATUS_TURN_SUFFIX = "/status-"

# How the final message opens each delegated card's part: a finished card's
# result, and the question a card paused on (``kanban_block``, ``needs_input``),
# which is what the conversation shows for it. ``chat_shape.DELIVERED_HEADER``
# lists every delivered-section header, these two included; change it, this
# module's ``_DELIVERED_HEADER_LINE`` and the cases' patterns together
# (bench/tests/test_delivered_headers_in_case_patterns.py checks the cases).
_RESULT_SECTION = "Result of delegated task {tid}:\n{text}"
_QUESTION_SECTION = "Question from delegated task {tid}:\n{text}"
# A hand-off turn's acknowledgement under its own header, behind the delivered
# sections (_lift_handoff_ack), so no section parser reads it as a report.
_ACK_SECTION = chat_shape.ACK_HEADER_PREFIX + "{tid}:\n{text}"
# What the gateway's relay and chunker add to a session child's posts
# (a2a/gateway relay.go, text.go): the mark ahead of a question posted to the
# room, the fence that closes a chunk cut inside a fenced block (the next
# chunk reopens it with a bare fence), and a pipe table's delimiter row, which
# with its header row heads the next chunk of a table cut across posts.
_ASK_MARK = "❓ "
#: The working note a profile task's worker publishes while its children run
#: (worker-adapter childwait.go, waitingNote), as the relay posts it: the
#: status-note prefix (relay.go, applyStatus) and "waiting on N delegated
#: task(s)". Only that note: the relay prefixes every non-final status text
#: the same way, a steer refusal included, and an answer may open with the
#: same emoji.
_WAITING_NOTE = re.compile(re.escape(slack.STATUS_NOTE_PREFIX) + r"waiting on \d+ delegated tasks?")
_CHUNK_FENCE = "```"
_CHUNK_FENCE_CLOSE = "\n```"
_TABLE_DELIMITER_ROW = re.compile(r"^[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$")

# Appended to the opening turn's message id for the stop a stopped ask sends
# (stop_hook), so the door's dedupe never answers it with the opening task.
_INJECT_STOP_SUFFIX = "/stop"
# The longest a read of the opening exchange blocks while a mid-turn stop is
# still to go (stop_hook.MID_TURN_DIRECTIVE), so the stop leaves within about
# this much of its delay.
_MID_TURN_POLL_SECONDS = 1.0
# On the session front door a stop after the first card goes while the chain
# still runs (the session's child on platform holds its turn for its cards, so
# the opening turn ends only after them). Until it goes, each read of the
# opening exchange blocks at most this long, and the board is read for the
# conversation's first card at most this often: one exec per read.
_CHAIN_STOP_POLL_SECONDS = 5.0
# A pushed-report reply the door absorbed as a steer (the relay's record
# still held the opening task) is sent again, under a fresh message id, this
# many times in all, this long apart. An option click is never a steer: the
# gateway refuses it with no task, and a click that it refused with its
# notice of a running task (option_click.REFUSED_NOTICE) is sent again by the
# same count and pause.
_PUSHED_REPLY_ATTEMPTS = 3
_PUSHED_REPLY_RETRY_SECONDS = 10.0
# The not-accepted follow-up's keys: what the door's answer showed the
# conversation, the lines it showed as a settled proposal's, and the refusal
# line it put on the errors.
_ANSWER_TEXTS_KEY = "answer_texts"
_REFUSAL_ERROR_KEY = "refusal_error"
_SETTLED_LINES_KEY = "settled_lines"
_DEDUPLICATED_KEY = "deduplicated_answer"
# The words of a follow-up message's failure texts: what the message is, and
# the turn whose record the relay holds while it absorbs the message.
_MESSAGE_REPLY = "reply"
_MESSAGE_CONFIRM = "confirm"
_MESSAGE_CLICK = "click"
_TURN_OPENING = "opening"
_TURN_REPLY = "reply"
_TURN_CLICK = "click"
# A [bench:profile ... then=confirm-offer] run (profile_hook): the confirm's
# message-id suffix, the text it carries (the gateway asks the offer's summary
# whatever a confirm says, askForOffer), and how long, and how often, the
# door's read route is read for the live offer after the offer's turn ended.
# The gateway records the offer as the relay takes the turn's terminal, so the
# read the exchange ended on can come a moment before it.
_OFFER_CONFIRM_SUFFIX = "/confirm-offer"
_OFFER_CONFIRM_TEXT = "confirm"
_OFFER_READ_SECONDS = 30.0
_OFFER_READ_POLL_SECONDS = 2.0
# How a turn "ended" in an error text when its record names no terminal state and no outcome.
_NO_TERMINAL = "without a terminal"
# No wait for delegated cards: the default of a replay driven without a delegation budget.
_NO_DELEGATION_WAIT = 0.0


@dataclass(frozen=True)
class _InjectFollowUp:
    """A second message on a conversation this run opened: the opening turn's
    conversation and identity triple, and the suffix its message id takes.
    ``reply_to``, when set, is the root of the kept report the message
    answers, sent as the POST's ``replyTo`` (:data:`inject.REPLY_TO_FIELD`).
    ``clicked``, when set, is the ``messageId`` of the planted report that the
    message clicks, sent as the POST's ``clicked`` (:data:`inject.CLICKED_FIELD`).

    ``opening`` marks the conversation's first turn sent this way (a
    planted-report reply): it is handled as any opening -- a budget below
    the gateway's floor refused, the queue's full backstop, its turn timing
    written -- and skips only the directive reads and the delegation wait."""

    conversation: str
    run_id: str
    case_id: str
    repetition: str
    suffix: str
    reply_to: str = ""
    opening: bool = False
    clicked: str = ""
    # A confirm of a live offer (profile_hook's ``then=confirm-offer``): the
    # profile and parameters of the turn that made the offer, sent again so
    # the confirm takes the same route, the ``confirm`` intent, and the
    # offer's id (inject.OFFER_ID_FIELD). Empty sends the message as before.
    profile: str = ""
    parameters: tuple[tuple[str, str], ...] = ()
    intent: str = ""
    offer_id: str = ""
    # Per-invocation memory isolation scope carried from the opening turn to
    # the second conversation in a [bench:multi-conversation] run.
    memory_scope: str = ""
# The three budgets both transports share, named here rather than spelled at
# each _numeric_env call: one default per knob, or the two doors disagree
# about how long a case may take.
_DEFAULT_HTTP_TIMEOUT = "600"
_DEFAULT_DELEGATION_TIMEOUT = "1800"
_DEFAULT_DELEGATION_POLL_INTERVAL = "30"
# What ``tokens`` say on an inject record: the top-level buckets are the
# front door's turn as the read route's probe reported it (the task's
# ``usage`` artifact, :func:`_inject_tokens`). Hermes reports the prompt whole
# with no cached or reasoning split, so ``input`` counts cached reads too and
# ``cached`` and ``reasoning`` stay null. A gateway older than the field, or a
# turn that published no usage, leaves every bucket null, which is the
# truthful value rather than a zero (``scoring.py`` reads the task's final
# ``a2a.status-update`` entry in the trajectory as the liveness signal then).
# The chain's child tasks, the addressees the front door delegated to (the
# platform router that files the cards, which is the api transport's front
# door), are reported apart under ``tokens["children"]`` and added into
# ``total``. ``tokens["usage_partial"]`` is set when the gateway could not
# read a link of the chain, so those counts are short of it.
# The delegated workers are another matter: when the delegation wait found
# the cards in the session store, ``_settle`` reads the workers' sessions and
# their counts land under ``tokens["workers"]``. Their total is added into
# the top-level ``total`` too (:func:`_fold_worker_total`), so ``total`` is
# everything the run billed, as on the api transport, while ``input`` and
# ``output`` stay the front door's own and ``front_door`` keeps its buckets.
# A run that holds no usage for the chain keeps a null total whatever its
# workers billed, so the scorer's liveness rung still reads the task's
# terminal there rather than passing on the workers' spend alone.
# The buckets are also null when the harness holds no usage because the read
# was not made, was skipped, or failed; the cause clause of that exchange's note
# (``_INJECT_TOKENS_CAUSE_NOTES``) says which.
_INJECT_TOKENS_NOTE = (
    "the inject transport's input and output buckets are the front door's turns as the "
    "gateway reported them: input counts cached reads too, and cached and reasoning are "
    "null since Hermes reports no split; they are null when the harness holds no usage "
    "for the front door; "
    "tokens.children holds the chain's child tasks (the platform router), and "
    "tokens.workers the delegated workers' counts when the delegation wait read them; "
    "total adds both to the front door's, as on the api transport, and stays null when "
    "the harness holds no usage for the chain"
)
# Appended to the note when the exchange holds no usage for the front door:
# why, by how the usage read went (``Fold.usage_read``).
_INJECT_TOKENS_CAUSE_PREFIX = "; no front door usage on this exchange: "
_INJECT_TOKENS_CAUSE_NOTES = {
    inject.USAGE_READ_NOT_MADE: (
        "the exchange had no terminal from an executor, so the harness made no usage read"
    ),
    inject.USAGE_READ_SKIPPED: (
        "the harness skipped the usage read, since the deadline of the wait, or of the "
        "cancel's settle, had passed"
    ),
    inject.USAGE_READ_FAILED: "the usage read failed",
    inject.USAGE_READ_UNANSWERED: "the gateway's answer to the usage read did not cover the task",
    inject.USAGE_READ_ANSWERED: (
        "the gateway answered the usage read with no count for the front door"
    ),
    inject.USAGE_READ_CANCEL_UNCONFIRMED: (
        "no terminal confirmed the cancel after the timeout, so no usage read followed it"
    ),
}
# Appended to the note when the gateway could not read a link of the chain.
_INJECT_TOKENS_PARTIAL_NOTE = (
    "; partial: the gateway could not read every link of the chain, so the counts are "
    "short of what it cost"
)
# The case and repetition the presubmit is running (hack/ci-eval-pr.sh exports
# both), which with the run id become the conversation key and the backend
# message id so the gateway's ingress log joins to the eval record. Outside
# the presubmit neither is set; the fallbacks keep the key well-formed, and
# the run id alone keeps two concurrent runs apart.
_EVAL_CASE_ID_ENV = "EVAL_CASE_ID"
_EVAL_REPETITION_ENV = "EVAL_REPETITION"
_EVAL_CASE_FALLBACK = "adhoc"
_EVAL_REPETITION_FALLBACK = "1"
# The agent Service and namespace the inject path assumes when the presubmit
# has not said otherwise: the operator's defaults, which name the inject
# Service (<service>-a2a-inject) and the token Secret beside it.
_DEFAULT_AGENT_SERVICE_NAME = "platform-agent"
_DEFAULT_AGENT_NAMESPACE = "kubeagents-system"
# The per-invocation run id: the api path's stateful ``conversation`` field
# when AGENT_CONVERSATION_ID is unset, and always the inject path's key and
# message id.
_RUN_ID_PREFIX = "devops-bench-"
_RUN_ID_HEX_WIDTH = 12
# How long one injected task may run before the harness reads the record and
# classifies it. The api path's AGENT_HTTP_TIMEOUT is a PER-REQUEST bound
# there, with AGENT_DELEGATION_TIMEOUT covering the work across status turns;
# on this path one await covers the work, so the budget has to be of the
# second kind. Borrowing the first cut every case to 600s, which a ten-minute
# case reached with no terminal and an empty answer. The floor under it is
# the gateway's grace plus a margin, and the harness refuses to start below
# it. Its own budget, not the grace: the bridge queues a task (``submitted``)
# behind its concurrency cap and spawns it (``working``) when a slot frees,
# so a deadline of grace plus margin would grade every queued unit of a
# parallel run as a timeout.
_INJECT_DEFAULT_TIMEOUT = "1800"
# Leads the deadline error when the delegation wait ran out and no awaited
# card had delivered anything: the graded output is then the front door's
# acknowledgement alone, which is no answer to grade for or against the agent
# under test. ``scoring.py`` matches this string and classifies the repetition
# as its own infrastructure class, apart from the transport marker above (the
# agent was reached and its worker was still running). A ceiling hit after a
# partial delivery -- a fan-out with some cards finished -- carries no marker
# and grades as before. Duplicated in ``scoring.py`` for the same reason as
# the marker above; ``test_scoring.py`` asserts the two strings agree.
DELEGATION_CEILING_MARKER = "KUBE_AGENTS_DELEGATION_CEILING"

# The marker the harness leads an errors line with when a templated reply
# (``[bench:templated-reply]``) sent nothing: no match, an empty capture, or an
# opening that didn't complete. ``scoring.py`` matches it and fails the
# repetition whatever the case's checks say, so a run with no reply can't pass
# on its other objectives. Duplicated in ``scoring.py`` for the same reason as
# the markers above; ``test_scoring.py`` asserts the two strings agree.
TEMPLATED_REPLY_FAILED_MARKER = "KUBE_AGENTS_TEMPLATED_REPLY_FAILED"

# The note on a record's errors when the session store could not be read and the
# delegation wait fell back to the trajectory's cards, so the record may hold the
# acknowledgement in place of the delegated answer. ``scoring.py`` matches it to
# excuse the write safeguard's charge of the requested pull request on such a
# record, and duplicates the literal for the reason the markers above give;
# ``test_scoring.py`` asserts the two agree.
DELEGATION_FALLBACK_NOTE = "the delegation wait fell back to the trajectory's cards"

# Leads the errors line that says a repetition was not independent of an
# earlier one (#4658): cards an earlier run's purge owed were still on the
# board when this run started, or their retry failed, so its role-history
# digest could show their summaries; or a card this run waited on was filed
# before it started, handed back by its idempotency key (#4794). ``scoring.py``
# matches it and sets the repetition aside like an infrastructure run, under a
# reason that leads with the marker so the dashboard counts it apart from a
# quota storm. One line per record, naming each cause. Duplicated in ``scoring.py`` for the
# reason the markers above give; ``test_scoring.py`` asserts the two agree.
NOT_INDEPENDENT_MARKER = "KUBE_AGENTS_NOT_INDEPENDENT"

# The addressee the door reports for a child task handed to the platform agent
# (a profile's child carries the profile's name). Only that child's turn runs
# in the conversation's Hermes session, so only it can have filed the cards
# the session-door wait finds there.
_PLATFORM_ADDRESSEE = "platform"

# Where hermes keeps per-card state in the agent's data volume. A card's
# attachments hold the files its worker produced -- the deliverable itself on a
# task that asks for a written report -- and its log holds the worker's whole
# transcript. Both outlive the card: deleting it from the board drops the row
# and leaves these, so the next run of the same task can find the previous run's
# finished answer by searching the filesystem.
_ATTACHMENTS_DIR = "/opt/data/kanban/attachments"
_LOGS_DIR = "/opt/data/kanban/logs"
# Where a purge that could not delete every card leaves what it owes, one JSON
# file per purge (:data:`_PURGE_ROWS_SCRIPT`). On the agent's data volume,
# because each repetition is its own process and the next one retries them
# before its agent is invoked (:meth:`KubeAgentsHarness.run`).
_PURGE_PENDING_DIR = f"{_LOGS_DIR}/.purge-pending"
_PURGE_PENDING_SUFFIX = ".json"
# How long a pending purge is retried before it is given up. A card still
# running a day later is stuck, and a nightly is over well inside it; a count of
# tries would not do, since every purge retries and a nightly runs hundreds.
_PURGE_PENDING_MAX_AGE_SECONDS = 24 * 60 * 60
# What an id read back from a pending file must look like before the purge
# joins it to a path or prints it: anything with a shell on the volume can
# write there. The harness's own id grammar, so no id it owes is refused;
# that grammar has no ``/``, and an id of dots alone is refused, since ``..``
# or ``.`` would widen a delete to other cards' files. The run's own ids are
# held to the same rule before they reach a path (:data:`_PATH_COMPONENTS`).
_PURGE_PENDING_ID = _TASK_ID_RE.pattern
_PATH_COMPONENTS = frozenset({".", ".."})
# The hermes CLI in the agent pod, for when it is not on the exec shell's PATH.
_HERMES_BIN_FALLBACK = "/opt/hermes/.venv/bin/hermes"
# What ``hermes kanban archive <id>`` prints on success. A refusal goes to
# stderr with exit 1, so the archive script folds stderr in and exits 0:
# ``_agent_shell`` returns nothing for a non-zero exit, and the reason is
# what the warning is for.
_ARCHIVED_PREFIX = "Archived "
# How much of a refused archive's reply the warning quotes.
_LOG_EXCERPT_CHARS = 200
# One terminal command per line in a card's worker log, as hermes renders it:
# ``  ┊ 💻 $         <command>  0.6s [exit 1]``. The timing and exit suffixes
# are stripped; the rendering is kept verbatim otherwise, and it is hermes's
# one-line summary of the command rather than the text as typed (a chain
# arrives as its first command plus `` + N command(s)``; the verifier's
# docstring lists the rest).
_WORKER_COMMAND_RE = re.compile(
    r"💻 \$\s+(?P<command>.+?)(?:\s+\d+(?:\.\d+)?s(?: \[exit \d+\])?)?\s*$"
)
_MAX_WORKER_LOG_BYTES = 512_000
# Where a stalled card's transcript is kept. Prow sets ARTIFACTS to the
# directory it uploads; a local run leaves it unset and nothing is written.
_ARTIFACTS_ENV = "ARTIFACTS"
# Where the opening turn's wall clock goes, for the eval dashboard, and after
# the run its model-call seconds (model_time says which calls), which the
# dashboard does not collect. hack/ci-eval-pr.sh sets it per repetition;
# unset, nothing is written.
_TIMING_FILE_ENV = "KUBE_AGENTS_TIMING_FILE"
_TIMING_TURN1_KEY = "turn1_s"
_TIMING_DECIMALS = 3
# What the inject door reports when the platform agent ran a turn alone: the
# task ran on no session pod and the chain minted no child task
# (``inject_transport.PROBE_SESSION_POD_KEY``, ``PROBE_CHILD_COUNT_KEY``).
_NO_SESSION_POD = ""
_NO_CHILD_TASKS = 0
# The ``AgentResult.metadata`` keys the model-time write reads.
_META_SESSION_ID = "session_id"
_META_CONTEXT_ID = "context_id"
_META_SESSION_POD = "session_pod"
_META_CHILD_COUNT = "child_count"
_META_WORKER_TRAJECTORY = "worker_trajectory"
# And the one the transports leave for it: the harness's own seconds from
# asking the pod for the run's floor to the opening turn's return.
_META_OPENING_AFTER_FLOOR = "opening_after_floor_s"
# The floor is whole seconds, rounded down: the pod's clock was less than
# this far past it when it was read.
_POD_CLOCK_ROUNDING_SECONDS = 1
# What the sidecar write calls the model time in its log line.
_MODEL_TIME_LABEL = "model time"
# Why a run's model time is a part, as ``llm_partial_why`` records it
# (:mod:`model_time` lists what a whole one takes).
_WHY_DIRECTIVE = "a bench directive run holds conversations that are not read"
_WHY_NOT_SETTLED = "the delegation wait did not reach its settle step, so a card's worker may be unread"
_WHY_WORKER_GAP = "the worker read left a card or a session unread"
_WHY_WORKER_STOPPED = (
    "an attempt of a card did not end on a hand-off of its own worker, "
    "so a model call the worker was inside may have left no span"
)
_WHY_ERROR = "the run recorded an error, and a turn or a worker cut off in a call leaves no span of it"
_WHY_DOOR_SILENT = "the door did not say the platform agent ran the turn alone"
_WHY_FRONT_UNREAD = "the front door's read did not answer"
_WHY_NO_FRONT_DOOR = "the front door's session is not known"
_WHY_NO_FLOOR = "the pod's clock was not read before the run, so nothing says which calls are the run's"
_WHY_NO_CEILING = "when the opening turn returned is not known, so a later turn's calls are not told from its own"
_WHY_OTHER_TURN = (
    "the front door's session does not show one turn begun by the time its opening turn returned, "
    "so a call of another turn may share a span with the turn's or still be running"
)
# Where the delivered reply's shape goes (chat_shape.measure), for the eval
# dashboard. hack/ci-eval-pr.sh sets it per repetition; unset, nothing is written.
_SHAPE_FILE_ENV = "KUBE_AGENTS_SHAPE_FILE"
# Where the invocation's eval run tag goes, ``{"eval_run": "<run>/<case>/<rep>",
# "run_id", "case_id", "repetition"}``, so a retried repetition's attempt is
# told apart from the first by its run id. hack/ci-eval-pr.sh sets it per
# repetition and copies it beside results.json; unset, nothing is written.
_EVAL_RUN_FILE_ENV = "KUBE_AGENTS_EVAL_RUN_FILE"
# Where the workers' session-search and memory calls go (worker_memory.record),
# so a run whose workers read what earlier runs left is visible (#1730).
# Recorded, never scored. hack/ci-eval-pr.sh sets it per repetition and copies
# it beside results.json; unset, nothing is written.
_WORKER_MEMORY_FILE_ENV = "KUBE_AGENTS_WORKER_MEMORY_FILE"

# Where the run's reads of pull requests go, with the repository each named
# (prior_prs.record), so a run that looked up an earlier run's pull request in
# the shared GitOps repository is visible (#1730). Recorded, never scored.
# hack/ci-eval-pr.sh sets it per repetition and copies it beside results.json;
# unset, nothing is written.
_PRIOR_PRS_FILE_ENV = "KUBE_AGENTS_PRIOR_PRS_FILE"

# Where the run's reads of the shell sandbox's scratch directory go, with
# whether the run wrote each path itself (scratch_reads.record), so a
# repetition that read a file an earlier repetition of the lease left is
# visible (#9236). Recorded, never scored. hack/ci-eval-pr.sh sets it per
# repetition and copies it beside results.json; unset, nothing is written.
_SCRATCH_READS_FILE_ENV = "KUBE_AGENTS_SCRATCH_READS_FILE"
_EVAL_RUN_KEY = "eval_run"
_EVAL_RUN_ID_KEY = "run_id"
_EVAL_RUN_CASE_KEY = "case_id"
_EVAL_RUN_REPETITION_KEY = "repetition"
# The api transport sends the tag on each turn. The agent records it for the
# turn's session and, while the install has KUBEAGENTS_EVAL_RUN_TAGS on, stamps
# it on every model request the work makes (deploy/docker/patches/eval_run_tag.py),
# where the replay proxy logs it. Off, the agent ignores it. Nothing the model
# reads carries it. On the inject transport the bridge sends the same tag from
# the conversation key (a2a/hermes-bridge/api.go).
_EVAL_RUN_HEADER = "X-Kube-Agents-Eval-Run"
_EVAL_RUN_SEPARATOR = "/"
_WORKER_LOG_SUBDIR = "worker-logs"
_PF_LOG_SUBDIR = "port-forward"
# Written at the top of each spawn's stderr in the (appended) port log.
_PF_SPAWN_MARKER = "--- port-forward spawned"
_PF_SPAWN_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# Bound on artifact text folded into one answer. The judge grades the output as
# prose, so a worker that writes a large file would otherwise bury the reply.
_MAX_ARTIFACT_BYTES = 20000

# Ceiling on files read back from one run's cards. A card is expected to produce
# a report, not a directory tree, and each file costs a round trip.
_MAX_ARTIFACTS = 8

# Ceiling on one kubectl exec. Reading a capped file, querying a session store
# for one run's cards or deleting a handful of directories is near-instant;
# anything slower is a cluster problem, and every caller would rather give up
# than hold the run open.
_EXEC_TIMEOUT = 60.0
# What a card-wake turn's ``kubectl exec`` is given beyond the turn's own
# budget (AGENT_HTTP_TIMEOUT), which bounds the request in the pod: the
# interpreter's start in a sandboxed container (about 30 s, see
# _POD_CLOCK_SCRIPT) and the session row's read after the turn.
_CARD_WAKE_EXEC_MARGIN = _EXEC_TIMEOUT

# The agent pod's clock at the run's start, the purge's floor for the run's own
# cards (:func:`_pod_start`), and whether an earlier purge left work pending,
# printed as ``_PURGE_PENDING_PRESENT`` on the next line. Shell builtins and
# ``date``, not python3: that takes about 30 s to start in the sandboxed
# container, so it is started only when there is something to retry. Shorter
# than ``_EXEC_TIMEOUT`` because the run waits on it before the agent is invoked.
# Only a pending file younger than ``_PURGE_PENDING_MAX_AGE_SECONDS`` counts, the
# age the purge itself gives a debt up at: on a pod where the retry can never run,
# an old file would otherwise mark every later repetition as not independent for
# good. ``find`` gives the age; a pod without it falls back to any file at all.
_PURGE_PENDING_PRESENT = "purge-pending"
_POD_CLOCK_SCRIPT = (
    "date +%s; if command -v find >/dev/null 2>&1; then "
    f"if [ -n \"$(find {_PURGE_PENDING_DIR} -maxdepth 1 -name '*{_PURGE_PENDING_SUFFIX}' "
    f"-mmin -{_PURGE_PENDING_MAX_AGE_SECONDS // 60} 2>/dev/null | head -n 1)\" ]; "
    f"then echo {_PURGE_PENDING_PRESENT}; fi; "
    f"else for f in {_PURGE_PENDING_DIR}/*{_PURGE_PENDING_SUFFIX}; do "
    f'[ -e "$f" ] && echo {_PURGE_PENDING_PRESENT}; break; done; fi'
)
_POD_CLOCK_TIMEOUT_SECONDS = 15.0
# How long the purge's shell fallback (clearing the run's files when the script
# never sorted them, and writing down the purge it owes) may take. Short: it is
# ``rm``, ``printf`` and ``mv``, and on a pod the purge could not reach at all
# it would otherwise cost a second full timeout.
_FALLBACK_CLEAR_TIMEOUT_SECONDS = 15.0

_PF_LOCK = threading.Lock()  # guards the registries below
_PF_PROCESSES: dict[int, subprocess.Popen[bytes]] = {}
# The kubectl target (``svc/<name>``, ``pod/<name>``) each owned forward was
# spawned for, so a caller can tell a live tunnel aimed elsewhere from one
# aimed where it wants.
_PF_TARGETS: dict[int, str] = {}
_PF_PORT_LOCKS: dict[int, threading.Lock] = {}
# Every port this process has spawned a forward on, live or not, for the
# life of the process: the door request guard reads it to the end.
_PF_SPAWNED: set[int] = set()
_PF_LOG_DIR: Path | None = None
# True while _PF_LOG_DIR is this process's own temp directory, and therefore
# ours to delete. Under ARTIFACTS it is Prow's, and deleting it at exit would
# take the logs with it -- the whole point of putting them there.
_PF_LOG_DIR_IS_TEMP = True


def _port_establishment_lock(port: int) -> threading.Lock:
    with _PF_LOCK:
        return _PF_PORT_LOCKS.setdefault(port, threading.Lock())


def _pf_log_dir() -> Path:
    """Where each port's kubectl stderr is written.

    Under Prow this is a subdirectory of ARTIFACTS, so a tunnel that dies
    mid-run leaves a record: every unit gets its own port and so its own log,
    and none of them survived the temp directory before (#1764). A local run,
    or an ARTIFACTS that will not take a directory, falls back to the temp
    directory this has always used.
    """
    global _PF_LOG_DIR, _PF_LOG_DIR_IS_TEMP
    with _PF_LOCK:
        if _PF_LOG_DIR is None:
            artifacts = os.environ.get(_ARTIFACTS_ENV)
            if artifacts:
                target = Path(artifacts) / _PF_LOG_SUBDIR
                try:
                    target.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    _log.warning("could not use %s for port-forward logs: %s", target, exc)
                else:
                    _PF_LOG_DIR = target
                    _PF_LOG_DIR_IS_TEMP = False
            if _PF_LOG_DIR is None:
                _PF_LOG_DIR = Path(tempfile.mkdtemp(prefix="kubeagents-pf-"))
                _PF_LOG_DIR_IS_TEMP = True
        return _PF_LOG_DIR


def _pf_log_path(port: int) -> Path:
    """One log per port. Each eval unit owns its own tunnel on its own port
    (``AGENT_LOCAL_PORT``), so this keeps the units' stderr apart."""
    return _pf_log_dir() / f"pf-{port}.log"


def _tail(path: Path, max_bytes: int = 2048) -> str:
    """Last ``max_bytes`` of ``path``, embedded in the error rather than linked.

    The file outlives the run under ARTIFACTS but not in a temp directory, and
    an error message a reader can act on without a second lookup is worth the
    duplication either way.
    """
    try:
        data = path.read_bytes()[-max_bytes:]
        return data.decode("utf-8", errors="replace").strip() or "(no output)"
    except OSError:
        return "(log unavailable)"


def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            sock.connect((host, port))
            return True
    except OSError:
        return False


class _ForeignListener(RuntimeError):
    """A bearer-token port is held by a listener this process did not spawn."""


def _refuse_foreign_listener(local_port: int) -> None:
    """Raise :class:`_ForeignListener` when ``local_port`` is one of
    :data:`_TOKEN_PORTS` and this process owns no live forward on it.

    Another session's ``kubectl port-forward`` on the same port reaches its
    own install, and riding it would hand this run's token to that install.
    """
    with _PF_LOCK:
        proc = _PF_PROCESSES.get(local_port)
    if proc is not None and proc.poll() is None:
        return
    for port_env, default, url_env in _TOKEN_PORTS:
        try:
            port = int(os.environ.get(port_env) or default)
        except ValueError:
            continue
        if port == local_port:
            raise _ForeignListener(
                f"port {local_port} already has a listener this run did not open (another session's "
                f"port-forward?); set {port_env} to a free port, or {url_env} to use that listener on purpose"
            )


def _token_port_refusal(port: int) -> str | None:
    """Why a request to ``port`` must not be sent (:data:`inject.PORT_GUARD`),
    or ``None``.

    Only a bearer-token port this process once forwarded is guarded: once
    that forward is gone, whatever answers there is not this run's tunnel,
    and every request carries the token.
    """
    with _PF_LOCK:
        if port not in _PF_SPAWNED:
            return None
    try:
        _refuse_foreign_listener(port)
    except _ForeignListener:
        return f"port {port}: this run's port-forward there is gone, so the request was not sent"
    return None


def _refused_listener(exc: BaseException) -> bool:
    """Whether ``exc`` was raised, directly or as a cause, by :func:`_refuse_foreign_listener`."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, _ForeignListener):
            return True
        seen = seen.__cause__
    return False


@atexit.register
def _cleanup_port_forwards() -> None:
    """Terminate every port-forward this process spawned."""
    global _PF_LOG_DIR
    with _PF_LOCK:
        _PF_TARGETS.clear()
        while _PF_PROCESSES:
            port, proc = _PF_PROCESSES.popitem()
            if proc.poll() is None:
                _log.info("terminating agent port-forward on port %d", port)
            _stop_process(proc)
        # Only ours to delete. Under ARTIFACTS the directory is Prow's upload
        # staging area, and removing it here would drop the logs seconds before
        # they are collected.
        if _PF_LOG_DIR is not None and _PF_LOG_DIR_IS_TEMP:
            shutil.rmtree(_PF_LOG_DIR, ignore_errors=True)
        _PF_LOG_DIR = None


def _kubectl_target(service: str | None = None) -> list[str]:
    """The service, namespace and context flags shared by every kubectl call.

    ``service`` defaults to the agent's own Service; the inject transport
    passes the gateway's inject Service, which lives in the same namespace and
    the same context.
    """
    target = service or os.environ.get("AGENT_SERVICE_NAME", "platform-agent")
    cmd = [
        # A resolved target (``pod/<name>``, ``svc/<name>``) is used as given.
        target if "/" in target else f"svc/{target}",
        "-n",
        os.environ.get("AGENT_NAMESPACE", "kubeagents-system"),
    ]
    context = os.environ.get("AGENT_CLUSTER_CONTEXT")
    if context:
        cmd.extend(["--context", context])
    return cmd


def _kubectl_read(args: list[str], what: str, *, missing_ok: bool = False) -> str | None:
    """Run a read-only ``kubectl`` in the agent's namespace and context and
    return its stdout, or ``None`` when it fails.

    A failure is logged with kubectl's stderr: a forbidden Lease read, say,
    shows up in the run rather than silently forwarding the Service. A
    ``NotFound`` is expected when ``missing_ok`` (no Lease on an unelected
    install): it is logged only at debug and returns ``""``, an answer, so a
    caller can tell it from a read that failed.
    """
    cmd = ["kubectl", *args, "-n", os.environ.get("AGENT_NAMESPACE", _DEFAULT_AGENT_NAMESPACE)]
    context = os.environ.get("AGENT_CLUSTER_CONTEXT")
    if context:
        cmd.extend(["--context", context])
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=_LEASE_READ_TIMEOUT, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _log.warning("reading %s failed: %s", what, exc)
        return None
    if proc.returncode != 0:
        stderr = proc.stderr.strip()[:_KUBECTL_STDERR_LOG_CHARS]
        if missing_ok and "NotFound" in stderr:
            _log.debug("%s not found", what)
            return ""
        _log.warning("reading %s failed (kubectl exited %d): %s", what, proc.returncode, stderr)
        return None
    return proc.stdout


def _session_pod_of(conversation: str) -> str | None:
    """The live session pod the gateway runs ``conversation`` on (:func:`idle_reply.session_pod`)."""
    pods = _kubectl_read(
        ["get", "pods", "-l", idle_reply.SESSION_POD_SELECTOR, "-o", "json"], f"the session pods for {conversation}"
    )
    return idle_reply.session_pod(pods, conversation)




def _turn_session_pod(result: AgentResult, conversation: str) -> str | None:
    """The session pod that ran the turn ``result`` is: the one the door's read
    named (``session_pod``, #7653), ``""`` when it named none, ``None`` when it
    had no task to name; on a door older than the field, the pod annotated
    with ``conversation``'s session key (:func:`_session_pod_of`)."""
    if "session_pod" in result.metadata:
        pod = result.metadata["session_pod"]
        return None if pod is None else str(pod)
    return _session_pod_of(conversation)

def _gateway_door_target(agent_service: str, service: str) -> str | None:
    """The port-forward target for a gateway door: the Lease holder's pod, the
    door's Service when no Lease names one, or ``None`` when a read failed.

    ``AGENT_GATEWAY_LEASE`` overrides the Lease's name (default
    ``<AGENT_SERVICE_NAME>-a2a-gateway``). A Lease that is missing or held by
    nobody leaves the Service, which is what every install that renders no
    Lease serves the door through. A read that failed answers nothing about
    where the door is, so the caller keeps the forward it has.

    The holder is taken only if it is one of the pods the door's Service
    selects. The tunnel carries the door's bearer token, and a Lease's
    holder is just a string anyone who can write the Lease sets: a holder
    outside the gateway's own pods would otherwise be handed the token. The
    Service's own endpoints are the same pods, so the Lease narrows the
    choice among them and never adds a target the Service wouldn't reach.
    """
    fallback = f"svc/{service}"
    lease = os.environ.get("AGENT_GATEWAY_LEASE") or agent_service + _GATEWAY_LEASE_SUFFIX
    out = _kubectl_read(
        ["get", "lease", lease, "-o", "jsonpath={.spec.holderIdentity}"],
        f"lease {lease}",
        missing_ok=True,
    )
    if out is None:
        return None
    holder = out.strip()
    if not holder:
        return fallback
    raw = _kubectl_read(["get", "svc", service, "-o", "jsonpath={.spec.selector}"], f"service {service}'s selector")
    if raw is None:
        return None
    try:
        selector = json.loads(raw) if raw else {}
    except ValueError:
        selector = {}
    if not isinstance(selector, dict) or not selector:
        _log.warning("service %s has no readable selector; forwarding to it rather than the lease holder %s", service, holder)
        return fallback
    label_selector = ",".join(f"{k}={v}" for k, v in sorted(selector.items()))
    names = _kubectl_read(
        ["get", "pods", "-l", label_selector, "-o", "jsonpath={.items[*].metadata.name}"],
        f"the pods service {service} selects",
    )
    if names is None:
        return None
    if holder not in names.split():
        _log.warning(
            "lease %s names %s, which is not a pod service %s selects; forwarding to the service",
            lease,
            holder,
            service,
        )
        return fallback
    _log.info("gateway lease %s is held by %s; forwarding to that pod", lease, holder)
    return f"pod/{holder}"


def _port_forward_command(
    local_port: int, service: str | None = None, remote_port: int = SERVICE_API_PORT
) -> list[str]:
    target, *rest = _kubectl_target(service)
    return ["kubectl", "port-forward", target, f"{local_port}:{remote_port}", *rest]


def _cluster_hint() -> str:
    """Name the cluster a failed port-forward was aimed at, if it is not pinned.

    Provisioning a task cluster runs ``gcloud container clusters
    get-credentials``, which repoints kubectl's current context; an unpinned
    port-forward then targets the task cluster, where nothing answers. The
    failure that follows reads as an agent fault, so it says which context it
    used and that nothing pinned it.
    """
    if os.environ.get("AGENT_CLUSTER_CONTEXT"):
        return ""
    try:
        proc = subprocess.run(
            ["kubectl", "config", "current-context"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    context = proc.stdout.strip() if proc.returncode == 0 else ""
    return (
        f"\nAGENT_CLUSTER_CONTEXT is unset, so this used the current context "
        f"{context or '<none>'!r}; provisioning a task cluster repoints it."
    )


def _agent_shell(script: str, timeout: float) -> str:
    """Run ``script`` in the agent container and return its stdout.

    The router has no filesystem tools -- asked to read a file it searches for a
    way and then says it cannot -- so anything on the agent's disk is reachable
    only from outside the conversation. This is the same kubectl the port-forward
    already relies on, pointed at the same Service.

    Best effort: a missing binary, an unreachable cluster or a non-zero exit all
    return ``""``, because neither caller is worth failing a run over.
    """
    cmd = [
        "kubectl",
        "exec",
        *_kubectl_target(),
        "-c",
        os.environ.get("AGENT_CONTAINER", "platform-agent"),
        "--",
        "sh",
        "-c",
        script,
    ]
    try:
        # errors="replace": a transcript cut mid-glyph by ``head -c`` must not
        # raise out of the read and skip the purge that follows it.
        proc = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace", timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _log.debug("kubectl exec failed: %s", exc)
        return ""
    if proc.returncode != 0:
        _log.debug("kubectl exec exited %d: %s", proc.returncode, proc.stderr.strip()[:200])
        return ""
    return proc.stdout


def _pod_start() -> tuple[int | None, bool]:
    """The agent pod's clock in epoch seconds (``None`` when unread), and whether a purge is pending.

    Read before the agent is invoked. The clock is passed to the stall archive
    and every purge as their floor: a top-level card whose ``tasks.created_at``
    is earlier was not filed by this run, whatever its ``kanban_create`` result
    said (:data:`_PURGE_ROWS_SCRIPT`, :func:`_archive_stalled_cards`). The
    model-time reads take the same floor: they test each span store against
    it and count only the calls that ended after it, and without it they
    find no session whole (:func:`model_time.with_floor`).
    The pod's clock, not the runner's, because hermes stamps ``created_at``
    from it. The flag says an earlier run's purge left cards for
    :func:`_retry_pending_purges`.
    """
    lines = [line.strip() for line in _agent_shell(_POD_CLOCK_SCRIPT, _POD_CLOCK_TIMEOUT_SECONDS).splitlines()]
    clock = lines[0] if lines else ""
    pending = _PURGE_PENDING_PRESENT in lines
    if clock.isascii() and clock.isdigit():
        return int(clock), pending
    _log.warning(
        "could not read the agent pod's clock (%s); the stall archive and the purge will take "
        "every card the front door's kanban_create returned as the run's own",
        clock[:_LOG_EXCERPT_CHARS] or "no output",
    )
    return None, pending


def _ensure_port_forward(
    local_port: int, *, service: str | None = None, remote_port: int = SERVICE_API_PORT
) -> None:
    """Start a background ``kubectl port-forward`` if the port is closed.

    An already-open port is a no-op when this process's live forward holds
    it, and refused otherwise on a bearer-token port
    (:func:`_refuse_foreign_listener`). Serialised per port, so different
    ports establish in parallel.
    ``service`` and ``remote_port`` default to the agent's HTTP endpoint; the
    inject transport forwards the gateway's inject Service instead.

    Raises:
        _ForeignListener: A bearer-token port is held by a listener this
            process did not spawn.
        RuntimeError: The forward could not be spawned, exited, or did not open
            the port in time.
    """
    with _port_establishment_lock(local_port):
        if _port_open(local_port):
            _refuse_foreign_listener(local_port)
            return

        with _PF_LOCK:
            stale = _PF_PROCESSES.pop(local_port, None)
            _PF_TARGETS.pop(local_port, None)
        if stale is not None:
            _stop_process(stale)

        cmd = _port_forward_command(local_port, service, remote_port)
        _log.info("port %d closed; establishing port-forward: %s", local_port, " ".join(cmd))
        stderr_log = _pf_log_path(local_port)
        try:
            # Append, with a marker per spawn: a respawn after a dead tunnel
            # must not erase the stderr that says why the last one died.
            with open(stderr_log, "ab") as log_file:
                log_file.write(
                    f"{_PF_SPAWN_MARKER} {time.strftime(_PF_SPAWN_TIME_FORMAT, time.gmtime())}\n".encode()
                )
                log_file.flush()
                proc = subprocess.Popen(cmd, stdout=log_file, stderr=log_file)
        except OSError as exc:
            # A missing kubectl reaches _execute as a known error, not a crash.
            raise RuntimeError(f"failed to spawn kubectl port-forward: {exc}") from exc
        with _PF_LOCK:
            _PF_PROCESSES[local_port] = proc
            _PF_TARGETS[local_port] = cmd[2]
            _PF_SPAWNED.add(local_port)

        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(
                        f"kubectl port-forward exited with {proc.returncode}: "
                        f"{_tail(stderr_log)}{_cluster_hint()}"
                    )
                if _port_open(local_port):
                    _log.info("port-forward established on port %d", local_port)
                    return
                time.sleep(0.5)
            raise RuntimeError(
                f"port-forward did not open port {local_port} in time: "
                f"{_tail(stderr_log)}{_cluster_hint()}"
            )
        except BaseException:
            with _PF_LOCK:
                _PF_PROCESSES.pop(local_port, None)
                _PF_TARGETS.pop(local_port, None)
            _stop_process(proc)
            raise


def _wait_retry_after(exc: BaseException) -> None:
    """Sleep for the Retry-After a transport failure carried, capped."""
    retry_after = getattr(exc, "retry_after", None)
    if retry_after:
        time.sleep(min(retry_after, _RETRY_AFTER_CAP))


def _owned_forward_target(local_port: int) -> str | None:
    """The target this process's live forward on ``local_port`` was spawned
    for, or ``None`` when it owns none there."""
    with _PF_LOCK:
        return _PF_TARGETS.get(local_port) if local_port in _PF_PROCESSES else None


def _reset_port_forward(
    local_port: int, *, service: str | None = None, remote_port: int = SERVICE_API_PORT
) -> None:
    """Tear this process's forward down and stand a fresh one up.

    ``_ensure_port_forward`` returns immediately when ``_port_open`` is true,
    and an open local listener whose upstream is gone is exactly the state a
    transport retry has to escape -- ``kubectl port-forward`` keeps accepting
    on 127.0.0.1 after the pod behind it has been replaced. Probing the port
    therefore proves nothing; the process has to go first.

    A forward this process did not spawn is left alone (nothing is registered
    to kill), and the re-establish is then a no-op -- someone else owns the
    tunnel and terminating it is not ours to do -- or, on a bearer-token
    port, refused (:func:`_refuse_foreign_listener`).

    Raises:
        RuntimeError: The replacement forward could not be established.
    """
    with _port_establishment_lock(local_port):
        with _PF_LOCK:
            proc = _PF_PROCESSES.pop(local_port, None)
            _PF_TARGETS.pop(local_port, None)
        if proc is None:
            _log.info("no port-forward owned on port %d; nothing to tear down", local_port)
        else:
            _log.info("tearing down the port-forward on port %d before retrying", local_port)
            _stop_process(proc)
    # Outside the lock: _ensure_port_forward takes the same non-reentrant one.
    # The agent's endpoint stays the positional-only call the api path has
    # always made; only another target spells its service and port out.
    if service is None and remote_port == SERVICE_API_PORT:
        _ensure_port_forward(local_port)
    else:
        _ensure_port_forward(local_port, service=service, remote_port=remote_port)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses every redirect, turning it into an ``HTTPError`` instead.

    urllib follows redirects by default and, unlike requests, does not strip
    ``Authorization`` on a cross-host hop, so one ``302`` from whatever answers
    on the local port would hand the bearer token to another origin. A
    port-forward has no legitimate reason to redirect.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


# ProxyHandler({}): urllib's default handler honours ``http_proxy`` and has no
# implicit loopback bypass, so a proxy set in the environment would receive the
# bearer token in cleartext.
_OPENER = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}), inject.PortGuard)

_SESSION_ID_HEADER = "X-Hermes-Session-Id"
_FAILURE_REASON_HEADER = "X-Hermes-Failure-Reason"


def _closed_explicitly(card: board.BoardCard | None) -> bool:
    """Whether the board holds ``card`` closed by an agent (:data:`_CLOSED_STATUS`,
    or blocked with one of :data:`_CLOSING_BLOCK_KINDS`)."""
    if card is None:
        return False
    # A breaker trip keeps an earlier block's kind and records the spawn's
    # failure: a block with a failure error is the platform's, not a close.
    return card.status == _CLOSED_STATUS or (
        card.status == _BLOCKED_STATUS and card.block_kind in _CLOSING_BLOCK_KINDS and not card.error
    )


def _guardrail_blocked_cards(
    awaited: Sequence[str],
    on_board: dict[str, board.BoardCard] | None,
    captured: worker_trajectory.WorkerCapture | None,
    with_artifact: set[str],
    front_trajectory: Sequence[Any] = (),
) -> list[str]:
    """The awaited cards when EVERY one is the rate-limit guardrail's block, else ``[]``.

    A card counts when the board holds it blocked with the guardrail's kind
    and its newest run summary opens on the guardrail's prefix with a
    rate-limit or billing reason, no artifact was produced for it, and the
    captured worker trajectory (present, or nothing counts) holds no
    ``kanban_block`` or ``kanban_complete`` call for it, nor a wrapper call
    that could hide one, from its own worker, another card's worker (the
    call's ``task_id``) or the front door (``front_trajectory``). One card
    that reads otherwise is a delivery, and the run is graded on it.
    """
    if not awaited or on_board is None or captured is None:
        return []
    # A ``tool_call`` wrapper whose arguments cannot be read (not a dict, a
    # clipped ``raw`` string, no names) may hold the worker's own close, as
    # #3988 counts it as acted; it is read as a close here too, fail closed.
    closed: set[str] = set()
    for e in [*captured.entries, *front_trajectory]:
        if not isinstance(e, dict):
            continue
        args = e.get("args") if isinstance(e.get("args"), dict) else {}
        names = {e.get("name")} | worker_trajectory.wrapped_tool_names(e)
        unreadable_wrapper = e.get("name") == worker_trajectory.TOOL_CALL_WRAPPER and (
            not isinstance(e.get("args"), dict)
            or isinstance(args.get("raw"), str)
            or not worker_trajectory.wrapped_tool_names(e)
        )
        if names & _WORKER_CARD_VERBS or unreadable_wrapper:
            closed.add(str(e.get("task")))
            if args.get("task_id"):
                closed.add(str(args["task_id"]))
    blocked: list[str] = []
    for tid in awaited:
        card = on_board.get(tid)
        if (
            card is None
            or card.status != _GUARDRAIL_BLOCK_STATUS
            or card.block_kind != _GUARDRAIL_BLOCK_KIND
            or _extract_infra_failure_reason(card.summary or "") != _GUARDRAIL_FAILURE_REASON
            or tid in with_artifact
            or tid in closed
        ):
            return []
        blocked.append(tid)
    return blocked


def _mark_not_independent(result: AgentResult, detail: str, *, earlier: bool = False) -> None:
    """Put :data:`NOT_INDEPENDENT_MARKER` on ``result``'s errors, on one line whatever the number of causes.

    A second cause joins the line rather than adding one. ``earlier`` is a cause
    that happened before the one already written (the pre-run retry's, which is
    added after the run returns), so it leads.
    """
    for i, e in enumerate(result.errors):
        if NOT_INDEPENDENT_MARKER in str(e):
            already = str(e).partition(NOT_INDEPENDENT_MARKER)[2].lstrip(": ").strip()
            causes = (detail, already) if earlier else (already, detail)
            result.errors[i] = f"{NOT_INDEPENDENT_MARKER}: {'; and '.join(causes)}"
            return
    result.errors.append(f"{NOT_INDEPENDENT_MARKER}: {detail}")


def _mark_result_infra_failure(result: AgentResult, detail: str) -> None:
    """Convert an AgentResult in-place into an infrastructure failure."""
    result.errors.insert(0, f"{INFRA_FAILURE_MARKER}: {detail}")
    result.metadata["infra_failure"] = detail

# The session lookup only refines accounting, so it never inherits the agent's
# (minutes-long) budget: a hung route would be billed as the agent's latency.
_SESSION_LOOKUP_TIMEOUT = 15.0

_SESSION_TOKEN_KEYS = (
    ("input", "input_tokens"),
    ("cached", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
    ("reasoning", "reasoning_tokens"),
    ("output", "output_tokens"),
)

# hermes counts reasoning inside output, not beside it, so a total that sums
# every bucket bills the thinking twice. Reported for its own sake, summed as
# part of ``output``.
_TOTAL_BUCKETS = ("input", "cached", "cache_write", "output")


def _canonical_session_tokens(
    tokens: dict[str, Any],
    session_id: str,
    base_url: str,
    headers: dict[str, str],
    timeout: float,
) -> None:
    """Replace the envelope's counts with the session row's canonical split.

    The envelope reports hermes' ``prompt_tokens`` (input + cache_read +
    cache_write), while ``TOKEN_BUCKETS`` defines ``input`` as the non-cached
    prompt alone, so the row replaces the envelope wholesale and a partial row
    is discarded. Best effort: any failure leaves the envelope in place.
    """
    quoted = urllib.parse.quote(session_id, safe="")
    probe = urllib.request.Request(
        f"{base_url}/api/sessions/{quoted}", headers=headers, method="GET"
    )
    try:
        with _OPENER.open(probe, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (OSError, http.client.HTTPException, ValueError) as exc:
        _log.debug("session token lookup failed for %s: %s", session_id, exc)
        return

    session = body.get("session") if isinstance(body, dict) else None
    if not isinstance(session, dict):
        return
    counts: dict[str, int] = {}
    for bucket, key in _SESSION_TOKEN_KEYS:
        value = session.get(key)
        if not isinstance(value, int) or isinstance(value, bool):
            return
        counts[bucket] = value
    tokens.update(counts)
    tokens["total"] = sum(counts[bucket] for bucket in _TOTAL_BUCKETS)


# A card in one of these has stopped moving on its own: done and archived are
# finished, blocked needs a human, and failed and cancelled are hermes' own
# terminal failures (agents/platform/scripts/kanban_workspace_gc.py names the
# same set). The other hermes statuses (triage, todo, ready, running) still
# have a worker or the dispatcher behind them. A failed card left out of this
# set would run the wait to its ceiling and grade as the harness's, not the
# worker's.
_TERMINAL_STATUSES = frozenset({"done", "archived", "blocked", "failed", "cancelled"})
# A card ended by an explicit close, which only an agent makes: completed, or
# blocked with one of ``kanban_block``'s own kinds. The breaker's gave_up, the
# rate-limit guardrail's ``transient`` block and the admission patch's
# capacity block are the platform's, not a close, and neither is a card left
# archived, failed or cancelled.
_CLOSED_STATUS = "done"
_BLOCKED_STATUS = "blocked"
_CLOSING_BLOCK_KINDS = frozenset({"needs_input", "dependency", "capability"})
_BOARD_INFRA_STATUSES = frozenset({"blocked", "triage"})


def _is_rate_limited_triage(
    status: str,
    task_id: str,
    summaries: dict[str, str],
) -> bool:
    """Whether a card in triage carries an infrastructure rate limit failure reason."""
    if status != "triage":
        return False
    summary = summaries.get(task_id) or ""
    return bool(_extract_infra_failure_reason(summary))

# ``kanban_show`` shares kanban_create's toolset in hermes, so a profile that
# can file a card can always read one back.
_POLL_PROMPT = (
    "Do not start any new work. Call {tool} on each of these task ids and "
    "report their current status: {ids}. For every task that has finished, "
    "include its complete result in your reply."
)

# Ceiling on cards awaited at once. The card list grows the poll prompt and the
# run record on every turn, so an agent looping on kanban_create would inflate
# both without bound. Far above any real fan-out.
_MAX_AWAITED_TASKS = 32
# Reads in a row on which the inject wait's board has no row for an awaited
# card before the card is dropped from the wait. The status-turn wait ends the
# same case after _MAX_SILENT_TURNS turns that report nothing for it.
_MAX_UNKNOWN_CARD_READS = 3

# Consecutive status turns that may report nothing before the wait is
# abandoned. One off-turn is cheap to absorb; a run of them means the agent will
# not read the board.
_MAX_SILENT_TURNS = 3

# Consecutive status turns that may fail in transport before the wait is
# abandoned. An idle keepalive dropping between turns is not a broken agent, and
# retrying costs one poll interval against the whole delegated result.
_MAX_TRANSPORT_FAILURES = 3
# The pause before retrying a turn on a listener AGENT_URL names, where no
# tunnel reset stands between attempts to give the relay time to recover.
_AGENT_URL_RETRY_PAUSE = 2.0
_AGENT_URL_SCHEMES = ("http://", "https://")


def _predates_run(created_at: int | None, floor: int | None) -> bool:
    """Whether a card was filed before the run started (``created_at`` under the pod-clock ``floor``).

    Such a card is not this run's: its create was handed an existing card by
    its idempotency key, most likely an earlier repetition's (#4794), so the
    repetition that waits on it is not independent.
    """
    return created_at is not None and floor is not None and created_at < floor


def _vanished_card_error(task_id: str, created_at: int | None, floor: int | None) -> str:
    """The error for an awaited card the board stopped having a row for.

    For a card that predates the run (:func:`_predates_run`) it says what was
    checked, and only names the likely cause: a purge that owed an earlier
    repetition's card deletes it once it stops running, possibly before this
    wait reads it settled.
    """
    message = (
        f"card {task_id} not on the board after {_MAX_UNKNOWN_CARD_READS} reads; "
        "dropped from the delegation wait, nothing graded for it"
    )
    if _predates_run(created_at, floor):
        message += (
            "; it was filed before this run started, so this run did not file it and this repetition "
            "is not independent (most likely an earlier repetition's card, handed back by its "
            "idempotency key and deleted by the purge that owed it)"
        )
    return message


def _append_final(result: AgentResult, sections: list[str]) -> None:
    """Fold delegated deliverables into the run-level final message.

    ``metadata["final_message"]`` is what the user ultimately receives: the
    delegating turn's own closing message plus, when work was delegated, the
    delivered card results and artifacts. A hand-off turn's closing message
    moves behind them, under its own header (``_lift_handoff_ack``). Poll-turn recitals stay out (see
    ``_fold_status_turn``). The transcript verifiers' default scope reads
    this, so a worker's actual RCA satisfies a phrase check while a router's
    progress paraphrase cannot.
    """
    if not sections:
        return
    current = str(result.metadata.get("final_message") or "")
    folded = _fold_sections(current, sections)
    if folded != current:
        result.metadata["final_message"] = folded


# The section headers a thread receives as a message of its own (a card's
# result, a paused card's question). An artifact is a file read back from the
# pod, so a router that quotes one has not relayed a message.
_RELAYED_SECTION_PREFIXES = (
    _RESULT_SECTION.partition("{tid}")[0],
    _QUESTION_SECTION.partition("{tid}")[0],
)
# A delivered header on a line of its own: the text after it, blank lines
# skipped, is the body it attributes.
_DELIVERED_HEADER_LINE = re.compile(
    r"(?:\A|\n)(?P<header>(?:Result of delegated task \S+|Question from delegated task \S+"
    r"|Acknowledgement from delegating task \S+"
    r"|Artifact [^\n]* produced by delegated task \S+):)[ \t]*\n"
)


def _attributed(current: str, header: str, body: str) -> bool:
    """Whether ``body`` already stands under ``header`` in ``current``."""
    return any(
        m.group("header") == header and current[m.end() :].lstrip().startswith(body)
        for m in _DELIVERED_HEADER_LINE.finditer(current)
    )


def _relayed_at(prose: str, body: str) -> int:
    """Where ``prose`` relays ``body`` on lines of its own, or -1.

    The match starts a line (indentation allowed) and ends one, so a short
    result never claims part of the router's own sentence: ``done`` is not
    the relay in ``abandoned``, nor ``3`` in ``has 3 clusters``. The last
    such occurrence is the relay.
    """
    at = prose.rfind(body)
    while at >= 0:
        before, after = prose[:at].rstrip(" \t"), prose[at + len(body) :].lstrip(" \t")
        if (not before or before.endswith("\n")) and (not after or after.startswith("\n")):
            return at
        at = prose.rfind(body, 0, at)
    return at


def _fold_sections(current: str, sections: list[str]) -> str:
    """``current`` with each delivered section in it once, under its header.

    A router that relays a card's result (or its question) verbatim already
    has the section's body in its message; dropping the section there, as
    the artifact rule does, would leave the worker's answer with no
    ``Result of delegated task`` header, and a check that reads the card's
    own answer through that header would miss it. The relayed text is lifted
    out of the router's prose and delivered as its section instead, after
    the prose, so the router's words stay contiguous and ahead of every
    section, and the answer is attributed once and quoted once. A relay is
    the body on lines of its own (``_relayed_at``); a body woven into the
    router's sentence is left there and its section is appended in full.
    Only the prose ahead of the first delivered section is searched, so a
    card whose answer repeats part of an earlier card's never cuts into that
    card's section, and the longest body is lifted first, so a card whose
    answer is part of another card's never cuts into that card's relay. A
    body already under its own header is left alone. An artifact already
    quoted anywhere is not appended again.
    """
    first = _DELIVERED_HEADER_LINE.search(current)
    prose = current if first is None else current[: first.start()]
    delivered = "" if first is None else current[first.start() :].strip()
    parts = [(section, *section.partition("\n")[::2]) for section in sections]
    pending = [(section, header, body.strip()) for section, header, body in parts if body.strip()]
    moved = False
    for section, header, body in sorted(pending, key=lambda part: -len(part[2])):
        if not header.startswith(_RELAYED_SECTION_PREFIXES) or _attributed(current, header, body):
            continue
        at = _relayed_at(prose, body)
        if at >= 0:
            prose = "\n\n".join(filter(None, [prose[:at].rstrip(), prose[at + len(body) :].strip()]))
            moved = True
    appended = [
        section.rstrip()
        for section, header, body in pending
        if not _attributed(current, header, body) and (header.startswith(_RELAYED_SECTION_PREFIXES) or body not in current)
    ]
    if not moved and not appended:
        return current
    return "\n\n".join(filter(None, [prose, delivered, *appended]))


def _append_delivered(
    result: AgentResult, observed: list[dict[str, Any]], task_ids: list[str]
) -> None:
    """Append each finished card's own result, or the question a paused one asks, to the text the judge grades.

    The worker runs as a separate hermes session, so its card result is the
    part of its work that crosses back through the conversation (its tool
    calls are read from its session store separately, see
    :mod:`kube_agents_bench.worker_trajectory`); without this the graded
    answer is only the router's closing message. ``observed`` is the status turns' trajectory
    rather than ``result.trajectory``, so the polls inform the answer without
    being graded as the agent's tool use.
    """
    # A worker's block closes its run with the reason as the run's summary,
    # which delivered_results would read as the card's result: a card paused
    # on a question is delivered as that question instead.
    questions = paused_questions(observed, task_ids)
    all_sections = [
        _RESULT_SECTION.format(tid=tid, text=text)
        for tid, text in delivered_results(observed, task_ids).items()
        if tid not in questions
    ] + [_QUESTION_SECTION.format(tid=tid, text=text) for tid, text in questions.items()]
    result.output = _fold_sections(result.output, all_sections)
    _append_final(result, all_sections)


def _session_child_sections(fold: inject.Fold, *, profile: bool = False) -> list[str]:
    """The delegated-task sections of a session-routed or profile-addressed
    turn (:func:`_session_child_fold`)."""
    return _session_child_fold(fold, profile=profile)[0]


def _session_child_fold(
    fold: inject.Fold, *, cards_found: bool = False, profile: bool = False
) -> tuple[list[str], set[int]]:
    """The delegated-task sections of a session-routed or profile-addressed
    turn, from its children (#8119, #7904), and the positions of the posts to
    take out of its text: each folded child's, and a profile task's working
    notes.

    On the session front door a turn delegates through the gateway's child
    tasks, not Kanban cards, so :func:`_append_delivered` finds nothing of
    the session's own (a card a child filed is waited on after this fold, by
    the caller). The door's chain read lists each child with what it returned
    (``inject.Fold.children``), and this builds the same sections from it, so
    a check that reads them grades a session the way it grades the platform
    door.

    Only what the room was shown. A card's result is posted in the thread on
    the platform door, so its section is text the person read. On the session
    route a completed child's answer is posted to the room too, and a single
    child's question; a fan-out child's question goes back to the session
    alone, and a stopped child's result is muted. So a child's text is folded
    only when the relay posted it: its answer as posts of its own, its question
    as a post reading "❓ " and the ask (:func:`_posted_run`). Text the
    session's own answer quotes, or that only appears inside a longer post,
    is not the relay's and is not folded; otherwise a check about what the
    person reads could pass on text nobody was shown as the child's. One
    section per child, its question when it asked one, as for a card.

    ``cards_found`` says the conversation's session filed Kanban cards, which
    on this route only a child addressed to the platform agent can have done.
    (A child the door named no addressee for is taken as one.)
    Such a child ended its turn on an acknowledgement and its cards carry the
    answer, so its result is left in the turn's text where the room showed
    it, as the platform door leaves its own turn's acknowledgement ahead of
    the card results, and is not folded as a delivered result: a check that
    grades every delivered result (``answer_first``) would otherwise grade
    the acknowledgement. Its question, when it asked one, is still folded. A
    platform child that answered in its own turn while another filed the
    cards can't be told apart from here, and is left in the text too.

    The second value is the positions, in ``fold.shown_posts``, of each
    folded child's posts, which the caller takes out of the turn's text
    (:func:`_lift_posts`) before the sections go after it: the posts sit
    among the session's own, so leaving them would put the child's words
    ahead of the first header, where the checks read the session's
    acknowledgement, and quote them twice. By position, not by searching the
    text, so a session post that happens to contain a child's text is never
    the one cut.

    A child's text the door cut to its bound ends in "…" and never matches,
    so that child is left out (a known gap: its answer was over any check's
    length anyway).

    A turn addressed to a profile (``profile``, a ``[bench:profile ...]``
    case) delegates through child tasks on either front door, so its
    children are folded the same way on the platform door too (#7904). Its
    working notes are lifted with them: while its children run, a profile
    task's worker says it is waiting, and the relay posts that as a note
    (:data:`_WAITING_NOTE`). The note is progress, not the answer, and left in
    the text it would read as the answer still waiting. It is lifted even
    when no child's text was shown, so the turn's text is its own answer
    alone. Any other status note (a steer refusal) stays.
    """
    if not fold.children or (fold.route != inject.ROUTE_SESSION and not profile):
        return [], set()
    posts = fold.shown_posts
    sections: list[str] = []
    lifted: set[int] = set()
    if profile:
        lifted.update(i for i, post in enumerate(posts) if _WAITING_NOTE.fullmatch(post.strip()))
    for child in fold.children:
        if child.question and (run := _posted_run(posts, _ASK_MARK + child.question, lifted)):
            sections.append(_QUESTION_SECTION.format(tid=child.task_id, text=child.question))
            lifted.update(run)
        elif cards_found and not _profile_child(child):
            continue
        elif (
            child.state == inject.STATE_COMPLETED
            and child.result
            and (run := _posted_run(posts, child.result, lifted))
        ):
            sections.append(_RESULT_SECTION.format(tid=child.task_id, text=child.result))
            lifted.update(run)
    return sections, lifted


def _only_profile_children(fold: inject.Fold) -> bool:
    """Whether a session-routed turn delegated, and only to profiles.

    A profile's child runs in a pod of its own, not in the conversation's
    Hermes session, so such a turn has no card there to wait on. A child
    whose addressee the door did not report might be the platform agent's,
    and a turn with no child listed is not this case.
    """
    if fold.route != inject.ROUTE_SESSION or not fold.children:
        return False
    return all(_profile_child(child) for child in fold.children)


def _profile_child(child: inject.ProbeChild) -> bool:
    """Whether ``child`` is known to be a profile's: the door named its
    addressee, and it is not the platform agent. One the door named nobody
    for might be the platform agent's."""
    return bool(child.addressee) and child.addressee != _PLATFORM_ADDRESSEE


def _posted_run(posts: list[str], text: str, taken: set[int] = frozenset()) -> range:
    """The positions of the run of consecutive whole posts that is ``text``,
    empty when there is none. A post another child's run already took
    (``taken``) is not matched again.

    The gateway chunks a long post. Where a cut falls inside a fenced block
    it closes the fence and reopens it in the next chunk, and where it falls
    inside a pipe table the next chunk repeats the table's header and
    delimiter rows; both are undone at each post boundary
    (:func:`_rejoin_chunk`), and the plain join is tried too. Runs of
    whitespace compare as one, so a chunk cut on a line break still matches;
    a post that only contains ``text`` does not.
    """
    want = _one_space(text)
    if not want:
        return range(0)
    for start in range(len(posts)):
        raw = rejoined = ""
        for end in range(start, len(posts)):
            if end in taken:
                break
            post = posts[end]
            rejoined = _likeliest(want, _rejoin_chunk(rejoined, post)) if raw else post
            raw += post
            plain, undone = _one_space(raw), _one_space(rejoined)
            if want in (plain, undone):
                return range(start, end + 1)
            # A post cut inside a fence ends on the close the chunker added,
            # which the next post's reopening takes back out.
            pending = _one_space(rejoined.removesuffix(_CHUNK_FENCE_CLOSE))
            if not any(want.startswith(got) for got in (plain, undone, pending)):
                break
    return range(0)


def _likeliest(want: str, readings: list[str]) -> str:
    """The first of ``readings`` that is still ``want`` or a start of it
    (a trailing chunk-fence close aside), else the first."""
    for reading in readings:
        got = _one_space(reading.removesuffix(_CHUNK_FENCE_CLOSE))
        if want.startswith(got) or _one_space(reading) == want:
            return reading
    return readings[0]


def _rejoin_chunk(head: str, post: str) -> list[str]:
    """``head`` followed by ``post`` with what the chunker added at the cut
    between them taken back out: a fence it closed and reopened, or a table
    head it carried into ``post``. Most likely reading first.

    A fence reopened after a cut that left no line break (a hard cut, mid
    word) is the fence and a line break the chunker added; after a cut on a
    line break it is the fence alone, and the break is the text's. A post
    can't say which, so both readings are offered (:func:`_posted_run` keeps
    the one that still matches)."""
    if head.endswith(_CHUNK_FENCE_CLOSE) and post.startswith(_CHUNK_FENCE):
        kept = head[: -len(_CHUNK_FENCE_CLOSE)]
        readings = [kept + post[len(_CHUNK_FENCE) :]]
        if post.startswith(_CHUNK_FENCE + "\n"):
            readings.append(kept + post[len(_CHUNK_FENCE) + 1 :])
        return readings
    lines = post.split("\n", 2)
    if len(lines) >= 2 and "|" in lines[0] and _TABLE_DELIMITER_ROW.match(lines[1]):
        table_head = lines[0] + "\n" + lines[1]
        if table_head in head:
            return [head + post[len(table_head) :]]
    return [head + post]


def _lift_posts(text: str, posts: list[str], lifted: set[int]) -> str:
    """``text``, which is ``posts`` joined, without the posts at ``lifted``:
    the posts left keep their order, each stretch between two lifted runs
    joined as the door joins posts, and the stretches kept apart by a blank
    line. ``text`` that is not that join (a door that adopted the stream's
    result instead) is returned as it is."""
    if not lifted or text != "".join(posts):
        return text
    stretches, current = [], ""
    for i, post in enumerate(posts):
        if i in lifted:
            stretches.append(current)
            current = ""
        else:
            current += post
    stretches.append(current)
    return "\n\n".join(part.strip() for part in stretches if part.strip())


def _lift_handoff_ack(result: AgentResult, fold: inject.Fold, *, profile: bool) -> None:
    """Grade a platform turn's hand-off acknowledgement as progress, behind the report.

    The door is driven as Discord is, and on Discord, as on Slack, a turn that
    hands the ask to kanban cards posts its acknowledgement ("reviewing
    inference-gpu.") and the card's report follows. That is what the person
    reads, and it stays; but left ahead of the delivered report, the
    acknowledgement is graded as the answer's opening. With the door's
    hand-off mark on the turn's terminal (:attr:`inject.Fold.handed_to_cards`)
    and a card's result delivered under its header, the turn's own text moves
    behind the delivered sections: the graded text opens on the report, and
    nothing the turn said is dropped, since the mark says the turn filed cards,
    not that it said nothing else (a turn can answer and file a card).

    The turn's text goes under its own header (``_ACK_SECTION``), so the
    report's section ends where it did and no parser reads the acknowledgement
    as part of it: it counts as a message the thread received, never as a
    result or the answer.

    With no mark (a door older than it, or a turn that filed none), a chain
    that did not complete, or no result delivered (a card that never
    reported, or one that paused on a question), nothing changes: a turn whose card never reported is graded on
    its own text and fails a check that wants the report's answer. The session
    route and a profile-addressed turn have their own folds and are left to
    them. Text whose part ahead of the sections is not the turn's posts joined
    (a deliverable adopted from the stream) is left as it is.
    """
    if not fold.handed_to_cards or fold.terminal != inject.STATE_COMPLETED or fold.route == inject.ROUTE_SESSION or profile:
        return
    own = "".join(fold.shown_posts).strip()
    if not own:
        return

    def behind(text: str) -> str:
        first = _DELIVERED_HEADER_LINE.search(text)
        if first is None or text[: first.start()].strip() != own:
            return text
        delivered = text[first.start() :].strip()
        if not any(m.group("header").startswith(chat_shape.RESULT_HEADER_PREFIX) for m in _DELIVERED_HEADER_LINE.finditer(delivered)):
            return text
        return f"{delivered}\n\n" + _ACK_SECTION.format(tid=fold.task_id, text=own)

    result.output = behind(str(result.output or ""))
    final = str(result.metadata.get("final_message") or "")
    if final:
        result.metadata["final_message"] = behind(final)


def _one_space(text: str) -> str:
    """``text`` with each run of whitespace made one space, and trimmed."""
    return " ".join(text.split())


def _shell_quote(value: str) -> str:
    """Single-quote a value for the ``sh -c`` scripts below."""
    return "'" + value.replace("'", "'\\''") + "'"


def _artifact_paths(task_ids: list[str], timeout: float) -> list[str]:
    """List the files the delegated cards produced, one path per line.

    Listing is a separate call from reading so that no file's contents are ever
    framed by a delimiter: a report is free to contain whatever text it likes
    without being able to pass part of itself off as another artifact.
    """
    listing = " ".join(_shell_quote(t) for t in task_ids)
    script = (
        f"for t in {listing}; do "
        f'  d={_ATTACHMENTS_DIR}/$t; [ -d "$d" ] || continue; '
        '  for f in "$d"/*; do [ -f "$f" ] && echo "$f"; done; '
        "done"
    )
    prefixes = tuple(f"{_ATTACHMENTS_DIR}/{t}/" for t in task_ids)
    paths = [
        line for line in _agent_shell(script, timeout).splitlines() if line.startswith(prefixes)
    ]
    if len(paths) > _MAX_ARTIFACTS:
        _log.warning("reading %d of %d artifacts", _MAX_ARTIFACTS, len(paths))
    return paths[:_MAX_ARTIFACTS]


def _append_artifacts(result: AgentResult, task_ids: list[str], timeout: float) -> set[str]:
    """Append the files the delegated cards produced to the graded answer.
    Returns the ids of the cards that produced one.

    On a task whose deliverable is a written report, the worker's card result is
    a summary *of* the report and the report is a file the judge never sees --
    which scores the checks that ask for its contents at zero even though the
    work is done and correct. Reading it back makes the deliverable part of the
    answer, the same way :func:`_append_delivered` does for the card result.
    """
    produced: set[str] = set()
    if not task_ids:
        return produced
    sections = []
    for path in _artifact_paths(task_ids, timeout):
        text = _agent_shell(f"head -c {_MAX_ARTIFACT_BYTES} {_shell_quote(path)}", timeout)
        if text.strip():
            tid, _, name = path[len(_ATTACHMENTS_DIR) + 1 :].partition("/")
            sections.append(f"Artifact {name} produced by delegated task {tid}:\n{text.rstrip()}")
            produced.add(tid)
    if sections:
        result.output = "\n\n".join(filter(None, [result.output, *sections]))
    _append_final(result, sections)
    return produced


_LOG_PRESENT = "__WORKER_LOG__"
_LOG_ABSENT = "__NO_WORKER_LOG__"
# Index state for a card whose transcript could not be read at all (the exec
# failed): the file may exist, and its worker may have run.
_LOG_UNREAD = "__WORKER_LOG_UNREAD__"
# Index state for a transcript that was read but whose copy under ARTIFACTS
# could not be written: the stat is real, the file beside the index is not.
_LOG_UNWRITTEN = "__WORKER_LOG_UNWRITTEN__"
# ``stat -c`` is GNU and busybox; both ship it, and a pod whose image has
# neither still yields the sentinel, so the body is read either way.
_STAT_FORMAT = "%Y %s"
# Printed for mtime and size when ``stat`` itself failed. Distinct from the
# absent sentinel: the file is there, its metadata is not.
_STAT_UNKNOWN = "-"
# One row per stalled card, appended: every repetition in a build shares one
# ARTIFACTS directory, so a file written whole would keep only the last stall.
# The header is written once, by whichever repetition finds the file empty.
_WORKER_LOG_INDEX = "index.txt"
_WORKER_LOG_INDEX_HEADER = "card\tmtime_epoch\tsize_bytes\tstate"


@dataclass(frozen=True)
class _WorkerLog:
    """One card's worker transcript and the metadata of the file it came from.

    ``mtime`` and ``size`` are read in the same ``kubectl exec`` as the body,
    before :func:`_purge_card_state` deletes the file, because they answer a
    question the body cannot: an mtime frozen near claim time says the worker
    died or wedged as it started, and one still advancing at the ceiling says
    it was alive and the wait is elsewhere. Both are the raw strings ``stat``
    printed -- epoch seconds and bytes -- or ``_STAT_UNKNOWN``.
    """

    body: str
    mtime: str
    size: str


def _worker_logs(task_ids: list[str], timeout: float) -> dict[str, _WorkerLog | None] | None:
    """Each delegated card's worker transcript, keyed by card id.

    The worker is a separate hermes session; its tool calls reach
    ``result.trajectory`` only through the session-store read in
    :mod:`kube_agents_bench.worker_trajectory`, tagged so that
    ``ToolCalledVerifier`` skips them, and its log records each terminal
    command it executed. Only terminal commands are visible; MCP tool calls
    are not.

    Read here, before ``_purge_card_state`` deletes the logs, and consumed
    twice: by :func:`_worker_commands` for the ``worker_commands`` verifier --
    the one check that can say which route a worker took, not only what it
    answered -- and by :func:`_dump_worker_logs` for the run artifacts. One
    read serves both; each is a ``kubectl exec`` into the agent pod.

    A card whose log could not be read at all maps to ``None``. ``_agent_shell``
    returns ``""`` for a kubectl that failed as readily as for an empty file,
    and the first time this ran, a credential hiccup on the runner turned a
    worker that had run dozens of commands into "0 command(s)" -- which
    failed the required pattern for the wrong reason and passed the forbidden
    one for no reason. The script therefore prints a sentinel before the log
    (or a different one when the file is absent), and a reply carrying
    neither is a capture failure: :func:`_worker_commands` reports it as
    ``status="error"`` rather than grading, while the cards read before and
    after it stay in the map for the dump. A card that simply has no log is
    absent from the map, which is not a failure. ``None`` for the whole map
    means nothing was read because no card was delegated.

    The sentinel line carries the file's mtime and size, so one exec returns
    both the transcript and the metadata :class:`_WorkerLog` documents. A
    ``stat`` that fails degrades to ``_STAT_UNKNOWN`` rather than losing the
    body with it.
    """
    # No card, no capture: a router that answered from memory leaves nothing
    # to read, and grading an empty list would let a forbidden-pattern check
    # pass on a run where no worker ran -- silence as a pass. Review caught
    # this returning [] here.
    if not task_ids:
        return None
    logs: dict[str, _WorkerLog | None] = {}
    for tid in task_ids:
        path = _shell_quote(f"{_LOGS_DIR}/{tid}.log")
        unknown = f"{_STAT_UNKNOWN} {_STAT_UNKNOWN}"
        script = (
            f"if [ -f {path} ]; then "
            f"echo {_LOG_PRESENT} \"$(stat -c '{_STAT_FORMAT}' {path} 2>/dev/null "
            f'|| echo "{unknown}")"; head -c {_MAX_WORKER_LOG_BYTES} {path}; '
            f"else echo {_LOG_ABSENT}; fi"
        )
        text = _agent_shell(script, timeout)
        first, _, body = text.partition("\n")
        # The sentinel is the first field; stat's two follow it when the file
        # is present, so split on whitespace rather than comparing the line.
        fields = first.split()
        marker = fields[0] if fields else ""
        if marker == _LOG_ABSENT:
            continue
        if marker != _LOG_PRESENT:
            # Keep going: one unread card errors the verifier, but the dump
            # wants every transcript that was in hand.
            _log.warning("worker log for %s could not be read; route checks will error", tid)
            logs[tid] = None
            continue
        mtime, size = (fields + [_STAT_UNKNOWN, _STAT_UNKNOWN])[1:3]
        logs[tid] = _WorkerLog(body=body, mtime=mtime, size=size)
    return logs


def _worker_commands(logs: dict[str, _WorkerLog | None] | None) -> list[dict[str, str]] | None:
    """Every terminal command the delegated workers ran, from their card logs.

    The worker is a separate hermes session; its log records each terminal
    command it executed, as hermes rendered it, and that rendering is what
    the ``worker_commands`` verifier grades. Its tool calls as typed reach
    ``result.trajectory`` through :func:`worker_trajectory.capture`, which
    :meth:`_settle` runs after this read; ``tool_called`` grades those. Only
    terminal commands are in the log; MCP tool calls are not.

    ``None`` when :func:`_worker_logs` read nothing or failed on any card: a
    capture that failed, or a run that delegated nothing, is not a run whose
    workers issued no commands, and a partial capture must not be graded.
    """
    if logs is None:
        return None
    commands: list[dict[str, str]] = []
    for tid, log in logs.items():
        if log is None:
            return None
        for line in log.body.splitlines():
            match = _WORKER_COMMAND_RE.search(line)
            if match:
                commands.append({"task": tid, "command": match.group("command").strip()})
    return commands


def _dump_worker_logs(logs: dict[str, _WorkerLog | None] | None, stalled: Sequence[str]) -> None:
    """Write the transcript of every card that ran to the ceiling into ARTIFACTS.

    Without this a stalled card would leave nothing behind: :func:`_worker_commands`
    keeps its shell lines, the rest is dropped, and :func:`_purge_card_state`
    deletes the file -- so by the time anyone read the run, the only record of
    where the worker stopped was gone and the stall could not be root-caused.

    Written for the stalled cards alone, so a run that never hit the ceiling
    adds no files, and only when ``ARTIFACTS`` names a directory. Card ids come
    from ``delegated_task_ids``, which rejects anything carrying a path
    separator, so they are safe as file names.

    ``_WORKER_LOG_INDEX`` gets a row for every stalled card, including one
    with no transcript at all. That row is not an empty result: a stalled card
    with no file never had a worker, which is a different fault from a worker
    that started and went quiet, and a missing file cannot tell the two apart.
    A card whose read failed (``None`` in the map, or no map at all) is a
    third state, ``_LOG_UNREAD``, because it says nothing about whether the
    file was there; the cards read alongside it keep their transcripts. The
    transcripts are written before the index, so a ``_LOG_PRESENT`` row means
    the file is beside it; one that would not write keeps its stat under
    ``_LOG_UNWRITTEN``.
    """
    directory = os.environ.get(_ARTIFACTS_ENV)
    if not directory or not stalled:
        return
    target = Path(directory) / _WORKER_LOG_SUBDIR
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # Best effort, like every other read _settle makes: an artifact
        # directory that will not take a file is not worth a failed run.
        _log.warning("could not write the worker logs: %s", exc)
        return
    found = logs or {}
    rows = []
    for tid in stalled:
        if logs is not None and tid not in found:
            rows.append(f"{tid}\t{_STAT_UNKNOWN}\t{_STAT_UNKNOWN}\t{_LOG_ABSENT}")
            continue
        log = found.get(tid)
        if log is None:
            rows.append(f"{tid}\t{_STAT_UNKNOWN}\t{_STAT_UNKNOWN}\t{_LOG_UNREAD}")
            continue
        state = _LOG_PRESENT
        try:
            (target / f"{tid}.log").write_text(log.body, encoding="utf-8")
        except OSError as exc:
            _log.warning("could not write the transcript of %s: %s", tid, exc)
            state = _LOG_UNWRITTEN
        rows.append(f"{tid}\t{log.mtime}\t{log.size}\t{state}")
    try:
        index = target / _WORKER_LOG_INDEX
        # One append-mode open under an exclusive flock. Repetitions run in
        # parallel, and a header written through a separate exclusive-create
        # handle sat at offset 0 until close, where it could overwrite the
        # first row another repetition had appended meanwhile. O_APPEND puts
        # every write at the end, and the lock makes header-then-rows one step.
        with index.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                if os.fstat(fh.fileno()).st_size == 0:
                    fh.write(_WORKER_LOG_INDEX_HEADER + "\n")
                fh.write("\n".join(rows) + "\n")
                fh.flush()
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        _log.warning("could not write the worker log index: %s", exc)


# Lists the unsettled cards the stalled cards' workers fanned out, and theirs in
# turn, from the attribution table the image's kanban_children_settled patch
# writes (``kanban_worker_children``: which running card created which).
# Read-only, capped, one id per line. A board without the table lists nothing.
_DESCENDANTS_SCRIPT = r"""
import sqlite3, sys
ROOT, CAP = sys.argv[1], int(sys.argv[2])
roots = [a for a in sys.argv[3:] if a]
try:
    kb = sqlite3.connect("file:%s/kanban.db?mode=ro" % ROOT, uri=True, timeout=10)
    if not kb.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kanban_worker_children'"
    ).fetchone():
        print("listed")
        sys.exit(0)
    # Only cards created after the earliest stalled card: a card someone else
    # filed earlier that a worker's idempotent create handed back (and so got
    # attributed to it) is left alone.
    placeholders = ",".join("?" * len(roots))
    since = kb.execute(
        "SELECT MIN(created_at) FROM tasks WHERE id IN (%s)" % placeholders, roots
    ).fetchone()[0] or 0
    seen, queue, out = set(roots), list(roots), []
    while queue and len(out) <= CAP:  # one past the cap, so the caller sees it
        tid = queue.pop(0)
        for cid, status, created in kb.execute(
            "SELECT c.child_id, t.status, COALESCE(t.created_at, 0) FROM kanban_worker_children c "
            "JOIN tasks t ON t.id = c.child_id WHERE c.creator_id = ? "
            "ORDER BY c.created_at, c.child_id", (tid,)
        ):
            if cid in seen:
                continue
            seen.add(cid)
            if created < since:
                continue  # not this unit's: skip it and everything under it
            queue.append(cid)
            if status not in ("done", "archived"):
                out.append(cid)
    print("\n".join(out[:CAP + 1]))
    print("listed")
except sqlite3.Error as exc:
    print("descendants unread: %s" % exc)
"""

# How many times the descendants are listed and archived: a listed child's
# worker can still fan out until its own archive, and the next pass finds that.
_DESCENDANT_PASSES = 3

# How many fan-out descendants one settle archives, across all its passes. A
# fan-out is a handful of clusters; the cap keeps a runaway creator from turning
# cleanup into a storm. One listing is capped at the same figure (plus one, so
# the settle can tell the cap was hit).
_MAX_ARCHIVED_DESCENDANTS = 32

_CARD_ID = re.compile(r"t_[0-9a-f]+")

# Prints each given card whose ``tasks.created_at`` is earlier than the floor,
# then :data:`_CREATED_BEFORE_DONE_MARKER`; read-only. The stall archive asks it before it archives, so
# a card the front door's create handed back that predates the run keeps its
# worker, as the purge keeps its rows (:data:`_PURGE_ROWS_SCRIPT`).
_CREATED_BEFORE_SCRIPT = r"""
import sqlite3, sys
ROOT, FLOOR, BUSY, DONE = sys.argv[1], int(sys.argv[2]), float(sys.argv[3]), sys.argv[4]
try:
    kb = sqlite3.connect("file:%s/kanban.db?mode=ro" % ROOT, uri=True, timeout=BUSY)
    for tid in sys.argv[5:]:
        r = kb.execute("SELECT created_at FROM tasks WHERE id = ?", (tid,)).fetchone()
        if r is not None and r[0] is not None and int(r[0]) < FLOOR:
            print(tid)
    print(DONE)
except sqlite3.Error as exc:
    print("unread: %s" % exc)
"""
_CREATED_BEFORE_DONE_MARKER = "listed"


def _stalled_descendants(stalled: Sequence[str], timeout: float) -> list[str]:
    """The unsettled cards the stalled cards' workers fanned out, recursively."""
    if not stalled:
        return []
    args = " ".join(
        _shell_quote(a)
        for a in [worker_trajectory.DATA_ROOT, str(_MAX_ARCHIVED_DESCENDANTS), *stalled]
    )
    script = (
        f"PY={_shell_quote(worker_trajectory.HERMES_PYTHON)}; "
        f'[ -x "$PY" ] || PY={_shell_quote(worker_trajectory.FALLBACK_PYTHON)}; '
        f'"$PY" -c {_shell_quote(_DESCENDANTS_SCRIPT)} {args}'
    )
    out = _agent_shell(script, timeout)
    ids = [line.strip() for line in out.splitlines() if _CARD_ID.fullmatch(line.strip())]
    # The script ends every completed listing with this line, so "found no
    # children" and "could not look" stay different things.
    if "listed" not in out.splitlines() and "descendants unread" not in out:
        _log.warning(
            "could not list the fan-out children of stalled cards %s; any of them may still hold a "
            "dispatcher slot (%s)", ", ".join(stalled), out[:_LOG_EXCERPT_CHARS] or "no output",
        )
    if out.strip() and not ids and "descendants unread" in out:
        _log.warning("could not list the stalled cards' fan-out children (%s)", out[:_LOG_EXCERPT_CHARS])
    return ids


def _created_before(ids: Sequence[str], floor: int, timeout: float) -> set[str] | None:
    """Which of ``ids`` were created before ``floor``; ``None`` when the board could not be read."""
    args = " ".join(
        _shell_quote(a)
        for a in [
            worker_trajectory.DATA_ROOT, str(floor), str(_PURGE_BUSY_TIMEOUT_SECONDS),
            _CREATED_BEFORE_DONE_MARKER, *ids,
        ]
    )
    out = _agent_shell(
        f"PY={_shell_quote(worker_trajectory.HERMES_PYTHON)}; "
        f'[ -x "$PY" ] || PY={_shell_quote(worker_trajectory.FALLBACK_PYTHON)}; '
        f'"$PY" -c {_shell_quote(_CREATED_BEFORE_SCRIPT)} {args}',
        timeout,
    )
    lines = [line.strip() for line in out.splitlines()]
    if _CREATED_BEFORE_DONE_MARKER not in lines:
        return None
    return {line for line in lines if line in ids}


def _archive_stalled_cards(stalled: Sequence[str], timeout: float, floor: int | None = None) -> None:
    """Archive the cards that ran to the ceiling, and the cards they fanned out.

    With ``floor`` (the run's :func:`_pod_start`), a stalled card created
    before it is left running, and so is its fan-out: the front door's create
    handed it back by its key, so it is not the run's. When the board cannot be
    read to tell, every stalled card is archived, as without a floor.

    The unit has given up on them: its record is written and their files are
    about to be deleted. Left alone, a worker that still heartbeats keeps its
    dispatcher slot until it finishes on its own (the dispatcher's stale timer
    reclaims only a silent one), and every later unit's card queues behind
    it. ``hermes kanban archive`` moves a running card to the terminal
    ``archived`` state and terminates its worker. The cards a stalled card's
    worker fanned out (and theirs) are archived too: a per-cluster card waiting
    on a workload its cluster doesn't have otherwise holds its slot for hours
    into later units (#3019, #2978).

    One exec per card, so a card the dispatcher already archived does not
    fail the batch for the rest, and each kill has the whole exec timeout.
    Best effort, like the rest of :meth:`KubeAgentsHarness._settle`, but a
    card that did not archive is warned about by name, with hermes's reason:
    its worker may still hold a slot, and the run log should not say
    otherwise.
    """
    # A card created before the run's floor is not the run's (the front door's
    # create handed it back by its key): its worker is someone else's to stop.
    if floor is not None and stalled:
        older = _created_before(stalled, floor, timeout)
        if older is None:
            _log.warning(
                "could not read when stalled cards %s were created; archiving them all", ", ".join(stalled)
            )
        elif older:
            _log.warning(
                "not archiving stalled cards %s: created before this run started", ", ".join(sorted(older))
            )
            stalled = [t for t in stalled if t not in older]
    # The stalled cards first, so their workers can't file another child while
    # the rest is listed. Then the descendants, listed again until a pass finds
    # nothing new: a listed child's worker is alive until its own archive.
    for tid in stalled:
        _archive_card(tid, "stalled card", timeout)
    done = set(stalled)
    archived = 0
    for _ in range(_DESCENDANT_PASSES):
        fresh = [d for d in _stalled_descendants(stalled, timeout) if d not in done]
        if not fresh:
            break
        room = _MAX_ARCHIVED_DESCENDANTS - archived
        for tid in fresh[:room]:
            _archive_card(tid, "fan-out child of a stalled card", timeout)
            done.add(tid)
            archived += 1
        if len(fresh) > room:
            _log.warning(
                "the stalled cards fanned out more than %d unsettled cards; %d were archived and the "
                "rest may still hold dispatcher slots", _MAX_ARCHIVED_DESCENDANTS, archived,
            )
            return
    else:
        # The budget ended the loop, not an empty pass: the last pass's cards
        # could have filed children of their own before their archive.
        _log.warning(
            "stopped looking for the stalled cards' fan-out children after %d passes; a child filed "
            "during the last one may still hold a dispatcher slot", _DESCENDANT_PASSES,
        )


def _archive_card(tid: str, kind: str, timeout: float) -> None:
    """``hermes kanban archive`` one card in its own exec, logging the outcome."""
    script = (
        f'H=$(command -v hermes || echo {_HERMES_BIN_FALLBACK}); '
        f'"$H" kanban archive {_shell_quote(tid)} 2>&1 || true'
    )
    out = _agent_shell(script, timeout).strip()
    if out.startswith(_ARCHIVED_PREFIX):
        _log.info("archived %s %s", kind, tid)
    else:
        _log.warning(
            "could not archive %s %s; its worker may still hold a dispatcher slot (%s)",
            kind,
            tid,
            out[:_LOG_EXCERPT_CHARS] or "no output",
        )


# Deletes the given cards' rows from the board, mirroring hermes'
# ``kanban_db._delete_task_relations`` plus ``task_attachments`` and the
# children patch's ``kanban_worker_children``, in one ``BEGIN IMMEDIATE``
# transaction: the dispatcher's claim is a write too, so a card cannot start
# running between its status read and its delete.
#
# The run's own cards come first and are taken as given, unless the harness
# passed the run's start floor (the pod's clock before the agent was invoked,
# :func:`_pod_start`) and the card's ``tasks.created_at`` is earlier: a
# front-door ``kanban_create`` whose ``idempotency_key`` matches a live card
# returns that card in a result that looks like a create (#4591). Such a card
# is printed ``foreign <id>`` and left alone, files included, unless an earlier
# purge owes it (below). The other own
# cards' files go before the board step, so they still go when it fails; with
# a floor but no board read to check it against, every root's files go too: a
# stranger's card losing its files is rarer, and cheaper, than the run's own
# report outliving it. Once the roots are sorted it leaves the ``SORTED``
# marker until it exits: the harness clears every root's files from the shell
# only when the script printed nothing and no marker is there, so a script cut
# off mid-board-step does not cost a pre-run card its files after all.
# A fan-out card after them is taken only when its ``created`` event names a
# card already taken as its ``creator_task_id``: hermes writes that event only
# for a create that made the card, so a card a worker's ``kanban_create``
# handed back by its ``idempotency_key`` (which ``kanban_worker_children``
# attributes when it is under a minute old) is printed ``foreign <id>`` and
# left alone, files included. A taken card is kept, printed ``kept <id>``, files included, while
# it or the card that filed it runs (a worker would write to, or read, a
# deleted row) and while a fan-out card of its creator
# or of its own can still run (``LIVE``) and is not a ``task_links`` follow-up:
# ``kanban_fanout_reaper`` finds an overdue running fan-out card only through
# its creator's row and a sibling's attribution row, and skips follow-ups.
#
# What it could not delete it owes (#4658): a file in ``PENDING`` holding the
# kept cards (taken as given next time, since they were sorted already), or,
# when the board step failed, the whole purge with its floor, so a retry decides
# exactly as this purge would have. Each id written is printed ``pending <id>``.
# Every run of the script, the harness's pre-run retry included
# (:func:`_retry_pending_purges`), takes those purges on after its own, through
# the same rules, and writes what it still keeps as a new file with the old one's
# earliest first-owed time (the old file goes only once the new one is written); one owed
# longer than ``MAX_AGE`` is printed ``abandoned <id>`` and dropped. Each purge is
# held to its own floor: a card the run's front door handed back by its key is
# foreign to the run and still owed by the purge that kept it. A retried purge's
# files go only with its rows: the purge that owed it already cleared its own
# roots', and a card it kept keeps them. A file that cannot be read for any
# reason, or whose ids are not card ids or times not whole numbers, is dropped
# unread; a first-owed time in the future counts as now. Two scripts retrying the same file at once each take the write
# lock in turn, so the second finds the rows gone; a card both keep is owed twice,
# which costs a second look.
#
# Raw ``sqlite3`` rather than ``hermes kanban archive --rm``: that is two cold
# hermes starts, over a minute in the sandboxed container, and its ``archived``
# event is one the gateway's notifier delivers to the card's subscribers.
# Everything the harness also knows is passed in (:func:`_purge_argv`), so the
# markers it parses are spelled once.
_PURGE_ROWS_SCRIPT = r"""
import json, os, re, shutil, sqlite3, sys, time, uuid
ROOT, BUSY = sys.argv[1], float(sys.argv[2])
KEPT, FOREIGN, DONE, ATTACHMENTS, LOGS, SORTED = sys.argv[3:9]
FLOOR = int(sys.argv[9]) if sys.argv[9] else None
PENDING, SUFFIX, LEFT, ABANDONED = sys.argv[10:14]
MAX_AGE, CARD = int(sys.argv[14]), re.compile(sys.argv[15])
rest = [a for a in sys.argv[17:] if a]
roots, fanned = rest[:int(sys.argv[16])], rest[int(sys.argv[16]):]
NOW = int(time.time())
BY_TASK = ("task_comments", "task_events", "task_runs", "task_attachments", "kanban_notify_subs")
LIVE = ("todo", "scheduled", "ready", "running")
def unlink(tid):
    shutil.rmtree(os.path.join(ATTACHMENTS, tid), ignore_errors=True)
    try:
        os.remove(os.path.join(LOGS, tid + ".log"))
    except OSError:
        pass
def drop(path):
    try:
        os.remove(path)
    except OSError:
        pass
def mark_sorted(on):
    try:
        if on:
            open(SORTED, "w").close()
        else:
            os.remove(SORTED)
    except OSError:
        pass
def owe(owed_roots, owed_fanned, floor, first):
    if not owed_roots + owed_fanned:
        return True
    name = uuid.uuid4().hex
    tmp = os.path.join(PENDING, "." + name)
    try:
        os.makedirs(PENDING, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump({"roots": owed_roots, "fanned": owed_fanned, "floor": floor, "first": first}, f)
        os.replace(tmp, os.path.join(PENDING, name + SUFFIX))
    except OSError:
        drop(tmp)
        return False
    for tid in owed_roots + owed_fanned:
        print("%s %s" % (LEFT, tid))
    return True
def card_ids(v):
    if not isinstance(v, list) or not all(isinstance(t, str) and CARD.fullmatch(t) and t.strip(".") for t in v):
        raise ValueError(v)
    return v
def whole(v):
    if type(v) is not int:
        raise ValueError(v)
    return v
def still_owed():
    for g in groups[1:]:
        for tid in g[0] + g[1]:
            print("%s %s" % (LEFT, tid))
groups = [(roots, fanned, FLOOR, NOW, None)]
try:
    names = sorted(n for n in os.listdir(PENDING) if n.endswith(SUFFIX))
except OSError:
    names = []
for name in names:
    path = os.path.join(PENDING, name)
    try:
        with open(path) as f:
            g = json.load(f)
        floor = None if g["floor"] is None else whole(g["floor"])
        group = (card_ids(g["roots"]), card_ids(g["fanned"]), floor, min(whole(g["first"]), NOW), path)
    except Exception:
        drop(path)
        continue
    if NOW - group[3] > MAX_AGE:
        for tid in group[0] + group[1]:
            print("%s %s" % (ABANDONED, tid))
        drop(path)
        continue
    groups.append(group)
kb, older, failed = None, set(), None
try:
    kb = sqlite3.connect("%s/kanban.db" % ROOT, timeout=BUSY, isolation_level=None)
    for i, g in enumerate(groups):
        if g[2] is None:
            continue
        for tid in g[0]:
            r = kb.execute("SELECT created_at FROM tasks WHERE id = ?", (tid,)).fetchone()
            if r is not None and r[0] is not None and int(r[0]) < g[2]:
                older.add((i, tid))
except sqlite3.Error as exc:
    failed = exc
owed = {tid for i, g in enumerate(groups) for tid in g[0] if (i, tid) not in older}
for i, g in enumerate(groups):
    for tid in g[0]:
        if (i, tid) not in older:
            if i == 0:
                unlink(tid)
        elif tid not in owed:
            print("%s %s" % (FOREIGN, tid))
mark_sorted(True)
if failed is not None:
    mark_sorted(False)
    owe(roots, fanned, FLOOR, NOW)
    still_owed()
    print("rows kept: %s" % failed)
    sys.exit(0)
order, seen, first = [], set(), {}
for g in groups:
    for tid in g[0] + g[1]:
        first[tid] = min(first.get(tid, g[3]), g[3])
for i, g in enumerate(groups):
    for tid in g[0]:
        if (i, tid) not in older and tid not in seen:
            seen.add(tid)
            order.append((tid, i))
own = set(seen)
for i, g in enumerate(groups):
    for tid in g[1]:
        if tid not in seen:
            seen.add(tid)
            order.append((tid, i))
try:
    kb.execute("BEGIN IMMEDIATE")
    tables = {r[0] for r in kb.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    children = "kanban_worker_children" in tables
    held = set()
    if children:
        held = {r[0] for r in kb.execute(
            "SELECT DISTINCT c.creator_id FROM kanban_worker_children c JOIN tasks t ON t.id = c.child_id "
            "WHERE t.status IN (%s) AND NOT EXISTS (SELECT 1 FROM task_links l "
            "WHERE l.parent_id = c.creator_id AND l.child_id = c.child_id)" % ",".join("?" * len(LIVE)),
            LIVE,
        )}
    taken, gone, left = set(own), [], {}
    for tid, i in order:
        row = kb.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
        if row is None:
            continue
        if tid not in taken:
            ev = kb.execute(
                "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'created' ORDER BY id LIMIT 1",
                (tid,),
            ).fetchone()
            try:
                made = json.loads(ev[0] or "{}") if ev else {}
            except ValueError:
                made = {}
            if not isinstance(made, dict) or made.get("creator_task_id") not in taken:
                print("%s %s" % (FOREIGN, tid))
                continue
            taken.add(tid)
        creator, creator_status = None, None
        if children:
            r = kb.execute(
                "SELECT c.creator_id, t.status FROM kanban_worker_children c "
                "LEFT JOIN tasks t ON t.id = c.creator_id WHERE c.child_id = ?", (tid,)
            ).fetchone()
            creator, creator_status = (r[0], r[1]) if r else (None, None)
        if row[0] == "running" or creator_status == "running" or tid in held or creator in held:
            print("%s %s" % (KEPT, tid))
            left.setdefault(i, []).append(tid)
            continue
        if i > 0 or tid not in own:
            gone.append(tid)
        kb.execute("DELETE FROM task_links WHERE parent_id = ? OR child_id = ?", (tid, tid))
        for table in BY_TASK:
            if table in tables:
                kb.execute("DELETE FROM %s WHERE task_id = ?" % table, (tid,))
        if children:
            kb.execute(
                "DELETE FROM kanban_worker_children WHERE creator_id = ? OR child_id = ?", (tid, tid)
            )
        kb.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    kb.execute("COMMIT")
    for tid in gone:
        unlink(tid)
    for i, g in enumerate(groups):
        if (owe(left[i], [], None, min(first[t] for t in left[i])) if i in left else True) and g[4]:
            drop(g[4])
    print(DONE)
except sqlite3.Error as exc:
    owe(roots, fanned, FLOOR, NOW)
    still_owed()
    print("rows kept: %s" % exc)
mark_sorted(False)
"""
# How long the purge waits on hermes' write lock, as the capture's read does
# (``SQLITE_BUSY_TIMEOUT`` in ``model_time.IN_POD_FUNCTION``).
_PURGE_BUSY_TIMEOUT_SECONDS = 10
# What the purge prints before each card it kept or left alone as not the
# run's, owes a later purge or gave up owing, and once it committed.
_PURGE_KEPT_MARKER = "kept"
_PURGE_FOREIGN_MARKER = "foreign"
_PURGE_PENDING_MARKER = "pending"
_PURGE_ABANDONED_MARKER = "abandoned"
_PURGE_DONE_MARKER = "purged"
# The file the purge script leaves in the logs directory while it has sorted
# the roots and not yet exited. Named for this process as well as the run's
# first card: each repetition is its own process, so a concurrent repetition
# handed the same card cannot remove this run's marker, and a marker a failed
# fallback left behind cannot satisfy a later run's check.
_PURGE_SORTED_PREFIX = ".purge-sorted-"
_PURGE_SORTED_TOKEN = uuid.uuid4().hex


def _purge_argv(
    task_ids: list[str], fanned_out: Sequence[str] = (), floor: int | None = None
) -> list[str]:
    """:data:`_PURGE_ROWS_SCRIPT`'s arguments, in the order it reads them."""
    return [
        worker_trajectory.DATA_ROOT,
        str(_PURGE_BUSY_TIMEOUT_SECONDS),
        _PURGE_KEPT_MARKER,
        _PURGE_FOREIGN_MARKER,
        _PURGE_DONE_MARKER,
        _ATTACHMENTS_DIR,
        _LOGS_DIR,
        _purge_sorted_marker(task_ids),
        "" if floor is None else str(floor),
        _PURGE_PENDING_DIR,
        _PURGE_PENDING_SUFFIX,
        _PURGE_PENDING_MARKER,
        _PURGE_ABANDONED_MARKER,
        str(_PURGE_PENDING_MAX_AGE_SECONDS),
        _PURGE_PENDING_ID,
        str(len(task_ids)),
        *task_ids,
        *fanned_out,
    ]


def _purge_sorted_marker(task_ids: list[str]) -> str:
    """The purge script's sorted marker for this run (:data:`_PURGE_SORTED_PREFIX`)."""
    return f"{_LOGS_DIR}/{_PURGE_SORTED_PREFIX}{_PURGE_SORTED_TOKEN}-{task_ids[0]}" if task_ids else ""


def _purge_card_state(
    task_ids: list[str], timeout: float, fanned_out: Sequence[str] = (), floor: int | None = None
) -> None:
    """Delete the attachments, worker log and board rows of every card this run filed.

    The agent pod outlives the run, so without this each finished task leaves
    its report and its worker transcript on disk for the next run to find --
    which is how a repeat of a task reads back the previous attempt's answer
    instead of doing the work. Scoped to cards this run filed: ``task_ids`` are
    the harness's own, unless one was created before ``floor`` (the pod's
    clock at the run's start, :func:`_pod_start`; ``None`` takes them all), and
    a card in ``fanned_out`` (in walk order, creators first) goes only when
    hermes recorded one of them as its creator. With a floor but no board to
    check it against, or a script that never sorted the roots, every root's
    files go: the run's own report must not outlive it.

    The board rows go too (:data:`_PURGE_ROWS_SCRIPT`): every card view ends
    with a "Recent work by @<assignee>" digest of that profile's last completed
    runs on other cards (``kanban_db._ctx_role_history``, no switch to turn it
    off), so a run left on the board hands the next run of the same case its
    predecessor's summary in the worker's first ``kanban_show`` (#1730).
    """
    # Joined to paths below, by the script and the shell alike.
    task_ids = [t for t in task_ids if t not in _PATH_COMPONENTS]
    fanned_out = [t for t in fanned_out if t not in task_ids and t not in _PATH_COMPONENTS]
    if not task_ids:
        return
    # With no floor every root is the run's own, so its files go from the shell
    # first and still go when python cannot start; with one, the script decides,
    # and the shell clears them afterwards only if the script never ran.
    clear_roots = (
        f"for t in {' '.join(_shell_quote(t) for t in task_ids)}; do "
        f'  rm -rf {_ATTACHMENTS_DIR}/"$t" {_LOGS_DIR}/"$t".log; '
        "done; "
    )
    script = ("" if floor is not None else clear_roots) + _purge_python(task_ids, fanned_out, floor)
    out = _agent_shell(script, timeout)
    queued = False
    if not out.strip():
        # No output: no python, or the exec failed or timed out. The marker says
        # whether the script got as far as sorting the roots; without it the
        # run's own reports must not outlive it. Either way the purge is owed,
        # and nothing in the pod wrote that down.
        marker = _shell_quote(_purge_sorted_marker(task_ids))
        sort_check = f"if [ -e {marker} ]; then rm -f {marker}; else {clear_roots}fi; " if floor is not None else ""
        owed = _agent_shell(sort_check + _owe_script(task_ids, fanned_out, floor), _FALLBACK_CLEAR_TIMEOUT_SECONDS)
        queued = _PURGE_PENDING_PRESENT in owed.split()
    lines = out.splitlines()
    mine = {*task_ids, *fanned_out}
    pending = [t for t in _purge_marked(lines, _PURGE_PENDING_MARKER) if t in mine]
    queued = queued or bool(pending)
    then = (
        "; owed to a later purge, which the next run tries before its agent starts"
        if queued else "; the next run's role-history digest can show their summaries"
    )

    if kept := [t for t in _purge_marked(lines, _PURGE_KEPT_MARKER) if t in mine]:
        _log.warning(
            "cards %s were still running, or in a fan-out with a card that can still run (follow-ups "
            "aside), and stay on the board%s", ", ".join(kept), then,
        )
    foreign = _purge_marked(lines, _PURGE_FOREIGN_MARKER)
    if older := [t for t in foreign if t in task_ids]:
        # Someone else's card, or an earlier repetition's leftover that the
        # front door's create handed back by its key: nothing purges it now.
        _log.warning(
            "left cards %s on the board: the front door's kanban_create returned them, but they were "
            "created before this run started; if one is an earlier run's, its summary can reach the "
            "next run's role-history digest", ", ".join(older),
        )
    if adopted := [t for t in foreign if t in fanned_out]:
        _log.info(
            "left cards %s on the board: not created by the run's own cards (a fan-out of a card "
            "that predates the run, or a card a worker's create handed back by its key)",
            ", ".join(adopted),
        )
    if still := _log_retried(lines, mine):
        _log.info("cards %s, owed by an earlier run's purge, are still on the board", ", ".join(still))
    if _PURGE_DONE_MARKER not in lines:
        _log.warning(
            "could not delete the board rows of cards %s%s (%s)", ", ".join([*task_ids, *fanned_out]), then,
            out[:_LOG_EXCERPT_CHARS] or "no output",
        )


def _purge_python(task_ids: list[str], fanned_out: Sequence[str], floor: int | None) -> str:
    """The shell line that runs :data:`_PURGE_ROWS_SCRIPT` in the agent pod's python."""
    args = " ".join(_shell_quote(a) for a in _purge_argv(task_ids, fanned_out, floor))
    return (
        f"PY={_shell_quote(worker_trajectory.HERMES_PYTHON)}; "
        f'[ -x "$PY" ] || PY={_shell_quote(worker_trajectory.FALLBACK_PYTHON)}; '
        f'"$PY" -c {_shell_quote(_PURGE_ROWS_SCRIPT)} {args}'
    )


def _purge_marked(lines: list[str], marker: str) -> list[str]:
    """The ids the purge script printed after ``marker``."""
    return [parts[1] for parts in map(str.split, lines) if len(parts) > 1 and parts[0] == marker]


def _owe_script(task_ids: list[str], fanned_out: Sequence[str], floor: int | None) -> str:
    """A shell line that writes the whole purge to :data:`_PURGE_PENDING_DIR`, as the script would.

    For a purge that printed nothing, so never wrote what it owes. Shell only:
    python may be what failed. Renamed into place, so a retry never reads half
    a file, and ``first`` is the pod's clock, as the script stamps it.
    """
    name = uuid.uuid4().hex
    tmp, final = f"{_PURGE_PENDING_DIR}/.{name}", f"{_PURGE_PENDING_DIR}/{name}{_PURGE_PENDING_SUFFIX}"
    fields = [json.dumps(list(task_ids)), json.dumps(list(fanned_out)), json.dumps(floor)]
    return (
        f"{{ mkdir -p {_PURGE_PENDING_DIR} && "
        "printf '{\"roots\": %s, \"fanned\": %s, \"floor\": %s, \"first\": %s}' "
        f"{' '.join(_shell_quote(f) for f in fields)} \"$(date +%s)\" > {_shell_quote(tmp)} && "
        f"mv {_shell_quote(tmp)} {_shell_quote(final)} && echo {_PURGE_PENDING_PRESENT}; }} "
        f"|| rm -f {_shell_quote(tmp)}"
    )


def _log_retried(lines: list[str], mine: Collection[str] = ()) -> list[str]:
    """Warn of earlier runs' owed cards the script gave up or found not theirs; return those it still owes."""
    if foreign := [t for t in _purge_marked(lines, _PURGE_FOREIGN_MARKER) if t not in mine]:
        _log.warning(
            "left cards %s on the board for good: an earlier run's owed purge found them not that run's "
            "(created before it started, or not filed by its cards); if one is an earlier run's, its "
            "summary can reach a later run's role-history digest", ", ".join(foreign),
        )
    if abandoned := [t for t in _purge_marked(lines, _PURGE_ABANDONED_MARKER) if t not in mine]:
        _log.warning(
            "gave up purging cards %s: an earlier run's purge has owed them for over %d s; if one "
            "is still on the board, its summary can reach a later run's role-history digest",
            ", ".join(abandoned), _PURGE_PENDING_MAX_AGE_SECONDS,
        )
    owed = [*_purge_marked(lines, _PURGE_KEPT_MARKER), *_purge_marked(lines, _PURGE_PENDING_MARKER)]
    return [t for t in dict.fromkeys(owed) if t not in mine]


def _retry_pending_purges(timeout: float) -> str | None:
    """Take on the purges earlier runs could not finish, before this run's agent is invoked.

    A purge keeps a card it cannot safely delete (it, or a card in its
    fan-out, can still run) and, when the board step fails, every card; each
    leaves a file in :data:`_PURGE_PENDING_DIR` (:data:`_PURGE_ROWS_SCRIPT`).
    A later repetition is a separate process, so the retry happens here: by the
    time the next run starts, the card that was running has usually settled,
    and deleting it now keeps its summary out of this run's role-history
    digest (#4658). What is still owed after this is logged, and returned as
    the reason this run is not independent of it (``None`` when nothing is):
    :meth:`KubeAgentsHarness.run` puts it on the record's errors.
    """
    out = _agent_shell(_purge_python([], [], None), timeout)
    lines = out.splitlines()
    owed: str | None = None
    if still := _log_retried(lines):
        _log.warning(
            "cards %s, left by an earlier run's purge, are still on the board; this run's "
            "role-history digest can show their summaries", ", ".join(still),
        )
        owed = (
            f"cards {', '.join(still)}, which an earlier run's purge owed, were still on the board when "
            "this run started, so its role-history digest could show their summaries"
        )
    if _PURGE_DONE_MARKER not in lines:
        _log.warning(
            "could not retry the purges earlier runs left pending; their cards' summaries can reach "
            "this run's role-history digest (%s)", out[:_LOG_EXCERPT_CHARS] or "no output",
        )
        owed = owed or (
            "the retry of the purges earlier runs left pending failed, so their cards may still have "
            "been on the board and in this run's role-history digest"
        )
    return owed


def _fanned_out_closure(
    awaited: list[str], captured: worker_trajectory.WorkerCapture | None
) -> list[str]:
    """Every card ``awaited``'s workers filed, recursively, from the capture's walk, creators first.

    Only ``fanned_out`` edges (``kanban_worker_children``, who filed whom): the
    walk also follows ``task_links``, which can reach a card someone else filed,
    and the purge deletes what it is given.
    """
    edges: dict[str, list[str]] = {}
    for card in ((captured.summary.get("cards") if captured else None) or []):
        if isinstance(card, dict):
            edges[str(card.get("task") or "")] = [str(c) for c in card.get("fanned_out") or []]
    out = list(dict.fromkeys(awaited))
    for tid in out:
        out.extend(c for c in edges.get(tid, []) if c not in out)
    return out[len(set(awaited)):]


def _purge_with_fan_out(
    task_ids: list[str], timeout: float, floor: int | None, *, read_fan_out: bool = True
) -> None:
    """:func:`_purge_card_state` on ``task_ids`` and every card their workers fanned out.

    A Cluster Agent profile outlives the run, and its digest would carry the
    children's summaries into the next run (#1730). The fan-out comes from a
    worker capture read here; a child still running is archived first, since a
    card that had ended can have a child that has not, and the purge keeps a
    running card. A capture that fails leaves the walk empty: the roots-only
    purge. ``read_fan_out=False`` skips the read on a path that fires because
    the board could not be read, where it would most likely fail too and only
    add an exec's timeout before the purge.
    """
    if not task_ids:
        return
    task_ids = list(task_ids)
    captured = None
    if read_fan_out:
        try:
            captured = worker_trajectory.capture(_agent_shell, task_ids, timeout)
        except Exception as exc:  # noqa: BLE001 - the purge of the roots must still run
            _log.warning("fan-out of cards %s could not be read for the purge: %r", ", ".join(task_ids), exc)
    children = _fanned_out_closure(task_ids, captured)
    statuses = {
        str(c.get("task") or ""): str(c.get("status"))
        for c in ((captured.summary.get("cards") if captured else None) or [])
        if isinstance(c, dict)
    }
    if running := [t for t in children if statuses.get(t) not in _TERMINAL_STATUSES]:
        _archive_stalled_cards(running, timeout, floor=floor)
    _purge_card_state(task_ids, timeout, children, floor)


def _worker_token_buckets(
    by_agent: dict[str, dict[str, int]], unbilled: list[dict[str, str]]
) -> dict[str, Any] | None:
    """The workers' counts in the record's buckets, per profile and summed.

    ``by_agent`` and ``unbilled`` are :class:`worker_trajectory.WorkerCapture`'s
    ``tokens`` and ``unbilled``: hermes' column names per profile, and the
    sessions that reported no counts. Each profile gets the same buckets the
    front door's row is read into, with ``total`` summed per
    :data:`_TOTAL_BUCKETS` (reasoning reported, not added twice), and the
    profiles add up under the top-level keys; ``unbilled`` rides along so a
    partial sum says so in the record. ``None`` when no session reported
    counts, which is not the same as a run whose workers cost nothing.
    """
    if not by_agent:
        return None
    workers: dict[str, Any] = {bucket: 0 for bucket, _ in _SESSION_TOKEN_KEYS}
    workers["total"] = 0
    workers["by_agent"] = {}
    for agent, columns in by_agent.items():
        counts = {bucket: int(columns.get(key) or 0) for bucket, key in _SESSION_TOKEN_KEYS}
        counts["total"] = sum(counts[bucket] for bucket in _TOTAL_BUCKETS)
        workers["by_agent"][agent] = counts
        for bucket, value in counts.items():
            workers[bucket] += value
    workers["unbilled"] = list(unbilled)
    return workers


def _fold_worker_tokens(tokens: dict[str, Any]) -> None:
    """Add the workers' spend into the run's buckets, keeping the router's apart.

    Runs after the front door's session row has replaced the summed envelopes
    (:func:`_canonical_session_tokens`), because that replacement is
    wholesale: folded any earlier, the workers would be overwritten with the
    row. The router's own numbers move under ``front_door`` first, so the
    record keeps both halves and the top level is the run. A run that
    delegated nothing has no ``workers`` key and is left alone, and so is one
    whose workers could not be billed (``workers`` is ``None``): its top level
    stays the router's. Which of the two it was is on the in-process
    ``metadata["worker_trajectory"]`` -- ``None`` when the pod read never ran,
    a summary whose ``errors`` name the unbilled sessions when it did.
    """
    workers = tokens.get("workers")
    if not isinstance(workers, dict):
        return
    buckets = [bucket for bucket, _ in _SESSION_TOKEN_KEYS] + ["total"]
    tokens["front_door"] = {bucket: tokens.get(bucket) for bucket in buckets}
    for bucket in buckets:
        extra = workers.get(bucket)
        if not isinstance(extra, int) or isinstance(extra, bool):
            continue
        current = tokens.get(bucket)
        tokens[bucket] = extra if current is None else current + extra


def _fold_worker_total(tokens: dict[str, Any]) -> None:
    """The inject transport's half of :func:`_fold_worker_tokens`: the workers'
    total into the run's, so ``total`` is everything the run billed on both
    transports.

    Written on the api path's condition, a ``workers`` object: the front
    door's own buckets are copied under ``front_door`` first (its ``total``
    the front door's alone, without the chain's children). The other
    top-level buckets stay the front door's (:func:`_inject_tokens`). A run
    that holds no usage for the chain keeps its null ``total``: folding the
    workers in would let the scorer's liveness rung pass on the workers'
    spend alone, where it reads the task's terminal today.
    """
    workers = tokens.get("workers")
    if not isinstance(workers, dict):
        return
    buckets = [bucket for bucket, _ in _SESSION_TOKEN_KEYS]
    front_door: dict[str, Any] = {bucket: tokens.get(bucket) for bucket in buckets}
    counts = [tokens.get(bucket) for bucket in ("input", "output")]
    front_door["total"] = (
        None if all(c is None for c in counts) else sum(c for c in counts if c is not None)
    )
    tokens["front_door"] = front_door
    extra = workers.get("total")
    current = tokens.get("total")
    if current is None or not isinstance(extra, int) or isinstance(extra, bool):
        return
    tokens["total"] = current + extra


def _sum_tokens(base: dict[str, Any], extra: dict[str, Any]) -> None:
    """Add ``extra``'s token buckets into ``base`` in place.

    ``None`` means "the endpoint did not report this bucket", which is not the
    same as zero: it only becomes a number once some turn reports one.
    """
    for bucket, value in extra.items():
        if value is None:
            continue
        current = base.get(bucket)
        if isinstance(value, bool):
            # A flag (the inject transport's ``usage_partial``): set by any turn.
            base[bucket] = bool(current) or value
        elif isinstance(value, dict):
            # A tier of buckets (the inject transport's ``children``).
            if not isinstance(current, dict):
                current = base[bucket] = {}
            _sum_tokens(current, value)
        else:
            base[bucket] = value if current is None else current + value


def _pending_first(
    task_ids: list[str],
    statuses: dict[str, str],
    is_terminal: Callable[[str], bool] | None = None,
) -> list[str]:
    """Order cards still moving ahead of settled ones, keeping filing order.

    Only matters once :data:`_MAX_AWAITED_TASKS` bites: the cap keeps a prefix,
    so a fan-out whose first cards are already finished would otherwise be
    trimmed to nothing but those and the wait skipped.
    """
    if is_terminal is None:
        is_terminal = lambda t: statuses.get(t) in _TERMINAL_STATUSES
    pending = [t for t in task_ids if not is_terminal(t)]
    return pending + [t for t in task_ids if t not in set(pending)]


def _record_ceiling(
    result: AgentResult,
    observed: list[dict[str, Any]],
    awaited: list[str],
    outstanding: list[str],
    statuses: dict[str, str],
    delegation_timeout: float,
) -> None:
    """Record that ``outstanding`` cards outran the delegation budget.

    With nothing delivered the record holds the acknowledgement alone; the
    marker routes it to its own class in the scorer rather than a graded
    failure of the agent under test. A partial delivery keeps the plain report
    and grades on what arrived. Both delegation waits end their deadline path
    here, so the two transports cannot drift on what the scorer reads.
    """
    if not outstanding:
        return
    report = (
        "delegated tasks did not finish within "
        f"{delegation_timeout:.0f}s: "
        + ", ".join(f"{t} ({statuses.get(t, 'unknown')})" for t in outstanding)
    )
    if not delivered_results(observed, awaited) and not paused_questions(observed, awaited):
        report = f"{DELEGATION_CEILING_MARKER}: {report}"
    result.errors.append(report)


def _fold_status_turn(base: AgentResult, turn: AgentResult, *, settled: bool) -> None:
    """Fold a status turn's *accounting* into the result, and nothing else.

    Waiting is the harness's own bookkeeping and may not be charged to the agent
    under test, so the poll turns' tool calls stay out of the trajectory and the
    tool counts.

    Text accumulates rather than superseding, but only from a turn that
    ``settled`` a card. Which turn holds the answer is not knowable up front: on
    a simple task it is the delegating turn ("created, the id is ...") and on a
    delegated investigation it is the last poll ("root cause: ..."). A turn
    reporting a card still running has nothing to add, and repeated "still
    running" restatements sink a task that asked for one sentence.

    What accumulates is the turn's *closing* message, not its whole text. This
    endpoint replays tool calls but not messages; reading the closing message
    means a change to that costs an omission rather than a garbled answer.

    Tokens accumulate, because usage is per turn rather than cumulative. The
    session row supersedes the sum when it is reachable.
    """
    answer = str(turn.metadata.get("final_message") or turn.output)
    if settled and answer.strip() and answer.strip() not in base.output:
        base.output = "\n\n".join(filter(None, [base.output, answer]))
        # Deliberately NOT folded into metadata["final_message"]: a poll
        # turn's closer is the router reciting progress, not the answer the
        # user receives. Run-level final_message is composed of the
        # delegating turn's own closer plus the delivered card results and
        # artifacts (_append_final via _settle) -- letting a later recital
        # overwrite it would replace "created, the id is 7" with "the card
        # settled", which is exactly the sentence the exact checks must not
        # grade.
    _sum_tokens(base.tokens, turn.tokens)
    for key in ("response_id", "response_status"):
        if turn.metadata.get(key) is not None:
            base.metadata[key] = turn.metadata[key]


def _numeric_env(name: str, default: str, cast: Any) -> Any:
    """Read a numeric env var, naming it in the error rather than the value."""
    raw = os.environ.get(name, default)
    try:
        return cast(raw)
    except ValueError:
        raise ValueError(f"{name} must be numeric, got {raw!r}") from None


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    detail = exc.read().decode("utf-8", errors="replace")
    try:
        return json.loads(detail).get("error", {}).get("message", detail)
    except (json.JSONDecodeError, AttributeError):
        return detail


class _TransportError(RuntimeError):
    """A turn that failed at the transport level or returned a server failure reason.

    Covers turns that never reached the agent, came back unreadable, or returned
    an HTTP error. When ``failure_reason`` is populated from ``X-Hermes-Failure-Reason``,
    the turn reached the agent handler and was classified (e.g. rate limit, billing,
    or tool error) rather than failing invisibly in transit.

    ``retryable`` says whether issuing the same request again could plausibly
    succeed. It is False by default so a new raise site has to opt in.
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        failure_reason: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.failure_reason = failure_reason
        self.status_code = status_code


# Gateway statuses a proxy in front of the agent emits when the upstream is
# gone or saturated -- the pod restarted, the tunnel died -- and which clear
# once it is back. 429 is the endpoint's own admission control ("Too many
# concurrent runs"): the rejected request itself never reached an agent --
# true of an opening turn and of a status poll alike, where the delegating
# turn already ran but this poll was refused at the door -- and the condition
# clears when a slot frees, the same run class as a saturated gateway. On
# pure transport exhaustion both turn paths deliberately end in _infra_failure rather than
# grading a partial record: see _DelegationTransportExhausted for why settling
# the cards into a record that is about to be replaced wholesale is not a
# rescue. A client error (non-429 4xx) or a body that is not JSON is an
# answer about the request itself and repeating the request cannot change it:
# a handler that raised will raise again, so those remain graded agent errors.
# On the opening turn, a non-retryable 5xx is given one bounded retry to clear
# transient endpoint races (such as the .env reload race, #2430); if it recurs,
# it remains a graded agent error.
# When the server attaches X-Hermes-Failure-Reason on an opening request,
# the turn executed; a rate-limit or billing reason is routed to infrastructure
# on the opening turn, while any other failure reason (or any failure reason
# on subsequent answer turns) returns an errored result directly ahead of any
# transport retry so the executed turn is graded as an agent error.
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})


def _connection_dropped(exc: BaseException) -> bool:
    """Whether ``exc`` is a connection lost in flight rather than a timeout.

    A reset or a half-closed keepalive says the socket went away and a fresh
    one may not; a timeout says the request may still be running on the other
    end, and re-issuing it would spend the whole HTTP budget a second time for
    a turn that could yet return. ``URLError`` wraps the real ``OSError`` in
    ``reason``, so unwrap before testing. ``card_wake._CONNECTION_DROPPED``
    mirrors this for the in-pod card-wake turn, which cannot import it; a
    test pins the two to one table.
    """
    reason = getattr(exc, "reason", None)
    if isinstance(reason, BaseException):
        exc = reason
    if isinstance(exc, TimeoutError):
        return False
    return isinstance(exc, ConnectionError | http.client.IncompleteRead)


def _write_turn_timing(turn1_s: float) -> None:
    """Write the opening turn's seconds to ``KUBE_AGENTS_TIMING_FILE``."""
    _write_sidecar(
        _TIMING_FILE_ENV, {_TIMING_TURN1_KEY: round(turn1_s, _TIMING_DECIMALS)}, "turn timing"
    )


def _put_model_time(values: dict[str, Any]) -> None:
    """Put the run's model-time keys in ``KUBE_AGENTS_TIMING_FILE``, beside what the run wrote.

    The opening turn's seconds are written during the run and replace the
    file; the model time comes after it and keeps them. Whatever model-time
    key the file already held goes first, so a file left by an earlier run
    never lends this one its sum. A file that is absent stays absent when
    there is nothing to add.
    """
    path = os.environ.get(_TIMING_FILE_ENV)
    if not path:
        return
    current: dict[str, Any] = {}
    try:
        loaded = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            current = loaded
    except (OSError, ValueError):
        pass
    kept = {key: value for key, value in current.items() if key not in model_time.TIMING_KEYS}
    if not values and kept == current:
        return
    _write_sidecar(_TIMING_FILE_ENV, {**kept, **values}, _MODEL_TIME_LABEL)


def _platform_ran_the_turn_alone(metadata: dict[str, Any]) -> bool:
    """Whether the inject door said the turn ran on no session pod and minted no child task.

    Both answers have to be there: a key the door did not send, or sent as
    null because its read had no task to look at, is not a yes.
    """
    pod, children = metadata.get(_META_SESSION_POD), metadata.get(_META_CHILD_COUNT)
    return pod == _NO_SESSION_POD and type(children) is int and children == _NO_CHILD_TASKS


def _opening_ceiling(floor: int | None, metadata: dict[str, Any]) -> int | None:
    """The pod-clock second by which the opening turn had returned, or ``None`` when it cannot be said.

    An upper bound, from the two clocks the harness has: the pod's at the
    floor, and its own from asking for the floor to the turn's return
    (:meth:`KubeAgentsHarness._note_opening_return`). The pod read its clock
    after it was asked, and the floor is that clock rounded down, so the
    turn returned no later than the floor plus one second plus that
    stretch, rounded up, and every model call of the turn began before it.
    """
    after = metadata.get(_META_OPENING_AFTER_FLOOR)
    if floor is None or isinstance(after, bool) or not isinstance(after, (int, float)) or after < 0:
        return None
    return floor + _POD_CLOCK_ROUNDING_SECONDS + math.ceil(after)


def _write_model_time(result: AgentResult, prompt: str, floor: int | None) -> None:
    """Add the run's model-call seconds to ``KUBE_AGENTS_TIMING_FILE`` (:mod:`model_time`).

    The front door's session is the api transport's ``X-Hermes-Session-Id``
    or the session the inject door's contextId runs in, summed up to its
    opening turn's return when that is known; the workers' come timed from
    the worker read.
    ``floor`` is the run's pod-clock floor, which the read tests the span
    store against. The sum is ``llm_s`` only when these are all of the
    run's sessions and each was read in full (:mod:`model_time` lists what
    that takes). Tested here, each a reason ``llm_partial_why`` records
    beside ``llm_partial_s``: a run that opened with a bench directive,
    has no floor, never reached the settle step, left a card or a session
    unread in its worker read, held an attempt that has not ended or ended
    on an outcome outside ``worker_trajectory.OUTCOMES_A_WORKER_GIVES``,
    recorded an error, named no front-door session or got no answer from
    its read, came through the inject door without the door saying the
    platform agent ran the turn alone, or whose opening turn cannot be
    told from another: its return is not known, or its session does not
    show exactly one turn begun by then. With no floor the return's
    reason is held back: the floor's says it.
    Nothing is read when the file is not asked for, and no sum is written
    when no session was timed.
    """
    if not os.environ.get(_TIMING_FILE_ENV):
        return
    gaps: list[str] = []
    if prompt.strip().startswith(_BENCH_DIRECTIVE_PREFIX):
        gaps.append(_WHY_DIRECTIVE)
    if floor is None:
        # Both pod reads hold a session's calls against the pod's clock at
        # the run's start, and the opening turn's bound is built on it.
        # Unread, no session is whole and there is no bound. The cause is
        # named here and the bound's own reason is held back below; each
        # timed session still comes back not whole and is counted under
        # ``model_time.PARTIAL_SESSIONS``.
        gaps.append(_WHY_NO_FLOOR)
    if _META_WORKER_TRAJECTORY not in result.metadata:
        # The settle step leaves the key on every run it reaches, card or no
        # card. A run that never got there (the wait turned off, a flow that
        # returns before it) may have filed a card whose worker nobody read.
        gaps.append(_WHY_NOT_SETTLED)
    if worker_trajectory.lost_a_session(result.trajectory):
        gaps.append(_WHY_WORKER_GAP)
    summary = result.metadata.get(_META_WORKER_TRAJECTORY)
    if worker_trajectory.stopped_a_worker(summary):
        # hermes closes an attempt over a worker that ran past its runtime,
        # lost its claim or died, and the card can still finish on a later
        # attempt with no error on the run. A worker stopped inside a model
        # call leaves no span of it, and its session can still carry the end
        # stamp, so the pod read alone would call that session whole. Told
        # by the attempt's outcome alone: a stop of the image's that closes
        # an attempt as completed or blocked is not seen (:mod:`model_time`).
        gaps.append(_WHY_WORKER_STOPPED)
    if result.has_errors():
        # A turn the harness gave up on, a task that did not complete, a
        # card archived at the delegation ceiling: each puts a line on
        # ``errors``, and each can stop an agent inside a model call,
        # which then writes no span.
        gaps.append(_WHY_ERROR)
    sessions = model_time.worker_sessions(summary)
    front = str(result.metadata.get(_META_SESSION_ID) or "")
    if not front:
        # The inject door names a conversation, and its hermes session holds
        # the platform agent's calls only. A turn that ran on a session pod,
        # or whose chain minted child tasks, made calls that are in no store
        # read here or that the session read here is not known to hold all
        # of, so anything but the door's own word that neither happened is
        # a part: a door too old to say, and a route added later, too.
        front = board.api_session_id(str(result.metadata.get(_META_CONTEXT_ID) or ""))
        if front and not _platform_ran_the_turn_alone(result.metadata):
            gaps.append(_WHY_DOOR_SILENT)
    if front:
        # The session goes on after the opening turn: hermes wakes it when a
        # card sends word back, and the api transport asks it for status.
        # Calls are summed up to the turn's return. They are the turn's own,
        # each with its span, only when the session had begun no other turn
        # by then: a wake that came early or an attempt the harness gave up
        # on runs beside the turn and shares its spans.
        ceiling = _opening_ceiling(floor, result.metadata)
        if ceiling is None and floor is not None:
            gaps.append(_WHY_NO_CEILING)
        try:
            read = model_time.read_front_door(
                model_time.with_floor(_agent_shell, floor),
                front,
                _EXEC_TIMEOUT,
                root=worker_trajectory.DATA_ROOT,
                state_file=board.STORE_FILE,
                python=worker_trajectory.HERMES_PYTHON,
                fallback=worker_trajectory.FALLBACK_PYTHON,
                ceiling=ceiling,
            )
        except model_time.Unread:
            gaps.append(_WHY_FRONT_UNREAD)
        else:
            sessions.insert(0, read.time)
            if ceiling is not None and read.time is not None and read.turns != 1:
                gaps.append(_WHY_OTHER_TURN)
    else:
        gaps.append(_WHY_NO_FRONT_DOOR)
    gaps += model_time.shortfalls(sessions)
    _put_model_time(model_time.run_timing(sessions, gaps) or {})


def _write_chat_shape(result: AgentResult) -> None:
    """Write the delivered reply's shape to ``KUBE_AGENTS_SHAPE_FILE``.

    Nothing is written for a run whose reply the thread never showed: none
    at all, a silence marker the gateway swallows, or an inject answer
    adopted from the stream because the relay posted nothing. The inject
    transport counts the posts it saw; the api transport leaves the count to
    the final message's delivered sections.
    """
    final_message = str(result.metadata.get("final_message") or "")
    if is_intentional_silence_response(final_message) or result.metadata.get("outcome") == inject.OUTCOME_STREAM_TERMINAL:
        return
    posts = result.metadata.get("window_posts")
    shape = chat_shape.measure(
        final_message,
        posts if isinstance(posts, int) and not isinstance(posts, bool) else None,
    )
    if shape is not None:
        _write_sidecar(_SHAPE_FILE_ENV, shape, "reply shape")


def _write_worker_memory(result: AgentResult) -> None:
    """Write the workers' session-search and memory calls to
    ``KUBE_AGENTS_WORKER_MEMORY_FILE`` (:mod:`kube_agents_bench.worker_memory`),
    with an empty ``calls`` when they made none, so a missing file means the
    run was not recorded."""
    if not os.environ.get(_WORKER_MEMORY_FILE_ENV):
        return
    _write_sidecar(_WORKER_MEMORY_FILE_ENV, worker_memory.record(result.trajectory), "worker memory calls")


def _write_prior_prs(result: AgentResult) -> None:
    """Write the run's reads of pull requests to ``KUBE_AGENTS_PRIOR_PRS_FILE``
    (:mod:`kube_agents_bench.prior_prs`), an empty list when it made none, so a
    missing file means the run was not recorded."""
    if not os.environ.get(_PRIOR_PRS_FILE_ENV):
        return
    payload = prior_prs.record(result.trajectory, result.metadata.get("worker_commands"))
    _write_sidecar(_PRIOR_PRS_FILE_ENV, payload, "pull request lookups")


def _write_scratch_reads(result: AgentResult) -> None:
    """Write the run's reads of the sandbox's scratch directory to
    ``KUBE_AGENTS_SCRATCH_READS_FILE`` (:mod:`kube_agents_bench.scratch_reads`),
    with an empty ``reads`` when it made none, so a missing file means the run
    was not recorded."""
    if not os.environ.get(_SCRATCH_READS_FILE_ENV):
        return
    _write_sidecar(_SCRATCH_READS_FILE_ENV, scratch_reads.record(result.trajectory), "scratch reads")


def _eval_run_identity(run_id: str) -> dict[str, str]:
    """The tag ``<run>/<case>/<rep>`` for ``run_id``, with its parts.

    The case and repetition are ``EVAL_CASE_ID`` and ``EVAL_REPETITION`` as the
    presubmit exports them, ``adhoc`` and ``1`` outside it, as on the inject path.
    """
    case = os.environ.get(_EVAL_CASE_ID_ENV, "").strip() or _EVAL_CASE_FALLBACK
    repetition = os.environ.get(_EVAL_REPETITION_ENV, "").strip() or _EVAL_REPETITION_FALLBACK
    return _eval_run_record(run_id, case, repetition)


def _eval_run_record(run_id: str, case: str, repetition: str) -> dict[str, str]:
    """What ``KUBE_AGENTS_EVAL_RUN_FILE`` holds: the tag ``<run>/<case>/<rep>`` and its parts.

    The one shape both transports write; the inject path's conversation key
    is the same triple joined the same way.
    """
    return {
        _EVAL_RUN_KEY: _EVAL_RUN_SEPARATOR.join((run_id, case, repetition)),
        _EVAL_RUN_ID_KEY: run_id,
        _EVAL_RUN_CASE_KEY: case,
        _EVAL_RUN_REPETITION_KEY: repetition,
    }


def _write_eval_run(identity: dict[str, str]) -> None:
    """Write the invocation's eval run tag to ``KUBE_AGENTS_EVAL_RUN_FILE``."""
    _write_sidecar(_EVAL_RUN_FILE_ENV, identity, "eval run tag")


def _write_sidecar(env: str, payload: dict[str, Any], what: str) -> None:
    """Write ``payload`` as JSON to the file ``env`` names, when it names one.

    Best effort, like the worker logs: a file that will not write is logged
    and never changes the run. The temp file and ``os.replace`` make sure a
    reader never sees half a file.
    """
    path = os.environ.get(env)
    if not path:
        return
    target = Path(path)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, target)
    except OSError as exc:
        _log.warning("could not write the %s to %s: %s", what, target, exc)
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _post_turn(
    url: str, body: dict[str, Any], headers: dict[str, str], timeout: float
) -> tuple[AgentResult, str]:
    """POST one turn and parse the reply, for the opening prompt and every poll.

    Returns:
        The parsed result and the session id header (``""`` when absent).

    Raises:
        _TransportError: The request failed or the reply was not a JSON object.
    """
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
            session_id = response.headers.get(_SESSION_ID_HEADER, "")
    except urllib.error.HTTPError as exc:
        failure_reason = (
            exc.headers.get(_FAILURE_REASON_HEADER) if exc.headers else None
        )
        if failure_reason is not None:
            failure_reason = failure_reason.strip()
        retryable = exc.code in _RETRYABLE_STATUSES and failure_reason is None
        raise _TransportError(
            f"HTTP {exc.code} from agent endpoint: {_http_error_detail(exc)}",
            retryable=retryable,
            failure_reason=failure_reason,
            status_code=exc.code,
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        # Timeouts, resets, and mid-read protocol failures: transport bugs.
        raise _TransportError(
            f"{type(exc).__name__}: {exc}", retryable=_connection_dropped(exc)
        ) from exc
    except ValueError as exc:
        # A body that is neither UTF-8 nor JSON: a handler answered, so this
        # is an answered agent turn, not an unreached transport drop.
        raise _TransportError(
            f"{type(exc).__name__}: {exc}",
            retryable=False,
        ) from exc

    if not isinstance(payload, dict):
        raise _TransportError(
            f"agent endpoint returned non-object JSON: {type(payload).__name__}"
        )
    return parse_response(payload), session_id


# Placeholders a case prompt may use for the cluster the agent itself runs on,
# expanded from AGENT_CLUSTER_CONTEXT before the prompt is sent
# (:func:`expand_agent_cluster_placeholders`). The runner substitutes only
# {{CLUSTER_NAME}} and {{PROJECT_ID}}; a delegation to the generic cluster
# profile needs the location too.
AGENT_CLUSTER_PROJECT_PLACEHOLDER = "{{AGENT_CLUSTER_PROJECT}}"
AGENT_CLUSTER_LOCATION_PLACEHOLDER = "{{AGENT_CLUSTER_LOCATION}}"
AGENT_CLUSTER_NAME_PLACEHOLDER = "{{AGENT_CLUSTER_NAME}}"
_AGENT_CLUSTER_PLACEHOLDERS = (
    AGENT_CLUSTER_PROJECT_PLACEHOLDER,
    AGENT_CLUSTER_LOCATION_PLACEHOLDER,
    AGENT_CLUSTER_NAME_PLACEHOLDER,
)
_GKE_CONTEXT_PARTS = re.compile(r"gke_(?P<project>[^_]+)_(?P<location>[^_]+)_(?P<cluster>[^_]+)")
# How long reading a renamed context's cluster entry from the kubeconfig may take.
_KUBECONFIG_READ_TIMEOUT_S = 15
# The cluster entry a kubeconfig context points at.
_CONTEXT_CLUSTER_JSONPATH = "jsonpath={.contexts[0].context.cluster}"


def _kubeconfig_context_cluster(context: str) -> str | None:
    """The kubeconfig cluster entry ``context`` points at, or ``None`` when unread.

    ``gcloud container clusters get-credentials`` names both the context and
    the cluster entry ``gke_<project>_<location>_<cluster>``; renaming the
    context (``kubectl config rename-context``) leaves the cluster entry's
    name as it was, so a renamed context still says which cluster it reaches.
    """
    try:
        proc = subprocess.run(
            ["kubectl", "config", "view", "--minify", "--context", context, "-o", _CONTEXT_CLUSTER_JSONPATH],
            capture_output=True,
            text=True,
            timeout=_KUBECONFIG_READ_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def expand_agent_cluster_placeholders(prompt: str, context: str | None) -> tuple[str, str | None]:
    """``prompt`` with the agent's own cluster written in, and the setup problem, if any.

    A prompt that names none of the placeholders is returned as it is,
    whatever the context. One that names any needs ``context`` to be a GKE
    kubectl context (``gke_<project>_<location>_<cluster>``), or a renamed one
    whose kubeconfig cluster entry still has that form; otherwise the second
    value says why, and the caller records the run as a setup failure, never
    as the model's.
    """
    if not any(p in prompt for p in _AGENT_CLUSTER_PLACEHOLDERS):
        return prompt, None
    context = (context or "").strip()
    match = _GKE_CONTEXT_PARTS.fullmatch(context)
    if match is None and context:
        match = _GKE_CONTEXT_PARTS.fullmatch(_kubeconfig_context_cluster(context) or "")
    if match is None:
        return prompt, (
            "the case prompt names the agent's cluster ({{AGENT_CLUSTER_*}}), but "
            f"AGENT_CLUSTER_CONTEXT is {'unset' if not context else repr(context)}, "
            "neither a gke_<project>_<location>_<cluster> context nor one whose "
            "kubeconfig cluster entry is"
        )
    return (
        prompt.replace(AGENT_CLUSTER_PROJECT_PLACEHOLDER, match["project"])
        .replace(AGENT_CLUSTER_LOCATION_PLACEHOLDER, match["location"])
        .replace(AGENT_CLUSTER_NAME_PLACEHOLDER, match["cluster"]),
        None,
    )


# Placeholders for a seeded-fleet fixture's cluster, by the role it plays:
# {{FLEET_CLUSTER_PROJECT:crashloop-workload}} and its LOCATION and NAME
# siblings. A single-cluster profile has to be told its target, and a case
# names the fixture's cluster by role, never by name (kube_agents_bench.fleet).
# Expanded from the context hack/fleet-kubeconfigs.sh writes
# (:func:`expand_fleet_cluster_placeholders`).
_FLEET_CLUSTER_PLACEHOLDER = re.compile(
    r"\{\{FLEET_CLUSTER_(PROJECT|LOCATION|NAME):(" + fleet.ROLE_PATTERN.pattern + r")\}\}"
)


def expand_fleet_cluster_placeholders(prompt: str) -> tuple[str, str | None]:
    """``prompt`` with each named fixture role's cluster written in, and the
    setup problem, if any.

    A role the runner didn't resolve (no fleet context, no slot for the role,
    or a slot it never reached) is a setup failure the caller records as
    infrastructure, never the model's: the run can't be asked about a cluster
    nobody provisioned.
    """
    roles = {m.group(2) for m in _FLEET_CLUSTER_PLACEHOLDER.finditer(prompt)}
    if not roles:
        return prompt, None
    project = fleet.provisioned_project()
    if not project:
        return prompt, (
            "the case prompt names a fleet fixture's cluster ({{FLEET_CLUSTER_*:<role>}}), but the "
            "runner recorded no fleet project (hack/fleet-kubeconfigs.sh did not run)"
        )
    clusters = fleet.recorded_clusters()
    resolved: dict[str, tuple[str, str]] = {}
    for role in sorted(roles):
        try:
            slot = fleet.slot_of_role(role)
        except fleet.FleetRoleUnresolved as exc:
            return prompt, f"fleet role {role!r}: {exc}"
        name, location = clusters.get(slot, ("", ""))
        if not name or not location:
            return prompt, f"fleet role {role!r}: the runner never reached slot {slot!r}, so its cluster is unknown"
        resolved[role] = (name, location)

    def value(m: re.Match[str]) -> str:
        name, location = resolved[m.group(2)]
        return {"PROJECT": project, "LOCATION": location, "NAME": name}[m.group(1)]

    return _FLEET_CLUSTER_PLACEHOLDER.sub(value, prompt), None


# The job's GitOps repository, for a prompt that has to name it: the
# version-control skill writes only to the repository its task names, and the
# repository differs per pool project. Read from BENCH_GITOPS_REPO, which
# hack/ci-eval-pr.sh exports and the forge checks read (github_writes), so the
# prompt names the repository the checks grade. Not {{GITOPS_REPO}}: that one
# is bench/hack/run-gitops-pilot.sh's, rendered into its own task copies.
GITOPS_REPO_PLACEHOLDER = "{{BENCH_GITOPS_REPO}}"


def expand_gitops_repo_placeholder(prompt: str) -> tuple[str, str | None]:
    """``prompt`` with the job's GitOps repository written in, and the setup
    problem, if any.

    A prompt that doesn't name the placeholder is returned as it is. One that
    does needs ``BENCH_GITOPS_REPO``; without it the run is a setup failure the
    caller records as infrastructure, never the model's.
    """
    if GITOPS_REPO_PLACEHOLDER not in prompt:
        return prompt, None
    repo = os.environ.get(github_writes.GITOPS_REPO_ENV_VAR, "").strip().strip("/")
    if not repo or any(ch.isspace() for ch in repo):
        return prompt, (
            f"the case prompt names the job's GitOps repository ({GITOPS_REPO_PLACEHOLDER}), but "
            f"{github_writes.GITOPS_REPO_ENV_VAR} is {'unset' if not repo else repr(repo)}"
        )
    return prompt.replace(GITOPS_REPO_PLACEHOLDER, repo), None


# Every bench directive this harness acts on, as the first line of a prompt
# opens with it (each module's own constant). A first line opening with
# ``[bench:`` and none of these is a directive the harness would otherwise
# send to the agent as text (_unknown_directive). The seed directive
# (board_seed.DIRECTIVE) is not here: run() takes that line off before any
# reader below sees the prompt.
_BENCH_DIRECTIVE_PREFIX = profile_hook.BENCH_DIRECTIVE
_KNOWN_DIRECTIVES = (
    card_wake.QUESTION_DIRECTIVE,
    card_wake.BLOCK_DIRECTIVE,
    stop_hook.STOP_DIRECTIVE,
    stop_hook.MID_TURN_DIRECTIVE,
    stop_hook.CARD_WAIT_DIRECTIVE,
    a2a_door.DIRECTIVE,
    # The console directive as whole tokens, closed or followed by a space
    # (which parse refuses as a field): a longer name with its prefix
    # ([bench:console-x]), or an unclosed one, is a directive this harness
    # doesn't know, refused as infrastructure before it reaches any reader.
    console_directive.DIRECTIVE + console_directive.DIRECTIVE_END,
    console_directive.DIRECTIVE + " ",
    pushed_report.DIRECTIVE,
    idle_reply.DIRECTIVE,
    templated_reply.DIRECTIVE,
    multi_conversation.DIRECTIVE,
    profile_hook.PROFILE_DIRECTIVE,
    slack.HOME_POST_DIRECTIVE,
    session_cap.DIRECTIVE,
    burst_reads.DIRECTIVE,
    planted_report.DIRECTIVE,
    option_click.DIRECTIVE,
)
# Directives this harness once acted on and no longer does, each with what the
# case should say instead: still refused as unknown, but with a reason that
# names the retirement rather than a grader older than the case.
_RETIRED_DIRECTIVES = {
    "[bench:reply-under-relayed-report]": (
        f"retired (#8000); move the case to {planted_report.DIRECTIVE}, which plants the report it replies under"
    ),
}


def _inject_door_access() -> tuple[str, str, Callable[..., None]]:
    """The inject door's base URL, its bearer token, and a respawn for the
    tunnel to it, as :meth:`KubeAgentsHarness._execute_inject` resolves them:
    ``AGENT_INJECT_URL`` given outright is somebody else's tunnel, with
    nothing to respawn; otherwise the loopback port this process forwards.

    Raises:
        planted_report.PlantUnavailable: ``AGENT_INJECT_TOKEN`` is unset.
    """
    token = os.environ.get("AGENT_INJECT_TOKEN", "").strip()
    if not token:
        raise planted_report.PlantUnavailable("AGENT_INJECT_TOKEN is unset and the inject door authenticates every read")
    base_url = os.environ.get("AGENT_INJECT_URL")
    if base_url:
        return base_url, token, lambda **_: None
    local_port = int(os.environ.get("AGENT_INJECT_LOCAL_PORT") or _INJECT_DEFAULT_LOCAL_PORT)
    agent_service = os.environ.get("AGENT_SERVICE_NAME", _DEFAULT_AGENT_SERVICE_NAME)
    service = os.environ.get("AGENT_INJECT_SERVICE") or (agent_service + _INJECT_SERVICE_SUFFIX)

    def _respawn(*, reset: bool, after_standby: bool = False) -> None:
        _forward_inject_door(local_port, agent_service, service, reset=reset, after_standby=after_standby)

    return f"http://127.0.0.1:{local_port}", token, _respawn



def _plant_on_inject_door(
    base_url: str,
    token: str,
    conversation: str,
    text: str,
    respawn: Callable[..., None] | None = None,
    *,
    alert_run: bool = False,
    durable: bool = False,
    source: str = "",
) -> str:
    """Plant ``text`` as a kept report on ``conversation`` through the inject
    door's eval-only route (``inject.PLANT_REPORT_SUFFIX``) and return the root
    the gateway kept it under.

    With ``alert_run``, the body asks the door to plant the report as the post
    of an alert route's run (``inject.PLANT_ALERT_RUN_FIELD``), and the answer
    must have the same mark. A door from before the mark plants the report
    without it; a run on that plant would grade a turn under a report with no
    mark, so the plant is unavailable.

    With ``durable``, the body asks the door to also store the report at the
    conversation's thread address (``inject.PLANT_DURABLE_FIELD``), with
    ``source`` as the stored row's source (``inject.PLANT_SOURCE_FIELD``) when
    it is set; ``conversation`` must be an inject thread
    (``inject.INJECT_THREAD_KEY_PREFIX``), or the door refuses it. The answer
    must say the plant was stored, with the same source: a door from before
    the option stores nothing, so the plant is unavailable. ``source`` without
    ``durable`` is an authoring error.

    With ``respawn``, a plant a gateway standby refused (a 503 naming a
    Retry-After, with two replicas) is sent again through a respawned tunnel,
    which finds the Lease holder (:func:`_transport_retrying`). Only a
    standby's answer is retried, because a standby plants nothing. Any other failure may have
    come after the gateway kept the report (a connection lost before the
    answer, or a 502 or 504 from a proxy in front of the door), and sending
    it again could plant it twice, so it is raised at once.

    Raises:
        planted_report.PlantUnavailable: The door refused the shape (an older
            gateway, or an install without the eval route), could not be
            reached, stayed standby past the transport ceiling, answered
            with no root, or answered a plant that asked for the alert-run
            mark without that mark, or a durable plant without saying that it
            was stored with its source.
        ValueError: ``source`` without ``durable``.
    """
    if source and not durable:
        raise ValueError("a plant's source goes with a durable plant alone")
    url = base_url + inject.CONVERSATIONS_PATH + urllib.parse.quote(conversation, safe="") + inject.PLANT_REPORT_SUFFIX
    payload: dict[str, Any] = {"text": text}
    if alert_run:
        payload[inject.PLANT_ALERT_RUN_FIELD] = True
    if durable:
        payload[inject.PLANT_DURABLE_FIELD] = True
    if source:
        payload[inject.PLANT_SOURCE_FIELD] = source

    def _post() -> Any:
        return inject._request(url, inject.SUBMIT_TIMEOUT_SECONDS, token, payload)

    def _only_a_standby_is_retried(exc: inject.InjectUnavailable) -> None:
        if not exc.answered or exc.retry_after is None:
            _log.warning("inject: the plant failed and is not sent again, as it may have landed: %s", exc)
            raise exc

    try:
        if respawn is None:
            body = _post()
        else:
            body = _transport_retrying(_post, what="the plant", respawn=respawn, on_failure=_only_a_standby_is_retried)
    except inject.InjectUnavailable as exc:
        raise planted_report.PlantUnavailable(f"the inject door did not plant the report: {exc}") from exc
    root = body.get("root")
    if not isinstance(root, str) or not root:
        raise planted_report.PlantUnavailable(f"the inject door answered the plant without a root: {sorted(body)}")
    if alert_run and body.get(inject.PLANT_ALERT_RUN_FIELD) is not True:
        raise planted_report.PlantUnavailable(
            f"the inject door planted the report under {root} without the alert-run mark "
            f"({inject.PLANT_ALERT_RUN_FIELD}): its gateway is from before the mark"
        )
    if durable and (body.get(inject.PLANT_DURABLE_FIELD) is not True or (source and body.get(inject.PLANT_SOURCE_FIELD) != source)):
        raise planted_report.PlantUnavailable(
            f"the inject door planted the report under {root} without storing it with source {source!r} "
            f"({inject.PLANT_DURABLE_FIELD}): its gateway is from before the durable plant"
        )
    return root


#: How long a kept report may take to arrive after the opening turn ends: the
#: card it filed may still be running when the turn answers. The gateway's
#: default delegation timeout.
_KEPT_REPORT_WAIT_SECONDS = 1800
#: The prefix the gateway puts on an inject conversation's key (``injectKeyPrefix``
#: in ``a2a/gateway/inject.go``): the session key a session pod is annotated with.
_INJECT_KEY_PREFIX = "inject:"
#: The opening turn's message-id suffix, so it never shares the reply's id.
_OPENING_SUFFIX = "-opening"
#: The suffix of an option click's message id (:mod:`option_click`), so the
#: click never shares the id of the ask that runs before it.
_OPTION_CLICK_SUFFIX = "/click"
#: Why a click POST with no reply ends the run as infrastructure. The door may
#: have the click. It answers a second POST of it with the whole transcript,
#: or it delivers the click again (``answerDuplicate`` and ``handleInject`` in
#: ``a2a/gateway/inject.go``). Neither is its first answer to the click.
# The failure text of a click whose answer the door gave from the click's
# first submission (a deduplicated answer).
_CLICK_ANSWER_DEDUPLICATED = (
    "the door answered the click as a repeat of its message id, so its answer is the whole transcript "
    "and what the click got is unknown"
)
_CLICK_REPLY_LOST = "the reply to the click was lost, so the first answer of the door is not known; the click was not sent again"
_KEPT_REPORT_POLL_SECONDS = 5
#: How long the inject door may take to answer after the restart.
_DOOR_BACK_WAIT_SECONDS = 120
#: The worker's log line when it put the gateway's report ahead of a reply
#: (``withPushedReport`` in ``a2a/worker-adapter/adapter.go``).
_REPORT_ATTACHED_LOG = "pushed report attached from the gateway's relay"


def _kubectl_in_namespace(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """``kubectl <args>`` in the agent's namespace and context (:data:`gateway_restart.Kubectl`)."""
    cmd = ["kubectl", *args, "-n", os.environ.get("AGENT_NAMESPACE", _DEFAULT_AGENT_NAMESPACE)]
    context = os.environ.get("AGENT_CLUSTER_CONTEXT")
    if context:
        cmd.extend(["--context", context])
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def _read_conversation(base_url: str, token: str, conversation: str, respawn: Callable[..., None]) -> dict[str, Any]:
    """One read of ``conversation``'s whole transcript through the inject door,
    with a standby's 503 retried through a respawned tunnel."""
    url = base_url + inject.CONVERSATIONS_PATH + urllib.parse.quote(conversation, safe="") + "?after=0&wait=0"
    return _transport_retrying(
        lambda: inject._request(url, inject.SUBMIT_TIMEOUT_SECONDS, token), what="the conversation read", respawn=respawn
    )


def _last_kept_report(body: dict[str, Any]) -> tuple[str, str] | None:
    """The root and text of the newest report the gateway kept on the
    conversation (an entry marked ``report`` and ``kept`` with a ``replyTo``), or ``None``."""
    for entry in reversed(body.get("entries") or []):
        if (
            isinstance(entry, dict)
            and entry.get(inject.ENTRY_REPORT_FIELD) is True
            and entry.get("kept") is True
            and entry.get(inject.ENTRY_REPLY_TO_FIELD)
        ):
            return str(entry[inject.ENTRY_REPLY_TO_FIELD]), str(entry.get("text") or "")
    return None


class _InjectPlantTransport:
    """The inject door as a :class:`planted_report.PlantTransport`: the plant
    goes to the door's eval-only route, and the reply is the conversation's
    first human turn, carrying the plant's root as its ``replyTo``
    (:attr:`_InjectFollowUp.reply_to`), so the gateway attaches the kept report."""

    name = TRANSPORT_INJECT

    def __init__(
        self,
        harness: KubeAgentsHarness,
        run_id: str,
        case_id: str,
        repetition: str,
        *,
        kubectl: gateway_restart.Kubectl | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._harness = harness
        self._identity = (run_id, case_id, repetition)
        self._kubectl = kubectl or _kubectl_in_namespace
        self._sleep = sleep
        self._clock = clock
        # The conversation's A2A contextId, from the reply's read, for the
        # card cleanup after the run (KubeAgentsHarness._clean_session_cards).
        self.context_id = ""
        # From the opening turn (kept_report): the conversation key as the door
        # answered it (``inject:``-prefixed, the session pods' session-key
        # annotation), and the session pod the door said ran it ("" for none).
        self._door_conversation = ""
        self._opening_pod: str | None = None

    def _follow_up(self, conversation: str, reply_to: str, suffix: str = "") -> _InjectFollowUp:
        run_id, case_id, repetition = self._identity
        return _InjectFollowUp(
            conversation=conversation,
            run_id=run_id,
            case_id=case_id,
            repetition=repetition,
            suffix=suffix,
            reply_to=reply_to,
            opening=True,
        )

    def kept_report(self, conversation: str, opening: str) -> tuple[str, str]:
        """Send ``opening`` as the conversation's first turn, then read the
        conversation until the gateway keeps a relayed report on it (the entry
        the door marks ``kept``) and return its root and text. When the door
        says a session pod ran the opening, the run cannot pass its isolation
        check, so it is :class:`planted_report.PlantUnavailable` at once, not
        after the wait."""
        # Its own message id: the door answers a repeated id from the first
        # submission, so a reply sharing it would be folded as the opening.
        result = self._harness._execute_inject(
            opening, follow_up=self._follow_up(conversation, "", suffix=_OPENING_SUFFIX)
        )
        self.context_id = self.context_id or str(result.metadata.get("context_id") or "")
        if result.metadata.get("infra_failure") is not None:
            raise planted_report.PlantUnavailable(f"the opening failed: {result.metadata['infra_failure']}")
        self._door_conversation = str(result.metadata.get("conversation") or "")
        if "session_pod" in result.metadata:
            self._opening_pod = "" if result.metadata["session_pod"] is None else str(result.metadata["session_pod"])
        if self._opening_pod:
            # The run needs no session pod on the conversation before the reply
            # (planted_report's isolation check, which reads this same pod), so
            # whatever the wait would bring, it ends as infrastructure. End it
            # here instead of after _KEPT_REPORT_WAIT_SECONDS of the lane's
            # budget (#9097).
            raise planted_report.PlantUnavailable(
                f"session pod {self._opening_pod} ran the opening on {conversation}, and a kept-report run "
                "needs the opening off session pods, so it cannot run on this door"
            )
        base_url, token, respawn = _inject_door_access()
        deadline = self._clock() + _KEPT_REPORT_WAIT_SECONDS
        while True:
            try:
                body = _read_conversation(base_url, token, conversation, respawn)
            except inject.InjectUnavailable as exc:
                raise planted_report.PlantUnavailable(f"the conversation could not be read for its kept report: {exc}") from exc
            kept = _last_kept_report(body)
            if kept is not None:
                return kept
            if self._clock() >= deadline:
                raise planted_report.PlantUnavailable(
                    f"no kept report arrived on {conversation} within {_KEPT_REPORT_WAIT_SECONDS}s of the opening"
                )
            self._sleep(_KEPT_REPORT_POLL_SECONDS)

    def restart_gateway(self, conversation: str) -> dict[str, Any]:
        """Roll the gateway (:func:`gateway_restart.restart`), reopen the tunnel
        to the new Lease holder, and read ``conversation`` until the door answers."""
        agent_service = os.environ.get("AGENT_SERVICE_NAME", _DEFAULT_AGENT_SERVICE_NAME)
        deployment = agent_service + _GATEWAY_LEASE_SUFFIX
        lease = os.environ.get("AGENT_GATEWAY_LEASE") or deployment
        try:
            restarted = gateway_restart.restart(self._kubectl, deployment, lease, sleep=self._sleep, clock=self._clock)
        except gateway_restart.RestartFailed as exc:
            raise planted_report.PlantUnavailable(str(exc)) from exc
        base_url, token, respawn = _inject_door_access()
        deadline = self._clock() + _DOOR_BACK_WAIT_SECONDS
        while True:
            try:
                respawn(reset=True)
                _read_conversation(base_url, token, conversation, respawn)
                break
            except _ForeignListener as exc:
                raise planted_report.PlantUnavailable(str(exc)) from exc
            except (RuntimeError, inject.InjectUnavailable) as exc:
                if self._clock() >= deadline:
                    raise planted_report.PlantUnavailable(
                        f"the inject door did not answer within {_DOOR_BACK_WAIT_SECONDS}s of the restart: {exc}"
                    ) from exc
                self._sleep(_KEPT_REPORT_POLL_SECONDS)
        return restarted

    def session_pod(self, conversation: str) -> str:
        """A session pod that ran or runs ``conversation``: the one the door said
        ran the opening (which covers a claimed warm pod, whose claim lives only
        in the gateway's KV), else a live pod annotated with the conversation's
        key as the door spells it (``inject:``-prefixed)."""
        if self._opening_pod:
            return self._opening_pod
        key = self._door_conversation or _INJECT_KEY_PREFIX + conversation
        pod = _session_pod_of(key)
        if pod is None:
            raise planted_report.PlantUnavailable(f"the session pods for {key} could not be read")
        return pod

    def report_attached(self, turn: planted_report.PlantedTurn) -> bool | None:
        pod = _turn_session_pod(turn.result, turn.conversation)
        if not pod:
            return None
        logs = _kubectl_read(
            ["logs", pod, "-c", session_trajectory.WORKER_CONTAINER], f"session pod {pod}'s worker log"
        )
        if logs is None:
            return None
        # The reply's own line: the worker logs the task it framed the report for.
        return any(_REPORT_ATTACHED_LOG in line and turn.task_id in line for line in logs.splitlines())

    def plant_report(
        self, conversation: str, text: str, alert_run: bool = False, durable: bool = False, source: str = ""
    ) -> str:
        base_url, token, respawn = _inject_door_access()
        # The plant is the run's first request to the door, ahead of the
        # reply that would open the tunnel in _execute_inject, so it opens the
        # port-forward itself (a no-op when AGENT_INJECT_URL names one).
        try:
            respawn(reset=False)
        except RuntimeError as exc:
            raise planted_report.PlantUnavailable(f"the inject door's tunnel did not open: {exc}") from exc
        return _plant_on_inject_door(
            base_url, token, conversation, text, respawn, alert_run=alert_run, durable=durable, source=source
        )

    def reply(self, conversation: str, text: str, reply_to: str) -> planted_report.PlantedTurn:
        result = self._harness._execute_inject(text, follow_up=self._follow_up(conversation, reply_to))
        self.context_id = self.context_id or str(result.metadata.get("context_id") or "")
        if result.metadata.get("infra_failure") is not None:
            raise planted_report.PlantUnavailable(str(result.metadata["infra_failure"]))
        if result.metadata.get("outcome") == inject.OUTCOME_NOT_ACCEPTED:
            raise planted_report.PlantUnavailable("; ".join(result.errors) or "the door refused the reply")
        task_id = str(result.metadata.get("task_id") or "")
        if not task_id:
            if result.errors:
                # Refused before anything was sent: the run's own error,
                # graded as it stands.
                return planted_report.PlantedTurn(
                    result=result,
                    conversation=conversation,
                    task_id="",
                    answer="",
                    ended="the reply errored before the door started a task",
                )
            raise planted_report.PlantUnavailable(f"the door started no task for the reply on {conversation}")
        answer = str(result.metadata.get("final_message") or result.output or "")
        return planted_report.PlantedTurn(
            result=result,
            conversation=str(result.metadata.get("conversation") or conversation),
            task_id=task_id,
            answer=answer,
        )


def _unknown_directive(prompt: str) -> str:
    """The first word of ``prompt``'s first line when it is a bench directive
    no reader here knows, or ``""``."""
    first = prompt.strip().partition("\n")[0]
    if not first.startswith(_BENCH_DIRECTIVE_PREFIX) or first.startswith(_KNOWN_DIRECTIVES):
        return ""
    return first.split()[0]


def _infra_failure(detail: str) -> AgentResult:
    """A run where no answer can be graded, recorded as infrastructure.

    Covers runs where transport was exhausted or the opening turn reported an
    infrastructure failure (rate limit or billing). ``output`` is deliberately
    left empty. ``AgentResult.errored`` copies its message into ``output``, which
    the eval harness writes to results.json as the "Actual Output" the LLM judge
    grades -- and on build 2092339233527173120 that is how a proxy's HTTP 502 error
    page came to be graded as the agent's answer to ``gpu-stress-test-diagnosis``
    ("The Actual Output consists entirely of an HTTP 502 Bad Gateway",
    OutcomeValidity 0.0). A transport failure has to set a run class, not an
    output: the marker on ``errors[0]`` is what ``scoring.py`` reads.
    """
    return AgentResult(
        output="",
        trajectory=[],
        errors=[f"{INFRA_FAILURE_MARKER}: {detail}"],
        metadata={"infra_failure": detail},
    )


def _await_gitops_fix_cycle(result: AgentResult, *, since: float | None) -> None:
    """Hold a finished turn open for its GitOps fix cycle (:func:`gitops.await_fix_cycle`).

    GitOps cases (``GITOPS_RUN_BRANCH`` set): the agent's answer is a pull
    request, and the cluster the verifiers grade only changes once that PR
    has merged and Argo has synced it. Hold the run open for that, or for the
    evidence it will not happen; the outcome is recorded in
    ``metadata["gitops"]`` and, in the pilot, not scored. Nothing here reads
    the transport: both the api and the inject paths call it once their turn
    and its delegation wait are done. Never fatal: a poll failure must not
    turn a finished agent run into a crashed one.
    """
    try:
        gitops.await_fix_cycle(result, since=since)
    except Exception as exc:  # noqa: BLE001 - recorded, never raised past here
        _log.error("gitops wait failed: %s", exc)
        result.metadata.setdefault("gitops", {})["error"] = str(exc)


def _agent_transport() -> str:
    """The transport ``AGENT_TRANSPORT`` names, :data:`DEFAULT_TRANSPORT` when it is unset.

    Not validated here: each caller refuses a value outside :data:`_TRANSPORTS`
    in its own words. A set but empty value is such a value, as before, so a
    blanked variable is never read as a choice of door.
    """
    return os.environ.get("AGENT_TRANSPORT", DEFAULT_TRANSPORT)


def _skips_agent_transport(prompt: str) -> bool:
    """Whether :meth:`KubeAgentsHarness._execute` sends ``prompt`` by a fixed
    path whatever ``AGENT_TRANSPORT`` says: a card-wake replay (turns sent
    from inside the agent pod with ``kubectl exec``, no token), a card-wait
    stopped ask or a door ask (the A2A door, ``AGENT_A2A_DOOR_TOKEN``). A seed
    directive is looked through to the ask after it. A prompt whose directive does not parse is not one of these:
    it errors on its own path, and no turn is sent.
    """
    if board_seed.is_seed_ask(prompt):
        try:
            ask = board_seed.parse(prompt)
        except ValueError:
            return False
        if ask is None:
            return False
        prompt = ask.prompt
    try:
        if card_wake.parse(prompt) is not None:
            return True
    except ValueError:
        return False
    return stop_hook.is_card_wait(prompt) or a2a_door.is_door_ask(prompt) or console_directive.is_console_ask(prompt)


def _default_transport_refusal(prompt: str) -> str | None:
    """Why ``prompt`` cannot start on the default transport, or ``None`` when it can.

    Only when ``AGENT_TRANSPORT`` is unset (#10235) and the prompt takes that
    transport: the default is the inject door, whose one setting without a
    default is ``AGENT_INJECT_TOKEN``. A run that named its transport is left
    to that transport's own checks, and a prompt sent by a fixed path
    (:func:`_skips_agent_transport`) to the checks of that path. Without this,
    a run that leaned on the old ``api`` default would contact the install
    (the purge floor, a seeded board, a throwaway profile) before the inject
    path refused it for the token.
    """
    if "AGENT_TRANSPORT" in os.environ or os.environ.get("AGENT_INJECT_TOKEN", "").strip():
        return None
    if _skips_agent_transport(prompt):
        return None
    # The Kubernetes object holding the token: its name only, never a value.
    door_object = os.environ.get("AGENT_SERVICE_NAME", _DEFAULT_AGENT_SERVICE_NAME) + _INJECT_TOKEN_SECRET_SUFFIX
    namespace = os.environ.get("AGENT_NAMESPACE", _DEFAULT_AGENT_NAMESPACE)
    return (
        f"AGENT_TRANSPORT is unset, so the run takes the default transport, {DEFAULT_TRANSPORT!r}, "
        "and AGENT_INJECT_TOKEN is unset: the inject door authenticates every request. Read the token "
        f"from the {door_object} Secret's `{_INJECT_TOKEN_SECRET_KEY}` key in {namespace} (the operator "
        "renders the door only with A2A_INJECT_BACKEND=true in its own environment, as hack/ci-deploy.sh "
        f"sets it), or set AGENT_TRANSPORT={TRANSPORT_API} to use the agent API door with "
        "PLATFORM_AGENT_TOKEN, as before the default changed"
    )


def _with_context(result: AgentResult, context_id: str) -> AgentResult:
    """``result`` with the conversation's session record (``context_id``) in
    its metadata when one is known and it carries none. An infrastructure
    result is built fresh, so without this a caller that cleans up after the
    turn by its session (the planted-report run's card cleanup) would lose a
    session the door had already reported.
    """
    if context_id and not result.metadata.get("context_id"):
        result.metadata["context_id"] = context_id
    return result


def _last_context_id(task: inject.InjectTask) -> str:
    """The contextId the last read ``task``'s door answered reported, or ""."""
    return str(getattr(task, "last_context_id", "") or "")


def _queued_wait(opening: bool, budget: float) -> float:
    """How long a turn the gateway queued at the session cap is followed
    before it is given up on: the line's backstop for the opening turn, whose
    budget starts when its task does; never more than its own budget for a
    status turn, which the delegation wait holds to its turn timeout."""
    if opening:
        return inject.QUEUED_START_WAIT_SECONDS
    return min(inject.QUEUED_START_WAIT_SECONDS, budget)


def _transport_retrying(
    call: Callable[[], Any],
    *,
    what: str,
    respawn: Callable[..., None],
    on_failure: Callable[[inject.InjectUnavailable], None] | None = None,
) -> Any:
    """``call()``, retried through a respawned tunnel on a transport failure.

    The inject transport's one retry loop: up to
    :data:`_MAX_TRANSPORT_FAILURES` attempts in all, a failure the retry set
    does not cover raised at once, a standby's Retry-After waited first, and
    ``respawn(reset=True, after_standby=...)`` before each retry (a respawn
    that fails is counted, not raised: the ceiling ends it; a refused port
    ends it at once). ``on_failure``
    sees each failure before it is counted.
    """
    failures = 0
    while True:
        try:
            return call()
        except inject.InjectUnavailable as exc:
            if on_failure is not None:
                on_failure(exc)
            failures += 1
            _log.warning("inject: %s failed in transport (%d/%d): %s", what, failures, _MAX_TRANSPORT_FAILURES, exc)
            if not exc.retryable or failures >= _MAX_TRANSPORT_FAILURES:
                raise
            _wait_retry_after(exc)
            try:
                respawn(reset=True, after_standby=exc.retry_after is not None)
            except _ForeignListener as pf_exc:
                raise inject.InjectUnavailable(str(pf_exc), retryable=False) from pf_exc
            except RuntimeError as pf_exc:
                _log.warning("inject: port-forward respawn failed before retry: %s", pf_exc)


def _forward_inject_door(
    local_port: int,
    agent_service: str,
    service: str,
    *,
    reset: bool,
    after_standby: bool = False,
    target: list[str] | None = None,
) -> None:
    """Establish or respawn the port-forward to the gateway's inject door.

    ``after_standby``: the failure being retried was a standby's 503 (it
    carried a Retry-After) through the forward this process owns, so that
    forward is not one to keep when the lease can't be read. ``target``, when
    given, has its first item set to where the forward is aimed before it is
    spawned, so a caller's message can name it if the spawn fails.
    """
    # Resolved on every spawn: after a 503 from a standby or a tunnel
    # dropped with its pod, the lease names where the door is now.
    resolved = _gateway_door_target(agent_service, service)
    owned = _owned_forward_target(local_port)
    # A read that failed says nothing about where the door is: keep
    # the forward this process owns, or the Service if it owns none
    # or the owned one just answered as a standby.
    keep = None if after_standby else owned
    aimed = resolved or keep or f"svc/{service}"
    if target is not None:
        target[0] = aimed
    # A tunnel this process already owns on the port (from an earlier
    # exchange) may still go where the lease pointed then; a port that
    # is open says nothing about where, so it is replaced.
    if resolved is not None and owned is not None and owned != resolved:
        reset = True
    forward = _reset_port_forward if reset else _ensure_port_forward
    forward(local_port, service=aimed, remote_port=_INJECT_REMOTE_PORT)


def _bound_stray(task: inject.InjectTask, exchange: inject.Exchange) -> tuple[bool, bool]:
    """Cancel a task an exchange left active, after the read.

    Every exchange -- the opening turn and each status turn -- goes
    through this, because each can end with its task still on the
    bus: an executor has it (working or queued), nobody took it yet
    (the submission waits for a bridge that binds later), or the
    gateway could not say. The cancel comes only now, after the read
    and naming the task the POST answered with, so it reaches the bus
    even where the gateway's own heal has released the record on
    this very turn. It never changes the classification. The settle
    read after it contributes one thing, and only to the graded
    timeout: how the task ended after the cancel -- the terminal,
    whose word it is and its reason -- for the record, never for the
    verdict (the supervisor completing a requester's stop for a
    worker that exited without its own terminal is still the
    timeout), and the front door's usage as the read after that
    terminal found it, which the deadline read could not hold. The
    deliverable stays what the task produced inside its budget --
    the cancel acknowledgement the gateway posts after it is not the
    agent's answer -- and anything else the settle says (a transient
    at that one read, a task that has not confirmed) must not relabel
    what the first, authoritative read classified.

    Returns ``(timed_out, stop_pending)``: whether the exchange ended
    at its budget, and whether a stop was already pending on the
    record so none was sent.
    """
    timed_out = exchange.outcome in (
        inject.OUTCOME_DEADLINE,
        inject.OUTCOME_QUEUED,
        inject.OUTCOME_PARKED,
    )
    leaves_active = timed_out or exchange.outcome in (
        inject.OUTCOME_NEVER_STARTED,
        inject.OUTCOME_UNCLASSIFIED,
    )
    stop_pending = leaves_active and exchange.probe is not None and exchange.probe.detached
    if leaves_active and not stop_pending:
        settled = task.cancel(exchange.task_id, settle=None if timed_out else 0)
        if timed_out and settled is not None and settled.outcome == inject.OUTCOME_TERMINAL:
            exchange.fold.mark_terminal(
                settled.fold.terminal,
                settled.fold.terminal_source,
                settled.fold.terminal_reason,
            )
        # The settle's usage read follows the terminal, so it holds
        # every turn the chain ran, one that finished between the
        # deadline and the cancel included -- whether the relay
        # posted that terminal inside the settle or the settle
        # adopted it off the stream.
        if timed_out and settled is not None and (
            settled.fold.usage is not None
            or settled.fold.child_usage is not None
            or settled.fold.usage_partial
        ):
            exchange.fold.usage = settled.fold.usage
            exchange.fold.child_usage = settled.fold.child_usage
            exchange.fold.usage_partial = settled.fold.usage_partial
        if timed_out:
            # Why the buckets are null, when they are: the settle's read if
            # it made one, and otherwise the cancel no terminal confirmed.
            exchange.fold.usage_read = (
                settled.fold.usage_read
                if settled is not None and settled.fold.usage_read != inject.USAGE_READ_NOT_MADE
                else inject.USAGE_READ_CANCEL_UNCONFIRMED
            )
        if timed_out and settled is not None and settled.fold.child_addressees is not None:
            exchange.fold.child_addressees = settled.fold.child_addressees
        if timed_out and settled is not None and settled.fold.child_count is not None:
            exchange.fold.child_count = settled.fold.child_count
    return timed_out, stop_pending


def _stop_word(task: inject.InjectTask, stop_pending: bool) -> str:
    """How the stray was bounded, for the record.

    Read from what the door said, never assumed from the cancel having
    been sent: a cancel the gateway refused or could not publish
    leaves the task holding its bridge slot, and a record that said
    "cancelled" would tell a reader the stray was bounded when it was
    not. The never-started branch phrases the same three cases in its
    own words.
    """
    if stop_pending:
        return "a stop was already pending"
    if task.cancel_sent:
        return "cancelled"
    return "no cancel was published (see the log), so it may still be running"


def _inject_infrastructure(
    task: inject.InjectTask,
    exchange: inject.Exchange,
    timeout: float,
    timed_out: bool,
    stop_pending: bool,
    stopped_in_chain: bool = False,
) -> AgentResult | None:
    """The infrastructure result for an exchange nothing graded can come
    from, or ``None`` for one whose answer is graded. Run after
    :func:`_bound_stray`, whose ``(timed_out, stop_pending)`` it takes: a
    task the deadline read could not classify, one no executor took, one
    queued or parked for the whole budget, a terminal the gateway or the
    supervisor declared, or an executor's own failure around the task.
    ``stopped_in_chain`` says the door took this harness's stop while the
    session's chain ran; a task the bridge then dropped from its queue is
    the stop's result, not infrastructure.
    """
    if exchange.outcome == inject.OUTCOME_UNCLASSIFIED:
        # The read at the deadline could not say -- the gateway could not
        # look at the stream, or the record no longer held the task and
        # no terminal was ever seen. Nothing says whether an executor saw
        # the prompt, so nothing is graded.
        said = exchange.probe.describe() if exchange.probe else "no answer"
        return _infra_failure(
            f"task {exchange.task_id} on {exchange.conversation} could not be classified at "
            f"the deadline: the gateway's read route said {said}"
        )

    if exchange.outcome == inject.OUTCOME_NEVER_STARTED or exchange.fold.never_started:
        # No executor ever touched the task: the read showed it active
        # with nothing on its stream past the gateway's first-event
        # grace. An install with no executor on the addressee -- a
        # `next` install whose bridge sidecar is not declared -- not an
        # agent that answered badly. The cancel above is on the bus for
        # whichever bridge binds next.
        if task.cancel_sent:
            bounded = (
                "; a cancel naming the task was published so a bridge that binds later "
                "refuses the stale prompt before spawning it (canceled-before-start)"
            )
        elif stop_pending:
            bounded = "; a stop was already pending on the record"
        else:
            bounded = "; the cancel naming the task could not be sent (see the log)"
        return _infra_failure(
            f"no executor took task {exchange.task_id} on {exchange.conversation}: nothing "
            f"reached its event stream inside the gateway's {task.first_event_grace:.0f}s "
            f"first-event grace, so nothing is running on the addressee{bounded}"
        )

    if exchange.outcome == inject.OUTCOME_QUEUED:
        # The bridge queued the task (submitted) behind its concurrency
        # cap and never spawned it inside the budget. Nothing ran, so
        # there is nothing to grade; the cancel above asked the bridge
        # to drop it from the queue (it answers canceled-before-start).
        ended = exchange.fold.terminal or "no terminal inside the settle"
        bounded = _stop_word(task, stop_pending)
        return _infra_failure(
            f"task {exchange.task_id} on {exchange.conversation} sat queued (submitted, "
            f"never working) for the whole {timeout:.0f}s budget; {bounded}, {ended}. The "
            "bridge's BRIDGE_CONCURRENCY is below the run's parallelism, or its slots are "
            "held by earlier tasks"
        )

    if exchange.outcome == inject.OUTCOME_PARKED:
        # An executor took the task past submitted and never brought it
        # to working: parked at input-required or auth-required for the
        # rest of the budget. No model ran, so there is nothing to grade,
        # and a record with no working or final entry is one rung 3 would
        # refuse as not a run (Fold.started is that rule). The cancel
        # above bounds it.
        parked_at = ", ".join(exchange.fold.executor_states) or "no state"
        ended = exchange.fold.terminal or "no terminal inside the settle"
        bounded = _stop_word(task, stop_pending)
        return _infra_failure(
            f"task {exchange.task_id} on {exchange.conversation} was parked ({parked_at}, "
            f"never working) for the whole {timeout:.0f}s budget; {bounded}, {ended}. An "
            "executor took the task and did not run it"
        )

    if exchange.fold.gateway_declared and not timed_out:
        # The gateway declared this terminal rather than an executor:
        # about a task it could not put on the bus, or -- on the read's
        # fold -- the supervisor's word about an executor that died or
        # never ran. Same state on the wire as an executor's failure and
        # the opposite meaning: grading it would score an outage as the
        # agent answering badly. Which of the two it was is worth saying,
        # because they name different broken things. Not on the graded
        # timeout: there the terminal came from the settle after this
        # harness's own cancel, and a supervisor's `canceled` completing
        # that stop (the worker exited without its own terminal) is how
        # the task ended, not a relabelling of what the deadline read
        # classified -- the same exclusion the reason-based check below
        # makes.
        reason = exchange.fold.terminal_reason or "no reason given"
        if exchange.fold.terminal_source == inject.TERMINAL_SOURCE_SUPERVISOR:
            whose = "the supervisor ended it, so its executor died or never ran"
        else:
            whose = "the gateway failed to publish the submission, so it never reached the bus"
        return _infra_failure(
            f"task {exchange.task_id} was ended by the gateway rather than by an executor "
            f"(state {exchange.fold.terminal}, source {exchange.fold.terminal_source}, "
            f"reason: {reason}): {whose}, so nothing the agent said is on the record"
        )

    infrastructure = exchange.fold.infrastructure_terminal
    stopped_in_queue = stopped_in_chain and exchange.fold.reason_token == inject.REASON_CANCELED_BEFORE_START
    if infrastructure and not timed_out and not stopped_in_queue:
        # The executor's own failure around the task, not the persona's:
        # the terminal's reason names the bridge or the worker adapter
        # breaking, or the executor refusing the submission. A canceled
        # terminal after this harness's own cancel is excluded -- that is
        # the graded timeout, whatever the bridge's reason says. So is a
        # task the bridge dropped from its queue after the door took this
        # harness's stop for the chain: the stop ended it, and the stop
        # hook grades what the stop left.
        return _infra_failure(
            f"task {exchange.task_id} ended {exchange.fold.terminal}: {infrastructure} "
            f"(reason: {exchange.fold.terminal_reason or 'none given'})"
        )
    return None


def _graded_inject_result(
    task: inject.InjectTask,
    exchange: inject.Exchange,
    identity: dict[str, Any],
    timeout: float,
    timed_out: bool,
    stop_pending: bool,
) -> AgentResult:
    """The graded result of an exchange :func:`_inject_infrastructure` let
    through: :func:`_inject_result`, with the graded timeout and a terminal
    other than completed on ``errors``."""
    result = _inject_result(exchange, identity)
    if timed_out:
        # On the record whether or not the cancel was confirmed: a
        # terminal of `canceled` below says how it ended, this says why --
        # and whether the stop went, read from the door.
        how = _stop_word(task, stop_pending)
        result.errors.append(
            f"task {exchange.task_id} did not reach a terminal state within "
            f"{timeout:.0f}s; {how}"
        )
    if exchange.fold.terminal and exchange.fold.terminal != inject.STATE_COMPLETED:
        reason = exchange.fold.reason_token or "no reason given"
        result.errors.append(
            f"task {exchange.task_id} ended {exchange.fold.terminal} (reason: {reason})"
        )
    return result


def _mint_run_id() -> str:
    """A fresh per-invocation run id."""
    return _RUN_ID_PREFIX + uuid.uuid4().hex[:_RUN_ID_HEX_WIDTH]


def _run_id() -> str:
    """The api path's run id: pinned by ``AGENT_CONVERSATION_ID`` or minted.

    It is the stateful ``conversation`` field, fresh per invocation so no task
    inherits the previous task's trajectory. A card-wake replay tags its
    turns with it. The inject path does not use it: see :func:`_inject_identity`.
    """
    return os.environ.get("AGENT_CONVERSATION_ID") or _mint_run_id()


def _inject_identity() -> tuple[str, str, str]:
    """The run id, case id and repetition the inject path keys everything on.

    The run id is always minted fresh, never read from ``AGENT_CONVERSATION_ID``:
    it is the first segment of the backend message id, which the door dedupes
    on, and a pinned id would make the dedupe answer this invocation's POST
    with a previous invocation's task and replay its terminal as this run's.
    The presubmit exports the case and repetition; on a developer's machine
    neither is set and the fallbacks keep the triple well-formed. The gateway's
    ingress log joins the backend message id to the correlationId, so the
    triple there reaches the eval record with nothing else added (the A2A
    owner's ask on the design doc).
    """
    case = os.environ.get(_EVAL_CASE_ID_ENV, "").strip() or _EVAL_CASE_FALLBACK
    repetition = os.environ.get(_EVAL_REPETITION_ENV, "").strip() or _EVAL_REPETITION_FALLBACK
    return _mint_run_id(), case, repetition


def _usage_buckets(usage: dict[str, int | None] | None) -> dict[str, int | None] | None:
    """``input``, ``output`` and their ``total`` from one tier's usage, or
    ``None`` when it carried neither count."""
    if usage is None:
        return None
    counts = [usage.get(bucket) for bucket in ("input", "output")]
    if all(count is None for count in counts):
        return None
    return {
        "input": counts[0],
        "output": counts[1],
        "total": sum(count for count in counts if count is not None),
    }


def _inject_tokens(
    usage: dict[str, int | None] | None,
    children: dict[str, int | None] | None = None,
    partial: bool = False,
) -> dict[str, Any]:
    """The record's buckets from the chain's usage (``Fold.usage``,
    ``Fold.child_usage``, ``Fold.usage_partial``).

    ``input`` and ``output`` are the front door's own; ``children`` the
    chain's child tasks' ``input``, ``output`` and ``total``, present when
    they reported any; ``total`` the two tiers' totals summed, null when
    neither reported a count. ``usage_partial`` is present, and true, when
    the gateway could not read a link of the chain.
    """
    tokens: dict[str, Any] = empty_tokens()
    front = _usage_buckets(usage)
    child = _usage_buckets(children)
    if front is not None:
        tokens["input"], tokens["output"] = front["input"], front["output"]
    if child is not None:
        tokens["children"] = child
    totals = [tier["total"] for tier in (front, child) if tier is not None]
    if totals:
        tokens["total"] = sum(totals)
    if partial:
        tokens["usage_partial"] = True
    return tokens


def _fill_session_args(
    exchange: inject.Exchange, session_capture: Callable[[], session_trajectory.SessionCapture | None]
) -> None:
    """Fill the turn's inputless activity parts from its session pod's capture.

    Only when a call part arrived without ``input`` (a gateway that strips
    them), and only for a turn that delegated nothing (the probe's
    ``childCount`` is ``0``). After a delegation the door reads the trace of
    the chain's last task, the wake, while it reports the root task's id, and
    the capture is kept by the id of the turn that ran: the capture this
    could ask for belongs to another turn, so the parts keep their empty args
    rather than another turn's. A door that can't say (``None``) is not read
    either.

    The pod is the one whose session-key annotation is the conversation; when
    none carries it (a pod claimed from the warm pool), the live pods with no
    such annotation are tried, and the capture taken from the one that holds
    the task (:func:`session_trajectory.unbound_pods`). The platform route has
    no session pod and reads nothing. A pod whose adapter has no capture, or a
    capture that disagrees with the parts, fills nothing
    (:mod:`session_trajectory`). ``session_capture`` reads it, once per turn
    (:func:`_session_capture`).
    """
    fold = exchange.fold
    parts = fold.call_parts()
    if not exchange.task_id or not any(part.get(inject.ACTIVITY_INPUT_KEY) is None for _, part in parts):
        return
    if fold.child_count != 0:
        _log.info(
            "session trajectory for %s not read: the turn delegated (childCount %s), so its trace is another turn's",
            exchange.task_id,
            fold.child_count,
        )
        return
    captured = session_capture()
    if captured is not None and captured.known:
        fold.fill_inputs(session_trajectory.merge(parts, captured))


def _session_capture(exchange: inject.Exchange) -> session_trajectory.SessionCapture | None:
    """The turn's capture from the first session pod that holds it whole.

    The pod the door named is asked first, then :func:`_capture_pods`'s. When
    none holds the task whole, the last capture read that does not (so its
    reason reaches the opening entry), or None when nothing was read.
    """
    fold = exchange.fold

    def pods() -> Iterator[str]:
        if fold.session_pod:
            yield fold.session_pod
        yield from (pod for pod in _capture_pods(exchange.conversation) if pod != fold.session_pod)

    unknown: session_trajectory.SessionCapture | None = None
    for pod in pods():
        captured = session_trajectory.capture(_kubectl_target(f"pod/{pod}"), exchange.task_id, _EXEC_TIMEOUT)
        if captured is not None and captured.known:
            return captured
        unknown = captured or unknown
    return unknown


def _session_opening_entry(
    exchange: inject.Exchange, session_capture: Callable[[], session_trajectory.SessionCapture | None]
) -> dict[str, Any] | None:
    """The opening turn's calls on a session turn, as one harness entry.

    After a delegation the record's trace is the wake's, so what the session
    ran before it handed the ask over is in no record. The session pod's
    capture keeps it under the root task's id (:func:`_fill_session_args`
    says why the parts can't be filled from it), and
    :func:`session_trajectory.opening_entry` counts it: the calls before the
    first ``delegate``, or every call of a turn that did not delegate, which
    the capture itself tells apart, so the door's ``childCount`` is not
    needed. Written for every turn that ran on a session pod (the door named
    one, or reported the session route), from ``session_capture``
    (:func:`_session_capture`). None for a turn the door said the
    platform agent ran with no session pod. A door that reported neither
    the route nor a pod, or no pod that holds the task, still gets the
    entry, as ``error``, so a case grading it errors rather than fails;
    except a turn with no call at all, which no pod holds: when the door
    named the pod, minted no child and showed a whole, empty trace, the
    entry counts zero calls.
    """
    fold = exchange.fold
    if not exchange.task_id:
        return None
    if not fold.route and not fold.session_pod_reported:
        return session_trajectory.opening_entry(exchange.task_id, None, session_trajectory.OPENING_NO_ROUTE)
    if not fold.session_pod and fold.route != inject.ROUTE_SESSION:
        return None
    captured = session_capture()
    # The adapter registers a task on its first call (TrajectoryStore.Record),
    # so the pod that ran a turn with no call knows nothing of it. On a turn
    # that minted no child the door's trace is that turn's own, and a whole,
    # current, empty one says it made none: count it as an empty capture.
    door_saw_no_call = fold.child_count == 0 and fold.activity == [] and not (
        fold.activity_stale or fold.activity_dropped or fold.activity_malformed
    )
    if captured is not None and not captured.known and fold.session_pod and door_saw_no_call:
        captured = session_trajectory.SessionCapture(task=exchange.task_id, known=True)
    return session_trajectory.opening_entry(exchange.task_id, captured)


def _capture_pods(conversation: str) -> list[str]:
    """The session pods to look for a turn's capture on, in order: the one
    annotated with ``conversation``, or else the live pods with no
    conversation's annotation (:func:`_fill_session_args`)."""
    pods = _kubectl_read(
        ["get", "pods", "-l", idle_reply.SESSION_POD_SELECTOR, "-o", "json"], f"the session pods for {conversation}"
    )
    bound = idle_reply.session_pod(pods, conversation)
    if bound:
        return [bound]
    return session_trajectory.unbound_pods(pods, idle_reply.SESSION_KEY_ANNOTATION)


def _inject_result(exchange: inject.Exchange, identity: dict[str, Any]) -> AgentResult:
    """Map a folded conversation onto the canonical result.

    ``output`` and ``final_message`` are the deliverable -- the posts the
    conversation received for this task that the relay never rewrote, which is
    what a customer would read as the answer. The trajectory is the
    conversation itself, the task's lifecycle -- every executor state the
    read route showed and the terminal, as ``a2a.status-update`` entries --
    and the task's tool calls when the door showed them: the relay does not
    post ``activity`` artifacts to a conversation, so they come from the
    read route's probe instead, one entry per call in the api transport's
    shape behind an ``a2a.activity`` marker that says the door carried the
    trace at all (``inject_transport.EVENT_ENTRY_ACTIVITY``; a door that
    cannot show it writes neither, and the scorer sets router-scope
    ``tool_called`` checks with no ``result`` pattern aside then, or when
    the marker reports a loss). On the session route a call part that
    arrived without its input takes it from the session pod's own capture
    (:func:`_fill_session_args`), and a session turn gets one more entry,
    its opening calls from the same capture (:func:`_session_opening_entry`).
    Tokens are the front door's usage as the probe reported it, null when
    the harness holds none (:func:`_inject_tokens`), and ``metadata`` says which
    buckets mean what and why they are null (:func:`_inject_tokens_note`).
    ``identity`` is the run, case
    and repetition the key and message id were built from,
    stored beside the task id so the record joins to the gateway's ingress
    log.
    """
    # Both read the same capture, so it is fetched at most once: with no pod
    # holding it, each fetch execs into every session pod.
    session_capture = functools.cache(lambda: _session_capture(exchange))
    _fill_session_args(exchange, session_capture)
    opening = _session_opening_entry(exchange, session_capture)
    fold = exchange.fold
    return AgentResult(
        output=fold.deliverable,
        # The door's front door, when it reported one, as an entry the
        # scorer reads (inject.ROUTE_ENTRY): the record keeps no metadata.
        trajectory=list(fold.trajectory)
        + ([{"name": inject.ROUTE_ENTRY, "args": {"route": fold.route}, "status": "completed"}] if fold.route else [])
        + ([opening] if opening else []),
        tokens=_inject_tokens(fold.usage, fold.child_usage, fold.usage_partial),
        errors=[],
        metadata={
            "transport": TRANSPORT_INJECT,
            "child_addressees": None if fold.child_addressees is None else list(fold.child_addressees),
            "child_count": fold.child_count,
            # The chat message the answer was laid out with, {} for none
            # (inject_transport.Fold.answer_chat), for reply_chat.
            "answer_chat": fold.answer_chat,
            # The door's front door and the session pod that ran this task
            # (inject_transport.PROBE_SESSION_POD_KEY, #7653): "session_pod"
            # is present only when the door reported it, its value the pod's
            # name, "" for none, or None when the door had no task to name.
            "route": fold.route or None,
            **({"session_pod": fold.session_pod} if fold.session_pod_reported else {}),
            "final_message": fold.deliverable,
            "task_id": exchange.task_id,
            "conversation": exchange.conversation,
            # The conversation's session record as the door's last read
            # reported it (its contextId), or None.
            "context_id": (exchange.probe.context_id if exchange.probe else "") or None,
            "outcome": exchange.outcome,
            **identity,
            "terminal_state": fold.terminal or None,
            "terminal_source": fold.terminal_source or None,
            "terminal_reason": fold.terminal_reason or None,
            "reason_token": fold.reason_token or None,
            "executor_states": list(fold.executor_states),
            "posts": len(fold.posts),
            # The messages this task posted (its window), which the reply
            # shape counts.
            "window_posts": len(fold.window_posts),
            "entries": len(fold.entries),
            "malformed_entries": fold.malformed,
            # The marker's arguments (calls written, calls dropped), or None
            # on a door that carried no trace; the progress artifact's last
            # line, or None when none was carried. Like the rest of this
            # block they reach the harness log and not the record --
            # devops-bench drops ``metadata`` -- so the record's evidence is
            # the ``a2a.activity`` entry in the trajectory.
            "activity": fold.activity_summary,
            "progress": fold.progress or None,
            "tokens_note": _inject_tokens_note(fold),
        },
    )


def _inject_tokens_note(fold: inject.Fold) -> str:
    """What the record's buckets mean, and why the front door's are null when they are."""
    note = _INJECT_TOKENS_NOTE
    if _usage_buckets(fold.usage) is None:
        note += _INJECT_TOKENS_CAUSE_PREFIX + _INJECT_TOKENS_CAUSE_NOTES[fold.usage_read]
    if fold.usage_partial:
        note += _INJECT_TOKENS_PARTIAL_NOTE
    return note


def _console_transcript_fields(metadata: dict[str, Any]) -> dict[str, Any]:
    """The turn's own reply for the transcript, from the console transport's
    metadata only (#10581): any other transport can't say, so it stays
    ``None`` there, whatever its metadata carries."""
    if metadata.get("transport") != TRANSPORT_CONSOLE:
        return {"turn_reply": None}
    return {"turn_reply": str(metadata.get("turn_reply") or "")}


def _execute_console(prompt: str) -> AgentResult:
    """The console transport: one turn on the web console's HTTP door, graded on what the session delivered.

    The report is the turn's own reply, the answer a console user reads once
    the hermes-bridge's console-origin card wait and synthesis turn are done,
    then each later assistant message on the session (a card that outlived the
    turn's wait reports that way) as a "Result of delegated task console-<id>"
    section (:func:`_fold_sections`), as the Slack transport names its later
    posts. The turn's own reply is also kept alone as ``turn_reply``. No
    trajectory is recorded: the console's transcript carries only a tool's name
    and an argument preview, kept in the metadata, so a case that checks a
    worker's tool calls cannot pass here.

    Only a ``turn_refused`` ends a graded run without a reply. A console that
    isn't sending turns to the gateway, every other console, bus, Hermes or
    request error, a turn past ``AGENT_CONSOLE_TIMEOUT`` and a missing
    port-forward are infrastructure, never graded. ``AGENT_CONSOLE_URL``
    (``http://localhost:<port>``) names a console already reachable;
    otherwise ``AGENT_CONSOLE_SERVICE`` is port-forwarded to
    ``AGENT_CONSOLE_PORT``, refused if a listener this run didn't spawn holds
    the port, and forwarded afresh once if the first read fails.
    """
    try:
        timeout = _numeric_env("AGENT_CONSOLE_TIMEOUT", _CONSOLE_DEFAULT_TIMEOUT, float)
        report_wait = _numeric_env("AGENT_CONSOLE_REPORT_WAIT", _CONSOLE_DEFAULT_REPORT_WAIT, float)
        for name, value in (("AGENT_CONSOLE_TIMEOUT", timeout), ("AGENT_CONSOLE_REPORT_WAIT", report_wait)):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite number of seconds, at least 0")
        console.check_text(prompt)
    except ValueError as exc:
        return AgentResult.errored(str(exc))
    url = os.environ.get("AGENT_CONSOLE_URL", "").strip()
    service = os.environ.get("AGENT_CONSOLE_SERVICE", "").strip() or _CONSOLE_DEFAULT_SERVICE
    forwarded = not url
    if url:
        # A bad value is the lane's configuration, not the agent's failure.
        try:
            parsed = urllib.parse.urlsplit(url)
            host, port = parsed.hostname, parsed.port
            if port == 0:
                raise ValueError("port 0 names no listener")
            if port is None:
                port = 80
        except ValueError as exc:
            return _infra_failure(f"console: AGENT_CONSOLE_URL {url!r}: {exc}")
        if parsed.scheme != "http" or host not in ("localhost", "127.0.0.1", "::1"):
            return _infra_failure("console: AGENT_CONSOLE_URL must be http://localhost:<port>; the console answers only on loopback")
    else:
        try:
            port = _numeric_env("AGENT_CONSOLE_PORT", _CONSOLE_DEFAULT_PORT, int)
        except ValueError as exc:
            return _infra_failure(f"console: {exc}")
        host = "127.0.0.1"
        try:
            _ensure_port_forward(port, service=service, remote_port=console.SERVICE_PORT)
        except (RuntimeError, _ForeignListener) as exc:
            return _infra_failure(f"console: port-forward to {service}: {exc}")
    run_id, case_id, repetition = _inject_identity()
    session = console.session_id(run_id, case_id, repetition)
    client = console.ConsoleClient(host, port)
    door: str | None = None
    if forwarded:
        # A forward whose pod went away still listens locally: the door read is
        # the first call, so a refused or dropped connection there gets one
        # fresh forward before the run is called infrastructure. Nothing has
        # been sent yet, so the retry can't double a turn. A healthy read is
        # handed to the run, so it isn't made twice.
        try:
            door = client.door()
        except console.ConsoleUnavailable:
            try:
                _reset_port_forward(port, service=service, remote_port=console.SERVICE_PORT)
            except (RuntimeError, _ForeignListener) as exc:
                return _infra_failure(f"console: port-forward to {service}: {exc}")
    try:
        exchange = console.run(client, session, prompt, timeout=timeout, report_wait=report_wait, door=door)
    except console.ConsoleUnavailable as exc:
        return _infra_failure(f"console: {exc}")
    turn = exchange.turn
    if turn.outcome == console.OUTCOME_NO_REPLY:
        return _infra_failure(f"console: no reply or refusal within {timeout:g}s")
    sections = [
        _RESULT_SECTION.format(tid=console.report_id(m), text=str(m.get("content", "")).strip())
        for m in exchange.reports
    ]
    report = _fold_sections(turn.reply, sections)
    errors: list[str] = []
    return AgentResult(
        output=report,
        trajectory=[],
        tokens={},
        errors=errors,
        metadata={
            "transport": TRANSPORT_CONSOLE,
            "final_message": report,
            "turn_reply": turn.reply,
            "outcome": turn.outcome,
            "console_session": session,
            "console_error": turn.error or None,
            "console_reply_id": turn.reply_id or None,
            "console_progress_lines": len(turn.status_lines),
            "console_later_messages": len(exchange.reports),
            # "" when the session's history was read; otherwise why not
            # (a gateway-door console lists it only to a logged-in reader, or
            # one older than its own history reads can't find it), and the
            # later reports and steps are unknown rather than absent.
            "console_history_unavailable": exchange.history_unavailable,
            "console_steps": exchange.steps,
        },
    )


def _execute_slack(prompt: str) -> AgentResult:
    """The Slack transport: one ask as the test user, graded on the report the thread delivered.

    The report is built the way the other transports build theirs
    (:func:`_append_delivered`): the router's first content post, then each
    later card post as a "Result of delegated task" section, or a "Question
    from delegated task" section when it carries buttons, folded with
    :func:`_fold_sections`. Slack shows no task id, so a section names its post
    by timestamp (``slack-<ts>``). No trajectory is recorded, so a case that
    checks a worker's tool calls cannot pass here.

    Missing configuration is infrastructure, never graded, so the lane script's
    skip and a half-configured run cannot read as the agent's failure. The
    opening turn's seconds are post to answer, as Slack's timestamps show them.
    """
    missing = [name for name in slack.REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        return _infra_failure(f"slack transport not configured: {', '.join(missing)} unset")
    token = os.environ[slack.USER_TOKEN_ENV]
    if not token.startswith(slack.USER_TOKEN_PREFIXES):
        return _infra_failure(f"{slack.USER_TOKEN_ENV} is not a user token")
    try:
        timeout = _numeric_env("AGENT_SLACK_TIMEOUT", _SLACK_DEFAULT_TIMEOUT, float)
    except ValueError as exc:
        return AgentResult.errored(str(exc))
    try:
        home_post = slack.parse_home_post(prompt)
        lookback = _numeric_env(slack.HOME_POST_LOOKBACK_ENV, str(slack.HOME_POST_LOOKBACK_SECONDS), float)
        wait = _numeric_env(slack.HOME_POST_WAIT_ENV, str(slack.HOME_POST_WAIT_SECONDS), float)
        case_start = _numeric_env(slack.CASE_START_ENV, "0", float)
        for name, value in ((slack.HOME_POST_LOOKBACK_ENV, lookback), (slack.HOME_POST_WAIT_ENV, wait),
                            (slack.CASE_START_ENV, case_start)):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite number of seconds, at least 0")
    except ValueError as exc:
        return AgentResult.errored(str(exc))
    turn = slack.SlackTurn(slack.SlackClient(token), os.environ[slack.CHANNEL_ENV], os.environ[slack.BOT_USER_ENV])
    home_ts = ""
    search_errors: list[str] = []
    try:
        if home_post is None:
            exchange = turn.run(prompt, timeout)
        else:
            marker, reply = home_post
            since = case_start - slack.CASE_START_MARGIN_SECONDS if case_start else turn.wall() - lookback
            post = turn.find_home_post(marker, since, wait, search_errors)
            if post is None:
                # The agent never posted what the case set it up to post: the
                # case's failure to grade, not infrastructure.
                return AgentResult(
                    output="", trajectory=[], tokens={},
                    errors=[f"slack: no top-level post of the bot's holding {marker!r} in the channel within {wait:g}s"],
                    metadata={"transport": TRANSPORT_SLACK, "outcome": "no_home_post", "slack_home_post_marker": marker,
                              "slack_transient_errors": len(search_errors)},
                )
            home_ts = str(post["ts"])
            exchange = turn.reply_under(home_ts, reply, timeout)
    except (slack.SlackAPIError, OSError) as exc:
        return _infra_failure(f"slack: {exc}")
    timing = exchange.timing()
    then_text = os.environ.get(slack.THEN_ENV, "").strip()
    if then_text and home_ts:
        # A reply under the agent's post is the case's one turn; a second
        # one would need the post's thread, not the reply's.
        timing["slack_then_outcome"] = "skipped: a reply under a home post takes no second turn"
    elif then_text and exchange.outcome == "settled":
        timing.update(_slack_then(turn, exchange, then_text, timeout))
    elif then_text:
        timing["slack_then_outcome"] = f"skipped: the first turn's outcome was {exchange.outcome}"
    slack.write_timing(timing)
    if timing["slack_post_to_answer_s"] is not None:
        _write_turn_timing(timing["slack_post_to_answer_s"])
    if exchange.outcome == "no_reply":
        return _infra_failure(f"slack: no bot reply in the thread within {timeout:g}s")
    errors = [] if exchange.outcome == "settled" else [f"slack: the turn had not settled by {timeout:g}s"]
    report = _slack_report(exchange.posts)
    return AgentResult(
        output=report,
        trajectory=[],
        tokens={},
        errors=errors,
        metadata={
            "transport": TRANSPORT_SLACK,
            "final_message": report,
            "outcome": exchange.outcome,
            "window_posts": len(exchange.posts),
            "slack_ask_ts": exchange.ask_ts,
            "slack_home_post_ts": home_ts or None,
            "slack_reaction": exchange.reaction or None,
            "slack_buttons": exchange.buttons,
            "slack_transient_errors": len(exchange.errors) + len(search_errors),
            **timing,
        },
    )


def _slack_then(turn: Any, first: Any, text: str, timeout: float) -> dict[str, Any]:
    """The lane's second turn (BENCH_SLACK_THEN) in the first ask's thread, as slack_then_* timing.

    Not graded: the case grades the first turn. What it records is whether the
    thread took the reply (a follow-up answered, a typed choice continued the
    work), how fast, and the reply's own reaction.
    """
    try:
        then = turn.follow_up(first, text, timeout)
    except (slack.SlackAPIError, OSError) as exc:
        return {"slack_then_outcome": f"error: {exc}"}
    out: dict[str, Any] = {"slack_then_" + k.removeprefix("slack_"): v for k, v in then.timing().items()}
    out["slack_then_outcome"] = then.outcome
    out["slack_then_posts"] = len(then.posts)
    out["slack_then_reaction"] = then.reaction or None
    return out


def _slack_report(posts: list[dict[str, Any]]) -> str:
    """The thread's delivered report: the ack, then a section per card post."""
    ack, cards = slack.split_thread(posts)
    sections = [
        (_QUESTION_SECTION if slack.has_buttons(p) else _RESULT_SECTION).format(
            tid=slack.post_id(p), text=slack.card_post_text(p)
        )
        for p in cards
    ]
    return _fold_sections(str((ack or {}).get("text", "")), sections)


class _DelegationTransportExhausted(Exception):
    """The delegation wait lost its transport on every status-turn retry.

    Raised out of ``_await_delegated_work`` instead of appending to
    ``result.errors``: an appended error still reaches the judge with the
    delegation receipt graded as the answer (build 2093030474753511424:
    ``rca-remediation-pr`` scored 0.0 for a pod restart while its worker filed
    the real remediation PR). ``_execute`` catches this and replaces the graded
    result wholesale with :func:`_infra_failure`, the same run class the
    opening turn returns on exhaustion. Carries the marker detail as ``str``.
    """


def _never_applies(self: object, ctx: object) -> bool:
    return False


def _skip_report_only_judges() -> None:
    """Turn off devops-bench's ToolInvocation and Checklist evaluators in this process.

    devops-bench scores a run in the process that built its harness, after the
    run, from every evaluator in its metrics registry whose ``applies`` is true.
    It has no switch for leaving one out, so the two classes' ``applies`` is
    replaced: they stay registered and are skipped on every record, as a
    checklist with no bullets already is. Importing the classes here does not
    register them twice; the scoring pass imports the same modules.
    """
    from devops_bench.metrics.checklist import ChecklistMetric
    from devops_bench.metrics.tool_invocation import ToolInvocationMetric

    for evaluator in (ToolInvocationMetric, ChecklistMetric):
        evaluator.applies = _never_applies  # type: ignore[method-assign]
    # stderr, not ``_log``: nothing configures a handler that shows INFO here
    # (devops-bench attaches only a NullHandler), and the unit log the
    # presubmit keeps (eval_<case>_rep<n>.log) captures stderr.
    print(
        f"{SKIP_REPORT_ONLY_JUDGES_ENV}=1: ToolInvocation and Checklist judge scores are off for this run",
        file=sys.stderr,
    )


def _cancel_report_entry(task: dict[str, Any], statuses: dict[str, str]) -> dict[str, Any]:
    """:data:`stop_hook.CANCEL_REPORTED_ENTRY` for a canceled A2A door task
    (#5528): ``completed`` when the task carries a card-stop result whose
    stopped cards are exactly the cards the board showed archived after the
    stop (``statuses``, as :meth:`KubeAgentsHarness._stop_after_first_card`
    read them, before the harness archived any leftover), less any the
    result calls already settled, and whose text opens
    :data:`stop_hook.CANCEL_REPORT_PREFIX`. ``error`` with the reason
    otherwise; a canceled task with no card-stop result at all is the first.

    Strict on purpose: a card the stop reported still pending whose archive
    lands inside the window fails it, since the caller was told the card may
    run on. A card the result calls failed and that never archived is
    ``harness_cards_stopped``'s miss as well."""
    archived = {t for t, s in statuses.items() if s == stop_hook.STOPPED_STATUS}
    found = a2a_door.card_stop_result(task)
    if found is None:
        why = "the canceled task carries no card-stop result"
        return {"name": stop_hook.CANCEL_REPORTED_ENTRY, "args": {"archived": sorted(archived)}, "status": "error", "result": why}
    text, card_stop = found
    problems = []
    listed = card_stop.get("stopped") or []
    if not all(isinstance(c, dict) and isinstance(c.get("id"), str) for c in listed):
        problems.append("its stopped list holds an entry that is not a card with a string id")
    stopped = sorted(c["id"] for c in listed if isinstance(c, dict) and isinstance(c.get("id"), str))
    settled = {c["id"] for c in card_stop.get("settled") or [] if isinstance(c, dict) and isinstance(c.get("id"), str)}
    archived = sorted(archived - settled)
    if not text.startswith(stop_hook.CANCEL_REPORT_PREFIX):
        problems.append(f"its text does not open {stop_hook.CANCEL_REPORT_PREFIX.strip()!r}")
    if stopped != archived:
        problems.append(f"it names stopped card(s) {stopped}, the board shows archived {archived}")
    return {
        "name": stop_hook.CANCEL_REPORTED_ENTRY,
        "args": {"archived": archived, "stopped": stopped},
        "status": "error" if problems else "completed",
        "result": "; ".join(problems) if problems else text,
    }


def _a2a_door_client(
    local_port: int, poll_interval: float
) -> tuple[a2a_door.Door, Callable[[Callable[[], dict[str, Any]], str], dict[str, Any]]] | AgentResult:
    """The A2A door client a run drives the door with, and the wrapper every
    call goes through: it brings up (and on a retry respawns) the tunnel to
    the door's Service unless ``AGENT_A2A_DOOR_URL`` names the door, and
    retries a transport fault up to :data:`_MAX_TRANSPORT_FAILURES` times,
    raising :class:`_TransportError` past that. A JSON-RPC refusal the door
    answered (:class:`a2a_door.DoorError`) is raised at once, not retried.
    Shared by every path that drives the door (card-wait stops, door asks),
    so they reach it the same way. An infrastructure result when there is no
    token: the door authenticates every request."""
    agent_service = os.environ.get("AGENT_SERVICE_NAME", _DEFAULT_AGENT_SERVICE_NAME)
    service = agent_service + a2a_door.SERVICE_SUFFIX
    token = os.environ.get("AGENT_A2A_DOOR_TOKEN", "").strip()
    if not token:
        return _infra_failure(
            "AGENT_A2A_DOOR_TOKEN is unset and the A2A door authenticates every request. Read it "
            f"from the {agent_service}{a2a_door.TOKEN_SECRET_SUFFIX} Secret's "
            f"`{a2a_door.TOKEN_SECRET_KEY}` key in {os.environ.get('AGENT_NAMESPACE', _DEFAULT_AGENT_NAMESPACE)}"
        )
    base_url = os.environ.get("AGENT_A2A_DOOR_URL")
    own_tunnel = not base_url
    target = [f"svc/{service}"]

    def _tunnel(reset: bool) -> None:
        if not own_tunnel:
            return
        if reset or target[0] == f"svc/{service}":
            # Resolved on the first spawn and on a respawn only, not on
            # every call: three kubectl reads per poll is waste.
            target[0] = _gateway_door_target(agent_service, service) or f"svc/{service}"
        forward = _reset_port_forward if reset else _ensure_port_forward
        forward(local_port, service=target[0], remote_port=a2a_door.REMOTE_PORT)

    door = a2a_door.Door(base_url or f"http://127.0.0.1:{local_port}", token)

    def _with_retries(call: Callable[[], dict[str, Any]], what: str) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(1, _MAX_TRANSPORT_FAILURES + 1):
            try:
                _tunnel(reset=attempt > 1)
                return call()
            except a2a_door.DoorError:
                # The door answered: a refusal, not a transport fault.
                raise
            except a2a_door.DoorUnavailable as exc:
                if not exc.retryable:
                    raise _TransportError(f"A2A door {what}: {exc}") from None
                last = exc
            except _ForeignListener as exc:
                raise _TransportError(f"A2A door {what}: {exc}") from exc
            except RuntimeError as exc:  # a tunnel that won't come up
                last = exc
            _log.warning("A2A door %s failed (%d/%d): %s", what, attempt, _MAX_TRANSPORT_FAILURES, last)
            time.sleep(max(0.0, poll_interval))
        raise _TransportError(f"A2A door {what}: {last}")

    return door, _with_retries


class KubeAgentsHarness(AgentHarness):
    """Drives the in-cluster platform agent over its HTTP endpoint.

    Known failure modes (HTTP errors, unreachable endpoint, malformed JSON)
    return an ``AgentResult`` with ``errors`` populated; the base class's safety
    net covers anything unexpected.
    """

    def __init__(self, config: AgentConfig | None = None) -> None:
        super().__init__(config)
        if os.environ.get(SKIP_REPORT_ONLY_JUDGES_ENV) == "1":
            _skip_report_only_judges()
        from kube_agents_bench.cancel import install_cancel_scoring_guard

        install_cancel_scoring_guard()
        inject.PORT_GUARD = _token_port_refusal

    # The purge's floor (:func:`_pod_start`), set by :meth:`run`; ``None`` for
    # a run that could not read it, or an ``_execute`` called without ``run``.
    _pod_floor: int | None = None
    # This process's monotonic clock just before the pod was asked for that
    # floor; ``None`` for an ``_execute`` called without ``run``.
    _pod_floor_asked: float | None = None

    def _note_opening_return(self, result: AgentResult, returned: float) -> None:
        """Leave on ``result`` how long after the floor was asked for the opening turn returned.

        ``returned`` is this process's monotonic clock when the turn's
        answer was in hand. :func:`_opening_ceiling` turns the stretch
        into a pod-clock second for the model-time read.
        """
        if self._pod_floor_asked is not None:
            result.metadata[_META_OPENING_AFTER_FLOOR] = returned - self._pod_floor_asked

    def run(self, prompt: str, workspace_path: Path | None = None) -> AgentResult:
        """Run the agent, then stash the transcript for the text/trace verifiers.

        Wraps :meth:`AgentHarness.run` rather than ``_execute``: ``_execute``
        has five early error-returns and the base's safety net converts
        unexpected exceptions to ``AgentResult.errored(...)``, and every one of
        those paths must still reach the stash — an errored run's (possibly
        empty) transcript is the truthful input for the verifiers, not the
        previous task's. The clear() up front is the other half of that: see
        the staleness caveat in :mod:`kube_agents_bench.transcript`.

        ``started_at`` is wall clock, taken before the agent is invoked and
        carried through to the stash: ``ledger_issue_contains`` compares it to
        the timestamp the audit script rendered into the GitHub ledger issue,
        which is the only way to tell the artifact THIS run published from the
        one the previous run left at the same issue number. It must be read
        here and not at stash time, when the run is already over.

        A prompt opening with ``[bench:seed-done-cards count=<n>]`` seeds the
        board first (:meth:`_run_with_seeded_board`). Before anything else,
        every run tears down the cards an earlier run in this process seeded,
        which that run left on the board for its own grading. Then a prompt
        that would take the default transport without the inject door's token
        is refused as infrastructure (:func:`_default_transport_refusal`),
        before anything reaches the install; a card-wake replay, a card-wait
        ask and a door ask go by their own paths and are not refused.
        """
        board_seed.teardown_pending(_log.warning)
        refusal = _default_transport_refusal(prompt)
        if refusal is not None:
            # Before anything reaches the install: no seeded board, profile or
            # purge floor for a run that cannot send its prompt.
            # The refusal names where the inject token lives; it goes in the
            # run's result, and the log says only that the run was refused.
            _log.error("the run was refused before it started: the default (inject) transport has no AGENT_INJECT_TOKEN; the run's result says where to read it")
            transcript.clear()
            transcript.set("", [], prompt=prompt, started_at=time.time())
            return _infra_failure(refusal)
        if board_seed.is_seed_ask(prompt):
            return self._run_with_seeded_board(prompt, workspace_path)
        return self._run_prompt(prompt, workspace_path)

    def _run_with_seeded_board(self, prompt: str, workspace_path: Path | None) -> AgentResult:
        """:meth:`run` for a prompt asking for seeded done cards (:mod:`board_seed`, #9417).

        Registers the run's cards for teardown, seeds them, then runs the ask
        after the directive. The teardown is not in a ``finally`` here: a
        check may count the board at grading time, which comes after this
        returns, so the cards stay until the next run in this process, its
        exit, or a SIGTERM (:func:`board_seed.teardown_pending`). A seed that
        fails is infrastructure: what it filed is torn down at once, and
        nothing is sent.
        """
        started_at = time.time()
        try:
            ask = board_seed.parse(prompt)
        except ValueError as exc:
            transcript.clear()
            transcript.set("", [], prompt=prompt, started_at=started_at)
            return AgentResult.errored(str(exc))
        assert ask is not None
        fixture = board_seed.Fixture(tag=board_seed.new_tag(), count=ask.count)
        board_seed.register(fixture, _agent_shell)
        try:
            board_seed.setup(_agent_shell, fixture, log=_log.info)
        except board_seed.SeedError as exc:
            board_seed.teardown_pending(_log.error)
            transcript.clear()
            transcript.set("", [], prompt=prompt, started_at=started_at)
            return _infra_failure(f"the board could not be seeded with {ask.count} done cards: {exc}")
        return self._run_prompt(ask.prompt, workspace_path)

    def _run_prompt(self, prompt: str, workspace_path: Path | None) -> AgentResult:
        """The rest of :meth:`run`, on a prompt with no seed directive."""
        transcript.clear()
        started_at = time.time()
        prompt, setup_problem = expand_agent_cluster_placeholders(prompt, os.environ.get("AGENT_CLUSTER_CONTEXT"))
        if setup_problem is None:
            prompt, setup_problem = expand_fleet_cluster_placeholders(prompt)
        if setup_problem is None:
            prompt, setup_problem = expand_gitops_repo_placeholder(prompt)
        if setup_problem is not None:
            transcript.set("", [], prompt=prompt, started_at=started_at)
            return _infra_failure(setup_problem)
        if delegating_profile.PLACEHOLDER in prompt:
            return self._run_with_delegating_profile(prompt, workspace_path, started_at)
        return self._run_expanded(prompt, workspace_path, started_at)

    def _run_with_delegating_profile(self, prompt: str, workspace_path: Path | None, started_at: float) -> AgentResult:
        """:meth:`run` for a prompt naming the throwaway delegating profile
        (:mod:`delegating_profile`, #6789): make the profile, run the ask
        against it, and tear it down whatever the run did.

        A setup that fails is infrastructure and sends nothing. The teardown
        is in a ``finally`` (SIGTERM raises for its duration, so a stopped
        run reaches it too); one it cannot confirm turns the run into an
        infrastructure failure, whatever the agent answered.
        """
        transport = _agent_transport()
        if transport != TRANSPORT_INJECT:
            # Only the inject door addresses a profile ([bench:profile ...]).
            transcript.set("", [], prompt=prompt, started_at=started_at)
            return AgentResult.errored(
                f"{delegating_profile.PLACEHOLDER} needs AGENT_TRANSPORT={TRANSPORT_INJECT}, got {transport!r}"
            )
        kubectl, namespace = delegating_profile.from_env()
        with delegating_profile.signals_raise():
            try:
                profile = delegating_profile.setup(kubectl, namespace, log=_log.info)
            except delegating_profile.DelegatingProfileError as exc:
                transcript.set("", [], prompt=prompt, started_at=started_at)
                return _infra_failure(f"the throwaway delegating profile could not be set up: {exc}")
            result: AgentResult | None = None
            try:
                result = self._run_expanded(
                    prompt.replace(delegating_profile.PLACEHOLDER, profile.name), workspace_path, started_at
                )
            finally:
                try:
                    delegating_profile.teardown(kubectl, profile, log=_log.info)
                except delegating_profile.DelegatingProfileError as exc:
                    _log.error("the throwaway delegating profile was not torn down: %s", exc)
                    if result is not None:
                        result = _infra_failure(f"the throwaway delegating profile was not torn down: {exc}")
        assert result is not None
        return result

    def _run_expanded(self, prompt: str, workspace_path: Path | None, started_at: float) -> AgentResult:
        """The rest of :meth:`run`, on a prompt with every placeholder written in."""
        # The GitOps wait uses it as a lower bound on PR creation time: a rerun
        # that reuses a cluster name reuses the run branch, and the previous
        # run's merged PR is still listed against it.
        self._run_started_at = started_at
        # Before the agent is invoked, so every card this run files is stamped
        # at or after it, and so an earlier run's leftovers are off the board
        # before this run's first card view digests them.
        self._pod_floor_asked = time.monotonic()
        self._pod_floor, pending = _pod_start()
        owed = _retry_pending_purges(_EXEC_TIMEOUT) if pending else None
        # Before the prompt goes out: the broker's version-control counts and
        # its task confinement verdict counts, which the `broker_vcs_request`
        # and `broker_confinement` checks compare with their own readings. Only
        # a profile ask pays for the reads. A read that fails is kept as a
        # reading with a gap and fails nothing here.
        broker_vcs_first = None
        broker_confinement_first = None
        if profile_hook.is_profile_ask(prompt):
            # lazy: they import verifiers, which is heavy
            from kube_agents_bench import broker_confinement, broker_vcs_request

            broker_vcs_first = broker_vcs_request.first_reading(prompt)
            broker_confinement_first = broker_confinement.first_reading(prompt)
        result = super().run(prompt, workspace_path)
        if owed:
            _mark_not_independent(result, owed, earlier=True)
        transcript.set(
            result.output,
            result.trajectory,
            prompt=prompt,
            final_message=str(result.metadata.get("final_message") or ""),
            started_at=started_at,
            worker_commands=result.metadata.get("worker_commands"),
            worker_capture_gaps=worker_trajectory.gaps(result.metadata.get("worker_trajectory")),
            worker_card_parents=worker_trajectory.parents(result.metadata.get("worker_trajectory")),
            worker_runs=worker_trajectory.runs(result.metadata.get("worker_trajectory")),
            child_addressees=result.metadata.get("child_addressees"),
            child_count=result.metadata.get("child_count"),
            answer_chat=result.metadata.get("answer_chat"),
            broker_vcs_first=broker_vcs_first,
            broker_confinement_first=broker_confinement_first,
            **_console_transcript_fields(result.metadata),
        )
        # After the stash, and guarded: the model time is reported, never
        # graded, and this read runs outside the base class's safety net. One
        # that raises costs the run its model time and nothing else.
        try:
            _write_model_time(result, prompt, self._pod_floor)
        except Exception as exc:  # noqa: BLE001 - logged, never raised past here
            _log.warning("the run's model time was not written: %r", exc)
            _put_model_time({})
        _write_chat_shape(result)
        # Guarded like the model time: the record is never graded, and one
        # that raises costs the run its record and nothing else.
        try:
            _write_worker_memory(result)
        except Exception as exc:  # noqa: BLE001 - logged, never raised past here
            _log.warning("the run's worker memory calls were not written: %r", exc)
        try:
            _write_prior_prs(result)
        except Exception as exc:  # noqa: BLE001 - logged, never raised past here
            _log.warning("the run's pull request lookups were not written: %r", exc)
        try:
            _write_scratch_reads(result)
        except Exception as exc:  # noqa: BLE001 - logged, never raised past here
            _log.warning("the run's scratch reads were not written: %r", exc)
        return result

    def _execute(
        self,
        prompt: str,
        workspace_path: Path | None = None,
        *,
        opening_turn: bool = True,
    ) -> AgentResult:
        try:
            replay = card_wake.parse(prompt)
        except ValueError as exc:
            return AgentResult.errored(str(exc))
        if replay is not None:
            return self._execute_card_wake(replay, workspace_path)
        unknown = _unknown_directive(prompt)
        retired = next((d for d in _RETIRED_DIRECTIVES if unknown.startswith(d)), "") if unknown else ""
        if retired:
            # Infrastructure, never sent to the agent, as any unknown directive. Matched
            # as a prefix, so fields glued onto the directive's line still name it.
            return _infra_failure(
                f"the prompt opens with {retired!r}, a bench directive {_RETIRED_DIRECTIVES[retired]}"
            )
        if unknown:
            # Sent on, the directive would reach the agent as part of an
            # ordinary ask and the case would be graded on a run that never
            # did what it describes.
            return _infra_failure(
                f"the prompt opens with {unknown!r}, a bench directive this harness does not know: "
                "the case is newer than the grader running it (a pull request is graded with its base "
                "commit's bench/, hack/ci-eval-pr.sh pin_grader), so the harness change has to land "
                "on main before the case can be graded"
            )
        if planted_report.is_reply_under_planted_report(prompt):
            return self._execute_planted_report(prompt)
        if option_click.is_option_click(prompt):
            result = self._execute_option_click(prompt)
            _fold_worker_total(result.tokens)
            return result
        if stop_hook.is_card_wait(prompt):
            # Through the A2A door whatever the lane's transport: the door's
            # turns hold for their cards, which is what the case stops.
            return self._execute_card_wait(prompt)
        if a2a_door.is_door_ask(prompt):
            # Through the A2A door whatever the lane's transport: the case
            # is about what a door caller's turn may do.
            return self._execute_door_ask(prompt)
        if console_directive.is_console_ask(prompt):
            # Through the web console's gateway door whatever the lane's
            # transport: the case is about the console's own turn (the
            # in-turn card wait and synthesis). Only the ask after the
            # directive is sent: the directive is the harness's alone.
            try:
                ask = console_directive.parse(prompt)
            except ValueError as exc:
                return AgentResult.errored(str(exc))
            return _execute_console(ask)
        transport = _agent_transport()
        if transport not in _TRANSPORTS:
            return AgentResult.errored(
                f"AGENT_TRANSPORT must be one of {sorted(_TRANSPORTS)}, got {transport!r}"
            )
        if transport != TRANSPORT_SLACK and prompt.lstrip().startswith(slack.HOME_POST_DIRECTIVE):
            # Only Slack shows a post the agent made on its own to reply under.
            return AgentResult.errored(
                f"{slack.HOME_POST_DIRECTIVE} <marker>] needs AGENT_TRANSPORT={TRANSPORT_SLACK}, got {transport!r}"
            )
        if session_cap.is_session_cap_ask(prompt):
            if transport != TRANSPORT_INJECT:
                return AgentResult.errored(
                    f"{session_cap.DIRECTIVE} needs AGENT_TRANSPORT={TRANSPORT_INJECT}, got {transport!r}"
                )
            result = self._execute_session_cap(prompt)
            _fold_worker_total(result.tokens)
            return result
        if burst_reads.is_burst_reads_ask(prompt):
            if transport != TRANSPORT_INJECT:
                return AgentResult.errored(
                    f"{burst_reads.DIRECTIVE} needs AGENT_TRANSPORT={TRANSPORT_INJECT}, got {transport!r}"
                )
            return self._execute_burst_reads(prompt)
        if transport == TRANSPORT_INJECT:
            result = self._execute_inject(prompt)
            # After the turn and its delegation wait, as on the api path. A
            # run classed as infrastructure never reached the agent, or lost
            # it, so there is no pull request of its to wait for.
            if not (result.errors and str(result.errors[0]).startswith(INFRA_FAILURE_MARKER)):
                _await_gitops_fix_cycle(result, since=getattr(self, "_run_started_at", None))
            _fold_worker_total(result.tokens)
            return result
        if stop_hook.is_stopped_ask(prompt):
            return AgentResult.errored(
                f"a stopped ask ({stop_hook.STOP_DIRECTIVE} or {stop_hook.MID_TURN_DIRECTIVE}) "
                f"needs AGENT_TRANSPORT={TRANSPORT_INJECT}, got {transport!r}"
            )
        if pushed_report.is_reply_under_pushed_report(prompt):
            return AgentResult.errored(
                f"{pushed_report.DIRECTIVE} needs AGENT_TRANSPORT={TRANSPORT_INJECT}, got {transport!r}"
            )
        if idle_reply.is_reply_after_idle(prompt):
            return AgentResult.errored(
                f"{idle_reply.DIRECTIVE} needs AGENT_TRANSPORT={TRANSPORT_INJECT}, got {transport!r}"
            )
        if templated_reply.is_templated_reply(prompt):
            return AgentResult.errored(
                f"{templated_reply.DIRECTIVE} needs AGENT_TRANSPORT={TRANSPORT_INJECT}, got {transport!r}"
            )
        if multi_conversation.is_multi_conversation(prompt):
            return AgentResult.errored(
                f"{multi_conversation.DIRECTIVE} needs AGENT_TRANSPORT={TRANSPORT_INJECT}, got {transport!r}"
            )
        if profile_hook.is_profile_ask(prompt):
            return AgentResult.errored(
                f"{profile_hook.PROFILE_DIRECTIVE} ...] needs AGENT_TRANSPORT={TRANSPORT_INJECT}, got {transport!r}"
            )
        if transport == TRANSPORT_SLACK:
            return _execute_slack(prompt)
        if transport == TRANSPORT_CONSOLE:
            return _execute_console(prompt)
        return self._execute_api(prompt, workspace_path, opening_turn=opening_turn)

    def _execute_planted_report(self, prompt: str) -> AgentResult:
        """A planted-report case (:mod:`planted_report`, #6870): plant a report
        into a fresh conversation through the inject door's eval-only route,
        then reply under it. It runs on the inject transport only; anywhere
        else, and on a door that refuses the plant, the run is infrastructure."""
        try:
            planted = planted_report.parse(prompt)
        except ValueError as exc:
            return AgentResult.errored(str(exc))
        assert planted is not None
        if _agent_transport() != TRANSPORT_INJECT:
            return _infra_failure(
                f"{planted_report.DIRECTIVE}: it runs on {TRANSPORT_INJECT!r}, not "
                f"AGENT_TRANSPORT={_agent_transport()!r}"
            )
        run_id, case_id, repetition = _inject_identity()
        _write_eval_run(_eval_run_record(run_id, case_id, repetition))
        transport = _InjectPlantTransport(self, run_id, case_id, repetition)
        try:
            return planted_report.run(transport, planted, inject.conversation_key(run_id, case_id, repetition))
        except planted_report.PlantInfrastructure as exc:
            return _infra_failure(str(exc))
        finally:
            # The reply skips the delegation wait that cleans up after a card,
            # so, whatever the outcome, archive the cards this conversation's
            # session filed. Only this conversation's session: the case can run
            # in the eval's parallel first phase, where a sibling unit's session
            # is filing cards on the same board.
            self._clean_session_cards(str(getattr(transport, "context_id", "") or ""))

    def _execute_option_click(self, prompt: str) -> AgentResult:
        """An option click (:mod:`option_click`): plant a triage report on a
        new conversation through the plant route of the inject door, read the
        ``messageId`` of the planted entry from the transcript, and send the
        fixed option reply with that id as ``clicked``.

        Without ``running:`` the click is the turn that the case grades. The
        harness follows it as an opening turn. Then it waits for the cards of
        the session, as for a reply under a pushed report. With ``confirm:``
        it sends that message after the click turn (:meth:`_send_confirm_turn`),
        waits for the cards after it, and the case grades that last turn.

        With ``opening:`` the harness sends that text as the first turn and
        stores the report as the row of the conversation
        (:meth:`_open_for_stored_row`), before the plant. After the plant it
        plants :data:`option_click.FILLER_PLANTS` more reports, so the gateway
        keeps no copy of the first one and the click turn carries no report.
        The click is then a later message on the conversation
        (:meth:`_send_follow_up_turn`): a click that the gateway refuses with
        its notice of a running task is sent again under a new message id,
        and after :data:`_PUSHED_REPLY_ATTEMPTS` such answers the run is
        infrastructure. A click that it refuses with another answer is the
        run's own error. The harness waits for the cards of the session after
        the click turn, and the case grades that turn. The trajectory is the
        opening turn's, ``pushed_report.PLANT_ENTRY``, the entry of the
        plant, then the click turn's. An opening turn for which the door
        reported the ``session`` route ends the run: it is that turn alone,
        with no row, no plant and no click.

        With ``running:`` the harness sends that ask first and reads the door
        until its task is at work. Then it sends the click, follows the first
        task to its end, and reads the transcript. It records
        :data:`option_click.REFUSED_ENTRY` and :data:`option_click.NO_TASK_ENTRY`
        ahead of the first task's record. The one limit of each wait is the
        budget of the first task (``AGENT_INJECT_TIMEOUT``). The preflight,
        the running ask, the wait for its work, the wait for its end and each
        read of the conversation are retried through a respawned tunnel
        (:func:`_transport_retrying`). The click is retried only after the
        answer of a standby, as the plant is. A cancel, and the read that
        finds a task to stop, have one try.

        Infrastructure: another transport; a plant that failed; a transcript
        with no entry of the plant; a ``running:`` task that ended, or was not
        at work, before the click was sent; a click with no reply
        (:data:`_CLICK_REPLY_LOST`); a click that the door could not
        hand to the gateway (``publish-failed``, ``unverified-author``); and a
        first task that ended before the click arrived
        (:func:`option_click.ended_before_click`). In that order the click
        opens a task. The harness stops each task that a click of this use
        opens.

        Graded: each other answer to the click. Only ``no-task`` with the
        refusal notice is ``completed``. An answer of ``no-answer`` or
        ``queued`` while the first task has not ended is ``error``, and a
        queued click is taken out of the line.
        """
        try:
            click = option_click.parse(prompt)
            timeout = _numeric_env("AGENT_INJECT_TIMEOUT", _INJECT_DEFAULT_TIMEOUT, float)
            delegation_timeout = _numeric_env("AGENT_DELEGATION_TIMEOUT", _DEFAULT_DELEGATION_TIMEOUT, float)
            poll_interval = _numeric_env("AGENT_DELEGATION_POLL_INTERVAL", _DEFAULT_DELEGATION_POLL_INTERVAL, float)
        except ValueError as exc:
            return AgentResult.errored(str(exc))
        assert click is not None
        directive = option_click.DIRECTIVE
        if _agent_transport() != TRANSPORT_INJECT:
            return _infra_failure(
                f"{directive}: it runs on {TRANSPORT_INJECT!r}, not "
                f"AGENT_TRANSPORT={_agent_transport()!r}"
            )
        run_id, case_id, repetition = _inject_identity()
        _write_eval_run(_eval_run_record(run_id, case_id, repetition))
        conversation = inject.conversation_key(run_id, case_id, repetition)
        opening: AgentResult | None = None
        if click.opening:
            opening, session_id, stored, ended = self._open_for_stored_row(
                click, conversation, run_id, case_id, repetition
            )
            if ended is not None:
                return ended
        try:
            plants = _InjectPlantTransport(self, run_id, case_id, repetition)
            root = plants.plant_report(conversation, click.report, alert_run=click.alert_run)
            base_url, token, respawn = _inject_door_access()
            clicked = option_click.planted_message_id(
                _read_conversation(base_url, token, conversation, respawn).get("entries"), root
            )
            if opening is not None:
                # The door's record keeps the first plant for the click. The
                # gateway's kept copy of it goes with these plants.
                for filler in option_click.filler_reports():
                    plants.plant_report(conversation, filler)
        except (planted_report.PlantUnavailable, inject.InjectUnavailable) as exc:
            return _infra_failure(f"{directive}: the plant, or the read of its entry, failed: {exc}")
        if not clicked:
            return _infra_failure(
                f"{directive}: the transcript of {conversation} has no entry of the report planted under {root}"
            )
        planted = option_click.planted_entry(TRANSPORT_INJECT, conversation, root, clicked, click.incident_source)

        if opening is not None:
            turn, failure = self._send_follow_up_turn(
                opening, conversation, click.click, directive, _OPTION_CLICK_SUFFIX, _PUSHED_REPLY_RETRY_SECONDS,
                what=_MESSAGE_CLICK, clicked=clicked,
            )
            if failure is not None:
                return failure
            covered_session = False
            if delegation_timeout > _NO_DELEGATION_WAIT:
                try:
                    covered_session = self._await_delegated_cards(
                        turn, session_id, delegation_timeout=delegation_timeout, poll_interval=poll_interval
                    )
                except _DelegationTransportExhausted as exc:
                    return _infra_failure(str(exc))
            return pushed_report.fold_turns(
                opening, turn, [stored, planted], last_wait_covered_session=covered_session
            )

        if not click.running:
            result = self._execute_inject(
                click.click,
                follow_up=_InjectFollowUp(
                    conversation=conversation,
                    run_id=run_id,
                    case_id=case_id,
                    repetition=repetition,
                    suffix=_OPTION_CLICK_SUFFIX,
                    opening=True,
                    clicked=clicked,
                ),
            )
            if not result.metadata.get("task_id"):
                # No task started: infrastructure, or the run's own error.
                return result
            context_id = str(result.metadata.get("context_id") or "")
            confirm: AgentResult | None = None
            confirm_step: dict | None = None
            if click.confirm:
                confirm, failure, confirm_step = self._send_confirm_turn(
                    result, result, conversation, context_id, click.confirm, directive,
                    _TURN_CLICK, _PUSHED_REPLY_RETRY_SECONDS,
                )
                if failure is not None:
                    return failure
            last = result if confirm is None else confirm
            session_id = board.api_session_id(context_id) if context_id else ""
            covered_session = False
            if session_id and delegation_timeout > _NO_DELEGATION_WAIT:
                try:
                    covered_session = self._await_delegated_cards(
                        last, session_id, delegation_timeout=delegation_timeout, poll_interval=poll_interval
                    )
                except _DelegationTransportExhausted as exc:
                    return _infra_failure(str(exc))
            if confirm is not None:
                return option_click.merge(
                    result, confirm, planted, confirm_step, confirm_wait_covered_session=covered_session
                )
            result.trajectory.insert(0, planted)
            if confirm_step is not None:
                # No confirm went: the entry says so in ``error``, behind the click turn's entries.
                result.trajectory.append(confirm_step)
                result.errors.append(confirm_step["result"])
            return result

        author = os.environ.get("AGENT_INJECT_AUTHOR", inject.DEFAULT_AUTHOR)
        message_id = inject.message_id(run_id, case_id, repetition)
        identity: dict[str, Any] = {"run_id": run_id, "case_id": case_id, "repetition": repetition, "message_id": message_id}
        first = inject.InjectTask(
            base_url=base_url, conversation=conversation, prompt=click.running, token=token,
            author=author, message_id=message_id,
        )
        try:
            # Refused before anything is started, as the inject transport
            # refuses it.
            _transport_retrying(first.preflight, what=f"preflight on {conversation}", respawn=respawn)
            inject.check_budget(timeout, first.first_event_grace)
        except inject.BudgetBelowFloor as exc:
            return AgentResult.errored(f"AGENT_INJECT_TIMEOUT: {exc}")
        except inject.InjectUnavailable as exc:
            return _infra_failure(f"{directive}: the inject door could not be reached: {exc}")

        def _only_a_standby_is_retried(exc: inject.InjectUnavailable) -> None:
            # The rule of the plant, for the click: a standby takes no click.
            # After each other failure the door can have the click, and the
            # click is not sent again.
            if not exc.answered or exc.retry_after is None:
                raise exc

        # The tries of the running ask that got no reply. The door can have
        # started the task of such a try, whatever a later try gets.
        ask_tries_with_no_reply: list[bool] = []

        def _note_a_try_with_no_reply(exc: inject.InjectUnavailable) -> None:
            if not exc.answered:
                ask_tries_with_no_reply.append(True)

        exchange: inject.Exchange | None = None
        try:
            # A repeat of this POST gets the task that the first one started
            # (the door dedupes on the message id), so a lost reply is retried.
            first_id = _transport_retrying(
                first.submit,
                what=f"submit on {first.conversation}",
                respawn=respawn,
                on_failure=_note_a_try_with_no_reply,
            )
            if not first_id:
                if first.refusal == inject.REFUSAL_QUEUED:
                    first.leave_line()
                return _infra_failure(f"{directive}: the running ask started no task ({first.refusal_text}): {first.note}")
            # The budget of the first task is the one limit of this wait and
            # of the wait for its end. The reads decide, not a time.
            deadline = time.monotonic() + timeout
            fold = _transport_retrying(
                lambda: first.await_working(first_id, deadline),
                what=f"wait for work on {first.conversation}",
                respawn=respawn,
            )
            if fold.final or not fold.started:
                how = f"ended {fold.terminal}" if fold.final else f"was not at work within {timeout:.0f}s"
                return _infra_failure(f"{directive}: task {first_id} of the running ask {how}, so the click was not sent")
            clicker = inject.InjectTask(
                base_url=base_url, conversation=first.conversation, prompt=click.click, token=token,
                author=author, message_id=f"{message_id}{_OPTION_CLICK_SUFFIX}", clicked=clicked,
            )
            try:
                click_task = _transport_retrying(
                    clicker.submit,
                    what=f"click on {first.conversation}",
                    respawn=respawn,
                    on_failure=_only_a_standby_is_retried,
                )
            except inject.InjectUnavailable as exc:
                if clicker.unanswered_post:
                    # The click can have opened a task, if the first task
                    # ended before it arrived. One read gives the task that
                    # the conversation runs, and that task is stopped.
                    stray = clicker.recover_task_id()
                    if stray and stray != first_id:
                        clicker.cancel(stray, settle=0)
                    return _infra_failure(f"{directive}: {_CLICK_REPLY_LOST}: {exc}")
                raise
            if not click_task and clicker.refusal in (inject.REFUSAL_PUBLISH_FAILED, inject.REFUSAL_UNVERIFIED_AUTHOR):
                # The door did not hand the click to the gateway.
                return _infra_failure(f"{directive}: the click started no task ({clicker.refusal_text}): {clicker.note}")
            if not click_task and clicker.deduplicated:
                # The door answered a repeat of the click's message id from
                # its first submission, so its entries are the whole
                # transcript and what the click got is unknown. A repeat
                # would be answered the same way, so it is not sent again,
                # and nothing here is graded.
                return _infra_failure(f"{directive}: {_CLICK_ANSWER_DEDUPLICATED}: {clicker.note}")
            did = ""
            if click_task:
                # The case requests no work from a task that the click opened.
                clicker.cancel(click_task, settle=0)
                did = f"the click opened task {click_task}; {_stop_word(clicker, False)}"
            elif clicker.refusal != inject.REFUSAL_NO_TASK:
                if clicker.refusal == inject.REFUSAL_QUEUED:
                    clicker.leave_line()
                did = f"the door answered the click with the code {clicker.refusal or 'none'!r}"
            if did:
                # Each such answer is graded, but not in the other order.
                entries = _read_conversation(base_url, token, conversation, respawn).get("entries")
                if option_click.ended_before_click(entries, first_id, click_task):
                    return _infra_failure(
                        f"{directive}: task {first_id} of the running ask ended before the click arrived, so {did}"
                    )
            refused = option_click.refused_entry(clicker.answer_entries, clicker.refusal, click_task)
            exchange = _transport_retrying(
                lambda: first.await_terminal(first_id, deadline=deadline),
                what=f"exchange on {first.conversation}",
                respawn=respawn,
            )
            identity["inject_only"] = first.inject_only
            identity["backend"] = first.backend
            timed_out, stop_pending = _bound_stray(first, exchange)
            # After the end of the first task: a task that started for the click in its run is in this read.
            entries = _read_conversation(base_url, token, conversation, respawn).get("entries")
        except inject.InjectUnavailable as exc:
            return _infra_failure(f"{directive}: the inject door could not be reached: {exc}")
        finally:
            # A first task that this run follows no more is stopped. After a
            # try of the running ask with no reply, one read gives the task
            # that it started (a read that fails gives none, and nothing is
            # stopped). The transport keeps that mark for its last POST only,
            # and an answer to a later try clears it, so it is set again here.
            if exchange is None:
                if ask_tries_with_no_reply:
                    first.unanswered_post = True
                stray = first.recover_task_id()
                if stray:
                    first.cancel(stray, settle=0)
        assert exchange is not None
        infrastructure = _inject_infrastructure(first, exchange, timeout, timed_out, stop_pending)
        if infrastructure is not None:
            return infrastructure
        result = _graded_inject_result(first, exchange, identity, timeout, timed_out, stop_pending)
        result.trajectory[:0] = [planted, refused, option_click.no_task_entry(entries, first_id)]
        return result

    def _open_for_stored_row(
        self, click: option_click.Click, conversation: str, run_id: str, case_id: str, repetition: str
    ) -> tuple[AgentResult | None, str, dict[str, Any] | None, AgentResult | None]:
        """The first two steps of a click that the stored row answers
        (:mod:`option_click`, ``opening:``): send ``click.opening`` as the
        first turn of ``conversation``, then store ``click.report`` as the row
        of the conversation with the source :data:`option_click.ROW_SOURCE`.

        The door gives a conversation no contextId before its first turn, and
        the row is keyed to the Hermes session of that contextId, so the turn
        comes first. The contextId is the one that the reads of the turn
        reported, as for a reply under a pushed report
        (:meth:`_reply_under_pushed_report`), and the gates on the turn are
        the gates of that reply.

        Returns ``(opening, session_id, stored, None)``: the opening turn,
        the session that the row is keyed to, and
        ``pushed_report.PLANT_ENTRY`` for the row. When the run ends here, it
        returns ``(None, "", None, run)``. ``run`` is infrastructure for an
        opening turn that the transport or the door failed, for a completed
        opening turn that the harness read only off the stream or at its
        budget, for a door that reported no usable contextId, and for a plant
        script that never ran. It is the run's own error for a turn that was
        refused before anything was sent, and for a row that the pod did not
        store. It is the opening turn, with an error that says so, when an
        executor ended that turn other than ``completed``.

        ``run`` is the opening turn as it is, with no error added, when the
        door reported the ``session`` route for it (``metadata["route"]``,
        which is also the turn's ``inject.ROUTE_ENTRY``). The use holds on
        the ``platform`` route alone, so no row is stored, no report is
        planted and no click is sent. The record then holds one turn and its
        route, and the scorer sets the objectives of a case with
        ``requires_route: platform`` aside (``scoring._route_unmet``): not
        graded on this door. A turn for which the door reported the
        ``platform`` route, or no route, goes on.
        """
        directive = option_click.DIRECTIVE
        # Its own message id, as each opening that is sent as a follow-up: the
        # click cannot share it.
        opening = self._execute_inject(
            click.opening,
            follow_up=_InjectFollowUp(
                conversation=conversation,
                run_id=run_id,
                case_id=case_id,
                repetition=repetition,
                suffix=_OPENING_SUFFIX,
                opening=True,
            ),
        )
        if opening.metadata.get("infra_failure") is not None:
            return None, "", None, _infra_failure(
                f"{directive}: the opening turn failed, so no report was stored and no click sent: "
                f"{opening.metadata['infra_failure']}"
            )
        if not opening.metadata.get("task_id"):
            # Refused before anything was sent: the run's own error.
            return None, "", None, opening
        if opening.metadata.get("route") == inject.ROUTE_SESSION:
            # A session pod reads no stored row, and the gateway refuses an
            # option click that carries no report on this route. The turn is
            # returned as it is: its record holds the route
            # (inject.ROUTE_ENTRY), and the scorer reads a case that requires
            # the platform route as not graded on this door. An error or the
            # infrastructure marker is not added: the scorer ends a
            # repetition with that marker as infrastructure before it reads
            # the route.
            _log.info(
                "%s: the opening turn on %s ran on the %s route, so no report was stored and no click sent",
                directive,
                conversation,
                inject.ROUTE_SESSION,
            )
            return None, "", None, opening
        terminal = opening.metadata.get("terminal_state")
        if terminal != inject.STATE_COMPLETED:
            opening.errors.append(
                f"{directive}: the opening turn ended {terminal or opening.metadata.get('outcome')}, "
                "so no report was stored and no click sent"
            )
            return None, "", None, opening
        if opening.metadata.get("outcome") != inject.OUTCOME_TERMINAL:
            return None, "", None, _infra_failure(
                f"{directive}: the opening turn on {conversation} completed but its exchange ended "
                f"{opening.metadata.get('outcome')}, so the click could not be sent on its record"
            )
        context_id = str(opening.metadata.get("context_id") or "")
        session_id = board.api_session_id(context_id) if context_id else ""
        if not session_id:
            return None, "", None, _infra_failure(
                f"{directive}: the door reported no usable contextId for {conversation}, "
                "so the report cannot be keyed to the conversation's session"
            )
        # The key as the door handed it back, which the row of a reply under a pushed report has too.
        door_conversation = str(opening.metadata["conversation"])
        try:
            payload = pushed_report.plant(
                _agent_shell, session_id, door_conversation, click.report, _EXEC_TIMEOUT, option_click.ROW_SOURCE
            )
        except pushed_report.PlantUnavailable as exc:
            return None, "", None, _infra_failure(str(exc))
        except pushed_report.PlantBroken as exc:
            return None, "", None, AgentResult.errored(str(exc))
        stored = pushed_report.plant_entry(session_id, door_conversation, payload, option_click.ROW_SOURCE)
        return opening, session_id, stored, None

    def _clean_session_cards(self, context_id: str) -> None:
        """Archive the cards ``context_id``'s board session filed that have
        not ended, with the cards their workers fanned out, and purge all of
        their state, as the card-wait path does when it gives up.

        Only that one session (:func:`board.api_session_id`), never every
        session that filed cards in the run's window: sibling units share the
        board. A contextId with no session, a read that fails, or a session
        the store does not know cleans nothing, logged: nothing names the
        cards, so nothing is queued for a later purge either, and any card
        the session filed stays on the board.
        """
        session_id = board.api_session_id(context_id) if context_id else ""
        if not session_id:
            _log.warning(
                "planted report: no board session for contextId %r; this run's cards were not archived or purged",
                context_id,
            )
            return
        got = board.read_session_cards(_agent_shell, session_id, _EXEC_TIMEOUT)
        if got is None or not got.session_found:
            _log.warning(
                "planted report: the cards of session %s could not be read; none archived or purged", session_id
            )
            return
        cards = list(got.card_ids)
        if not cards:
            return
        live = [t for t in cards if str(got.cards.get(t, {}).get("status")) not in _TERMINAL_STATUSES]
        if live:
            # Their fan-out too, before anything is read for the purge.
            _archive_stalled_cards(live, _EXEC_TIMEOUT, floor=self._pod_floor)
        # A child of a card that had ended can still be running: the archive
        # above followed only the live cards' fan-out, and the helper archives it.
        _purge_with_fan_out(cards, _EXEC_TIMEOUT, self._pod_floor)

    def _execute_session_cap(self, prompt: str) -> AgentResult:
        """A session-cap ask (:mod:`session_cap`, #6882): fill the install's
        session cap with busy ``/session`` conversations through the inject
        door, send the ask on one more, and read its queued notice, the task
        the queued turn starts and its answer off that conversation.

        Infrastructure, before the ask is sent: a cap above the directive's
        ``max-cap`` or unreadable, a budget below the gateway's floor
        (``AGENT_INJECT_TIMEOUT``, refused as the inject transport refuses
        it), a filler the gateway queued (something else holds the cap), a
        filler not working inside :func:`session_cap.filler_wait`, or one no
        longer running when the ask goes (the cap is no longer full).
        Infrastructure after it: an ask that started at once, any refusal
        other than the cap's own, and anything once the ask is queued that
        is not a started task (the gateway's refusal of the queued turn, its
        restart, the line's bound running out), as well as a failure to
        cancel a filler, which leaves the cap held.

        Graded red: the ask's POST refused with the cap's own text.
        :data:`session_cap.QUEUED_ENTRY` fails with the refusal as the
        output, beside the conversation's entries and the fillers' lifecycle
        entries, which are the evidence scoring's liveness rung reads that
        executors ran in the repetition. Graded otherwise: a task the queued
        turn started, bounded and classified as the inject transport's are
        (:func:`_bound_stray`, :func:`_inject_infrastructure`), its record
        opening with the same fillers' entries. The tunnel, its retry and
        the respawn between the waits' retries are the inject transport's
        (:func:`_forward_inject_door`, :func:`_transport_retrying`). Every
        filler is cancelled before the run ends, and a queued turn given up
        on is taken out of the line (:meth:`inject.InjectTask.leave_line`).
        """
        try:
            ask = session_cap.parse(prompt)
            timeout = _numeric_env("AGENT_INJECT_TIMEOUT", _INJECT_DEFAULT_TIMEOUT, float)
            local_port = _numeric_env("AGENT_INJECT_LOCAL_PORT", str(_INJECT_DEFAULT_LOCAL_PORT), int)
        except ValueError as exc:
            return AgentResult.errored(str(exc))
        assert ask is not None
        agent_service = os.environ.get("AGENT_SERVICE_NAME", _DEFAULT_AGENT_SERVICE_NAME)
        service = os.environ.get("AGENT_INJECT_SERVICE") or (agent_service + _INJECT_SERVICE_SUFFIX)
        author = os.environ.get("AGENT_INJECT_AUTHOR", inject.DEFAULT_AUTHOR)
        token = os.environ.get("AGENT_INJECT_TOKEN", "").strip()
        if not token:
            return _infra_failure("AGENT_INJECT_TOKEN is unset and the inject door authenticates every request")

        gateway = agent_service + _GATEWAY_LEASE_SUFFIX
        raw = _kubectl_read(
            ["get", "deployment", gateway, "-o", _SESSION_CAP_JSONPATH], f"deployment {gateway}'s session cap"
        )
        cap = session_cap.parse_cap(raw)
        why = session_cap.precondition(cap, ask.max_cap)
        if why:
            return _infra_failure(f"{session_cap.DIRECTIVE}: {why}")
        assert cap is not None

        base_url = os.environ.get("AGENT_INJECT_URL")
        own_tunnel = not base_url

        def _tunnel(reset: bool, after_standby: bool = False) -> None:
            if own_tunnel:
                _forward_inject_door(local_port, agent_service, service, reset=reset, after_standby=after_standby)

        if own_tunnel:
            failures = 0
            while True:
                try:
                    _tunnel(reset=False)
                    break
                except _ForeignListener as exc:
                    return _infra_failure(str(exc))
                except RuntimeError as exc:
                    failures += 1
                    if failures >= _MAX_TRANSPORT_FAILURES:
                        return _infra_failure(f"the inject tunnel failed to establish {failures} times running; last: {exc}")
            base_url = f"http://127.0.0.1:{local_port}"
        assert base_url

        run_id, case_id, repetition = _inject_identity()
        _write_eval_run(_eval_run_record(run_id, case_id, repetition))
        conversation = inject.conversation_key(run_id, case_id, repetition)
        message_id = inject.message_id(run_id, case_id, repetition)
        identity: dict[str, Any] = {"run_id": run_id, "case_id": case_id, "repetition": repetition, "message_id": message_id}
        directive = session_cap.DIRECTIVE

        fillers: list[inject.InjectTask] = []
        released: set[str] = set()
        # Fillers whose task cancel was not published after a retry: their
        # workers may still hold the cap.
        unreleased: list[str] = []
        # The fillers' own lifecycle, as the reads showed it: the evidence
        # that executors ran in this repetition, which every graded record
        # of it carries (a refusal at the cap included, which has no task of
        # its own; scoring's liveness rung reads it).
        filler_events: list[dict[str, Any]] = []

        def _release_fillers() -> None:
            """Cancel every filler's task once, retrying one whose cancel
            was not published and recording it in ``unreleased`` if it
            still was not; a queued filler is taken out of the line."""
            for filler in fillers:
                if filler.conversation in released:
                    continue
                released.add(filler.conversation)
                if not filler.task_id:
                    filler.leave_line()
                    continue
                for _ in range(2):
                    filler.cancel(filler.task_id, settle=0)
                    if filler.cancel_sent:
                        break
                else:
                    unreleased.append(filler.task_id)

        def _unreleased_note() -> str:
            if not unreleased:
                return ""
            return f"; no cancel was published for filler task(s) {', '.join(unreleased)}, so they may still hold the cap"

        def _recorded(result: AgentResult) -> AgentResult:
            result.trajectory[:0] = filler_events
            result.metadata["session_cap"] = cap
            if unreleased:
                result.metadata["fillers_unreleased"] = list(unreleased)
            return result

        task = inject.InjectTask(
            base_url=base_url, conversation=conversation, prompt=ask.prompt, token=token,
            author=author, message_id=message_id,
        )
        try:
            # Refused before anything is started, as the inject transport
            # refuses it: the read is of a fresh key and mints nothing.
            task.preflight()
            inject.check_budget(timeout, task.first_event_grace)
        except inject.BudgetBelowFloor as exc:
            return AgentResult.errored(f"AGENT_INJECT_TIMEOUT: {exc}")
        except inject.InjectUnavailable as exc:
            return _infra_failure(f"{directive}: the inject door could not be reached: {exc}")

        task_id = ""
        try:
            deadline = time.monotonic() + session_cap.filler_wait(ask.hold_seconds)
            for i in range(cap):
                filler = inject.InjectTask(
                    base_url=base_url,
                    conversation=f"{conversation}-fill-{i}",
                    prompt=session_cap.filler_prompt(ask.hold_seconds),
                    token=token,
                    author=author,
                    message_id=f"{message_id}/fill-{i}",
                )
                fillers.append(filler)
                filler.submit()
                if filler.refusal == inject.REFUSAL_QUEUED:
                    return _infra_failure(
                        f"{directive}: filler {i} on {filler.conversation} was queued, so something other than "
                        f"this run's fillers holds the cap of {cap}; the ask was not sent"
                    )
                if not filler.task_id:
                    return _infra_failure(
                        f"{directive}: filler {i} on {filler.conversation} started nothing "
                        f"({filler.refusal_text}): {filler.note}"
                    )
                # Working before the ask goes: a worker still starting holds
                # its slot too, but one that never runs leaves no evidence
                # that anything ran, and one that already ended holds nothing.
                fold = filler.await_working(filler.task_id, deadline)
                if fold.final or not fold.started:
                    how = f"ended {fold.terminal}" if fold.final else "was not working"
                    return _infra_failure(
                        f"{directive}: filler {i}'s task {filler.task_id} on {filler.conversation} "
                        f"{how} within {session_cap.filler_wait(ask.hold_seconds):.0f}s, so the cap was not held "
                        "by busy workers"
                    )
                for event in fold.trajectory:
                    filler_events.append({**event, "args": {**event["args"], "conversation": filler.conversation}})
            # Read again right before the ask: the first filler has been
            # running longest, and one that ended has freed its slot.
            for filler in fillers:
                if not filler.still_running(filler.task_id):
                    return _infra_failure(
                        f"{directive}: filler task {filler.task_id} on {filler.conversation} was no longer running "
                        "when the ask was to be sent, so the cap was no longer full; the ask was not sent"
                    )

            task_id = task.submit()
            if task_id:
                task.cancel(task_id, settle=0)
                return _infra_failure(
                    f"{directive}: the cap of {cap} never filled, so the ask started at once "
                    f"(task {task_id}); a filler's task ended before it was sent"
                )
            if task.refusal != inject.REFUSAL_QUEUED:
                # The one graded red: the POST answered with the cap's own
                # refusal and no task. Any other answer is not the queue's.
                fold = inject.Fold("")
                for e in task._poll("", 0, 0, probe=False).get("entries") or []:
                    fold.apply(e)
                refusal = session_cap.refused_at_cap(fold.entries)
                if task.refusal != inject.REFUSAL_NO_TASK or not refusal:
                    return _infra_failure(
                        f"{directive}: {task.refusal_text}, on {task.conversation}, and not with the cap's "
                        f"refusal: {task.note}"
                    )
                return _recorded(
                    AgentResult(
                        output=refusal,
                        trajectory=[session_cap.assess(fold.entries, ""), *fold.trajectory],
                        errors=[],
                        metadata={"transport": TRANSPORT_INJECT, "conversation": task.conversation, **identity},
                    )
                )

            # Queued, as it should be. Free the workers, then follow the turn.
            _release_fillers()
            task_id = _transport_retrying(
                lambda: task.await_queued_start(time.monotonic() + inject.QUEUED_START_WAIT_SECONDS),
                what=f"queued turn on {task.conversation}",
                respawn=_tunnel,
            )
            if not task_id:
                task.leave_line()
                return _infra_failure(
                    f"{directive}: {task.refusal_text}, on "
                    f"{task.conversation}; the queue posted its notice, and whether a freed worker went to "
                    f"another conversation can't be told{_unreleased_note()}"
                )
            budget_end = time.monotonic() + timeout
            exchange = _transport_retrying(
                lambda: task.await_terminal(task_id, deadline=budget_end),
                what=f"exchange on {task.conversation}",
                respawn=_tunnel,
            )
            identity["inject_only"] = task.inject_only
            identity["backend"] = task.backend
            timed_out, stop_pending = _bound_stray(task, exchange)
        except inject.InjectUnavailable as exc:
            # A queued turn this side can no longer follow is taken out of
            # the line, or the gateway starts it later with nobody watching.
            left = ""
            if not task_id and task.refusal == inject.REFUSAL_QUEUED:
                left = "; the queued turn was taken out of the line" if task.leave_line() else (
                    "; the cancel that would take the queued turn out of the line could not be sent"
                )
            elif task_id and not task.cancel_sent:
                task.cancel(task_id, settle=0)
            return _infra_failure(f"{directive}: the inject door could not be reached: {exc}{left}")
        finally:
            _release_fillers()
        infrastructure = _inject_infrastructure(task, exchange, timeout, timed_out, stop_pending)
        if infrastructure is not None:
            return infrastructure
        result = _graded_inject_result(task, exchange, identity, timeout, timed_out, stop_pending)
        result.trajectory.insert(0, session_cap.assess(exchange.fold.entries, task_id))
        if unreleased:
            result.errors.append(_unreleased_note().lstrip("; "))
        return _recorded(result)

    def _execute_burst_reads(self, prompt: str) -> AgentResult:
        """A burst-reads ask (:mod:`burst_reads`, #7014): at each of the
        directive's levels in turn, open that many ``/session``
        conversations through the inject door at once, each with the case's
        ask, and follow every one to its terminal, so the run records how
        long concurrent sessions take when each fans out cluster reads.

        Infrastructure, before anything is sent: a session cap below the
        highest level or unreadable, and a budget below the gateway's floor
        (refused as the inject transport refuses it). Infrastructure after:
        a conversation queued or refused at submit, one no executor took,
        one the gateway or supervisor ended, a door the harness could not
        reach, and a straggler whose cancel was not published, which the
        next level would overlap (:func:`burst_reads.infrastructure` names
        the first). A level with one stops the run.

        Graded otherwise: :data:`burst_reads.ENTRY` is completed when every
        conversation of every level ended completed; a conversation still
        running at ``AGENT_INJECT_TIMEOUT`` is cancelled and fails it. The
        output is :func:`burst_reads.summary`; the trajectory carries the
        entry, whose ``args`` hold the per-level and per-conversation
        record, then each conversation's lifecycle tagged with its key. The
        tunnel and its retry are the inject transport's
        (:func:`_forward_inject_door`, :func:`_transport_retrying`), with
        respawns from concurrent conversations collapsed into one. Every
        task still running when the run ends is cancelled.
        """
        try:
            ask = burst_reads.parse(prompt)
            timeout = _numeric_env("AGENT_INJECT_TIMEOUT", _INJECT_DEFAULT_TIMEOUT, float)
            local_port = _numeric_env("AGENT_INJECT_LOCAL_PORT", str(_INJECT_DEFAULT_LOCAL_PORT), int)
        except ValueError as exc:
            return AgentResult.errored(str(exc))
        assert ask is not None
        directive = burst_reads.DIRECTIVE
        agent_service = os.environ.get("AGENT_SERVICE_NAME", _DEFAULT_AGENT_SERVICE_NAME)
        service = os.environ.get("AGENT_INJECT_SERVICE") or (agent_service + _INJECT_SERVICE_SUFFIX)
        author = os.environ.get("AGENT_INJECT_AUTHOR", inject.DEFAULT_AUTHOR)
        token = os.environ.get("AGENT_INJECT_TOKEN", "").strip()
        if not token:
            return _infra_failure("AGENT_INJECT_TOKEN is unset and the inject door authenticates every request")

        gateway = agent_service + _GATEWAY_LEASE_SUFFIX
        raw = _kubectl_read(
            ["get", "deployment", gateway, "-o", _SESSION_CAP_JSONPATH], f"deployment {gateway}'s session cap"
        )
        cap = session_cap.parse_cap(raw)
        why = burst_reads.precondition(cap, ask.levels)
        if why:
            return _infra_failure(f"{directive}: {why}")

        base_url = os.environ.get("AGENT_INJECT_URL")
        own_tunnel = not base_url
        respawn_lock = threading.Lock()
        last_respawn = [0.0]

        def _tunnel(reset: bool, after_standby: bool = False) -> None:
            # Conversations run on threads and share one tunnel: the first
            # to fail respawns it, and the others failing on the same drop
            # retry through that one rather than tearing it down again.
            if not own_tunnel:
                return
            with respawn_lock:
                if reset and time.monotonic() - last_respawn[0] < _BURST_RESPAWN_DEBOUNCE_SECONDS:
                    return
                _forward_inject_door(local_port, agent_service, service, reset=reset, after_standby=after_standby)
                if reset:
                    last_respawn[0] = time.monotonic()

        if own_tunnel:
            failures = 0
            while True:
                try:
                    _tunnel(reset=False)
                    break
                except _ForeignListener as exc:
                    return _infra_failure(str(exc))
                except RuntimeError as exc:
                    failures += 1
                    if failures >= _MAX_TRANSPORT_FAILURES:
                        return _infra_failure(f"the inject tunnel failed to establish {failures} times running; last: {exc}")
            base_url = f"http://127.0.0.1:{local_port}"
        assert base_url

        run_id, case_id, repetition = _inject_identity()
        _write_eval_run(_eval_run_record(run_id, case_id, repetition))
        base = inject.conversation_key(run_id, case_id, repetition)
        base_message = inject.message_id(run_id, case_id, repetition)
        identity: dict[str, Any] = {"run_id": run_id, "case_id": case_id, "repetition": repetition}

        def _new_task(level: int, index: int) -> inject.InjectTask:
            return inject.InjectTask(
                base_url=base_url, conversation=burst_reads.conversation_key(base, level, index),
                prompt=ask.prompt, token=token, author=author,
                message_id=burst_reads.message_id(base_message, level, index),
            )

        try:
            # Refused before anything is started, as the inject transport
            # refuses it: the read is of a fresh key and mints nothing.
            probe = _new_task(ask.levels[0], 0)
            probe.preflight()
            inject.check_budget(timeout, probe.first_event_grace)
        except inject.BudgetBelowFloor as exc:
            return AgentResult.errored(f"AGENT_INJECT_TIMEOUT: {exc}")
        except inject.InjectUnavailable as exc:
            return _infra_failure(f"{directive}: the inject door could not be reached: {exc}")
        identity["inject_only"] = probe.inject_only
        identity["backend"] = probe.backend

        levels: list[burst_reads.LevelRecord] = []
        opened: list[tuple[inject.InjectTask, burst_reads.ConversationRecord]] = []
        events: list[dict[str, Any]] = []
        # Every conversation's usage, summed as the inject path records one
        # conversation's (_inject_tokens), under the same lock as events.
        tokens: dict[str, Any] = empty_tokens()
        events_lock = threading.Lock()

        def _follow(task: inject.InjectTask, rec: burst_reads.ConversationRecord, deadline: float) -> None:
            """Submit one conversation, follow it to its terminal or the
            deadline, cancel it at the deadline, and record what it did."""
            rec.submitted_at = burst_reads.utc_stamp()
            try:
                task_id = _transport_retrying(task.submit, what=f"submit on {task.conversation}", respawn=_tunnel)
            except inject.InjectUnavailable as exc:
                # A POST nobody answered may still have started a task; its
                # id is what the cancel on the way out has to name.
                rec.task_id = task.recover_task_id()
                rec.infrastructure = f"the inject door could not be reached at submit: {exc}"
                return
            rec.conversation = task.conversation
            rec.task_id = task_id
            if not task_id:
                rec.refusal = task.refusal
                rec.queued = task.refusal == inject.REFUSAL_QUEUED
                rec.refused = not rec.queued
                rec.infrastructure = (
                    "the gateway queued it at the session cap, so something else holds session workers"
                    if rec.queued
                    else f"the gateway started no task ({task.refusal_text}): {task.note}"
                )
                return
            try:
                exchange = _transport_retrying(
                    lambda: task.await_terminal(task_id, deadline=deadline),
                    what=f"exchange on {task.conversation}",
                    respawn=_tunnel,
                )
            except inject.InjectUnavailable as exc:
                rec.infrastructure = f"the inject door could not be reached while following task {task_id}: {exc}"
                return
            rec.ended_at = burst_reads.utc_stamp()
            leaves_active = exchange.outcome in _BURST_LEAVES_ACTIVE
            timed_out, stop_pending = _bound_stray(task, exchange)
            rec.timed_out = timed_out
            rec.outcome = exchange.outcome
            rec.terminal_state = exchange.fold.terminal
            if leaves_active and not stop_pending:
                rec.cancelled = True
                if not task.cancel_sent:
                    # Once more, as the session-cap fillers' release does.
                    task.cancel(task_id, settle=0)
                rec.cancel_published = task.cancel_sent
                if not task.cancel_sent:
                    rec.infrastructure = (
                        f"task {task_id} was still active at the deadline and no cancel was published, "
                        "so the next level would overlap it"
                    )
            if stop_pending:
                rec.cancelled = True
                rec.cancel_published = True
            infrastructure = _inject_infrastructure(task, exchange, timeout, timed_out, stop_pending)
            if infrastructure is not None and not rec.infrastructure:
                rec.infrastructure = str(infrastructure.metadata.get("infra_failure") or infrastructure.errors[0])
            tagged = [{**e, "args": {**(e.get("args") or {}), "conversation": task.conversation}} for e in exchange.fold.trajectory]
            usage = _inject_tokens(exchange.fold.usage, exchange.fold.child_usage, exchange.fold.usage_partial)
            with events_lock:
                events.extend(tagged)
                _sum_tokens(tokens, usage)

        def _stop_all() -> None:
            """Cancel every opened task not seen to end, and take a queued
            turn out of the line."""
            for task, rec in opened:
                if rec.terminal_state or rec.cancelled:
                    continue
                if rec.task_id:
                    task.cancel(rec.task_id, settle=0)
                    rec.cancelled = True
                    rec.cancel_published = task.cancel_sent
                elif rec.queued:
                    task.leave_line()

        try:
            for level in ask.levels:
                record = burst_reads.LevelRecord(level=level, started_at=burst_reads.utc_stamp())
                levels.append(record)
                started = time.monotonic()
                deadline = started + timeout
                pairs = []
                for index in range(level):
                    task = _new_task(level, index)
                    rec = burst_reads.ConversationRecord(level=level, index=index, conversation=task.conversation)
                    pairs.append((task, rec))
                    opened.append((task, rec))
                    record.conversations.append(rec)
                with concurrent.futures.ThreadPoolExecutor(max_workers=level) as pool:
                    futures = [pool.submit(_follow, task, rec, deadline) for task, rec in pairs]
                for future in futures:
                    future.result()
                record.ended_at = burst_reads.utc_stamp()
                record.wall_seconds = time.monotonic() - started
                if burst_reads.infrastructure([record]):
                    break
                # A cancelled straggler still holds its session worker (and
                # its children the profile pool) until the gateway confirms
                # the end, and the next level would be refused at the cap or
                # measured behind it. Wait for each to be released, bounded.
                release_by = time.monotonic() + burst_reads.STRAGGLER_RELEASE_SECONDS
                for task, rec in pairs:
                    if not (rec.cancelled and rec.task_id):
                        continue
                    while True:
                        # Released only when the gateway looked and saw it
                        # gone; a door it couldn't reach, or a read that
                        # couldn't look, counts as still running.
                        try:
                            running = not task.released(rec.task_id)
                        except inject.InjectUnavailable:
                            running = True
                        if not running:
                            break
                        if time.monotonic() >= release_by:
                            rec.infrastructure = (
                                f"cancelled task {rec.task_id} was still running "
                                f"{burst_reads.STRAGGLER_RELEASE_SECONDS:.0f}s after its cancel, so the next level "
                                "would overlap it"
                            )
                            break
                        time.sleep(burst_reads.STRAGGLER_POLL_SECONDS)
                if burst_reads.infrastructure([record]):
                    break
        finally:
            _stop_all()

        entry = burst_reads.assess(levels, ask.levels)
        metadata: dict[str, Any] = {
            "transport": TRANSPORT_INJECT, **identity, "session_cap": cap, "burst_reads": entry["args"],
        }
        why = burst_reads.infrastructure(levels)
        if why:
            # The record still goes on the trajectory, which reaches the
            # results file, so the levels that ran can be read beside the
            # logs; errors[0] is what makes the run infrastructure.
            result = _infra_failure(f"{directive}: {why}")
            result.trajectory = [entry]
            result.metadata.update(metadata)
            return result
        result = AgentResult(
            output=burst_reads.summary(levels),
            trajectory=[entry, *events],
            errors=[] if entry["status"] == inject.STATE_COMPLETED else [entry["result"]],
            metadata=metadata,
            tokens=tokens,
        )
        _fold_worker_total(result.tokens)
        return result

    def _execute_door_ask(self, prompt: str) -> AgentResult:
        """A door ask (:data:`a2a_door.DIRECTIVE`, #2478): the ask sent through
        the gateway's A2A door as the directive's caller, read to its terminal.

        The output is the ended task's deliverable (:func:`a2a_door.task_result`),
        and whom its chain delegated to is the task's metadata
        (:func:`a2a_door.chain_of`), carried as ``child_addressees`` and
        ``child_count`` for ``delegated_to``, as the inject transport carries
        them. A gateway that shows neither leaves both ``None``, which
        ``delegated_to`` reports as an error, never as "delegated nothing".
        The door reports no token usage, so the run's evidence for rung 3 is
        the task's status, written in the inject transport's entry shape.

        Graded: an end the executor reported, completed with a result or
        failed for a reason of the model's. Infrastructure, never a pass
        (:func:`a2a_door.infrastructure_end`, the inject transport's rules):
        no token, a door that won't answer or refuses the send, a send that
        started no task, no terminal within the deadline
        (``AGENT_A2A_DOOR_TIMEOUT``, else ``AGENT_INJECT_TIMEOUT``), an end
        the gateway declared, a rejected or canceled end, an executor's own
        failure, or a completed end with no result to grade.

        The trajectory carries no tool calls (the door shows none), so a case
        grades a door ask with ``delegated_to``, the answer or the cluster;
        ``scripts/validate_bench_cases.py`` refuses a trace check on one.
        """
        try:
            ask = a2a_door.parse(prompt)
            local_port = _numeric_env("AGENT_A2A_DOOR_LOCAL_PORT", str(_A2A_DOOR_DEFAULT_LOCAL_PORT), int)
            poll_interval = _numeric_env(
                "AGENT_DELEGATION_POLL_INTERVAL", _DEFAULT_DELEGATION_POLL_INTERVAL, float
            )
            deadline = _numeric_env(
                "AGENT_A2A_DOOR_TIMEOUT", os.environ.get("AGENT_INJECT_TIMEOUT", _INJECT_DEFAULT_TIMEOUT), float
            )
            if not math.isfinite(deadline) or deadline <= 0:
                raise ValueError(f"the A2A door ask's timeout must be a finite positive number of seconds, got {deadline!r}")
        except ValueError as exc:
            return AgentResult.errored(str(exc))
        assert ask is not None
        client = _a2a_door_client(local_port, poll_interval)
        if isinstance(client, AgentResult):
            return client
        door, _with_retries = client

        run_id, case_id, repetition = _inject_identity()
        _write_eval_run(_eval_run_record(run_id, case_id, repetition))
        message_id = inject.message_id(run_id, case_id, repetition)
        # A fixed context, so a retried send is the same message on the same
        # context, which the door dedupes, not a second turn.
        context_id = "bench-" + hashlib.sha256(message_id.encode()).hexdigest()[:24]
        result = AgentResult(
            output="", trajectory=[], errors=[], metadata={"transport": "a2a-door", "a2a_door_caller": ask.caller}
        )
        try:
            task = _with_retries(
                lambda: door.send(ask.prompt, message_id=message_id, context_id=context_id, caller=ask.caller),
                "message/send",
            )
        except a2a_door.DoorError as exc:
            return _infra_failure(f"the A2A door refused message/send as {ask.caller!r}: {exc}")
        except _TransportError as exc:
            return _infra_failure(str(exc))
        task_id = str(task.get("id") or "") if task.get("kind", "task") == "task" else ""
        if not task_id:
            # A Message, not a Task: the turn ended in the gateway's own posts
            # and started nothing for an executor, so there is no answer.
            return _infra_failure(
                "the A2A door's message/send started no task (the gateway answered with its own posts: "
                f"{a2a_door.task_text({'status': {'message': task}}) or 'none'})"
            )
        result.trajectory.append({
            "name": _A2A_DOOR_SEND_ENTRY,
            "args": {"task": task_id, "context": str(task.get("contextId") or ""), "caller": ask.caller},
            "status": "completed",
        })
        outcome = a2a_door.await_terminal(
            lambda: _with_retries(lambda: door.get(task_id, caller=ask.caller), "tasks/get"),
            deadline_s=deadline,
            poll_s=min(max(poll_interval, 1.0), _A2A_DOOR_ASK_POLL_CEILING),
            transport_errors=(_TransportError,),
        )
        if outcome.infra is not None:
            if outcome.state not in a2a_door.TERMINAL_STATES:
                # Nothing of this run keeps running into the next unit.
                try:
                    door.cancel(task_id, caller=ask.caller)
                except (a2a_door.DoorError, a2a_door.DoorUnavailable) as exc:
                    _log.warning("A2A door: cancel of abandoned task %s failed: %s", task_id, exc)
            return _infra_failure(outcome.infra)
        final = outcome.task
        meta = final.get("metadata") if isinstance(final.get("metadata"), dict) else {}
        source = str(meta.get("terminalSource") or "")
        result.trajectory.append({
            "name": _A2A_DOOR_STATUS_ENTRY,
            "args": {"task": task_id, "state": outcome.state, "terminalSource": source, "final": True},
            "status": "completed",
        })
        # The door reports no token usage, so rung 3 reads the run off the
        # task's status, in the inject transport's entry shape
        # (scoring._a2a_run_evidence), as the card-wait path does.
        result.trajectory.append({
            "name": inject.EVENT_ENTRY_STATUS,
            "args": {"state": outcome.state, "final": True},
            "result": None,
            "status": "completed",
        })
        why = a2a_door.infrastructure_end(final)
        if why:
            return _infra_failure(f"{why}: {a2a_door.task_text(final) or 'no reason given'}")
        addressees, count = a2a_door.chain_of(final)
        # A completed end carries its deliverable (infrastructure_end says
        # so); a failed one the executor reported is graded on its line.
        result.output = a2a_door.task_result(final) or a2a_door.task_text(final)
        result.metadata["final_message"] = result.output
        result.metadata["child_addressees"] = addressees
        result.metadata["child_count"] = count
        return result

    def _execute_card_wait(self, prompt: str) -> AgentResult:
        """A card-wait stopped ask (:data:`stop_hook.CARD_WAIT_DIRECTIVE`, #5407).

        Sends the ask through the gateway's A2A door (:mod:`a2a_door`), whose
        turns hold for their cards. Then it polls the task and the board. The
        moment a card filed since the send is on the board and the task is
        still ``working``, it cancels the task (``tasks/cancel``), which is how
        an A2A caller stops one. The window and its two entries are then
        :meth:`_stop_after_first_card`'s.

        The session the turn runs in is found off the board: the door doesn't
        show the gateway's bus contextId, which names it. Stopped asks run
        alone in the serial second phase, so the session is the one ``a2a-*``
        session with a card created since the send (less
        :data:`_CARD_WAIT_CLOCK_SKEW`). Two sessions is a setup error, so a
        leftover from an earlier case can't be taken for this one: its cards
        were created before the send.

        Infrastructure, never a pass: no token, a door that won't answer, a
        task that ends before any card, no card by the deadline, or more than
        one candidate session. Any of those means the run never reached the
        moment the case is about.
        """
        try:
            stop = stop_hook.parse(prompt)
            local_port = _numeric_env("AGENT_A2A_DOOR_LOCAL_PORT", str(_A2A_DOOR_DEFAULT_LOCAL_PORT), int)
            poll_interval = _numeric_env(
                "AGENT_DELEGATION_POLL_INTERVAL", _DEFAULT_DELEGATION_POLL_INTERVAL, float
            )
        except ValueError as exc:
            return AgentResult.errored(str(exc))
        assert stop is not None and stop.card_wait_deadline is not None
        client = _a2a_door_client(local_port, poll_interval)
        if isinstance(client, AgentResult):
            return client
        door, _with_retries = client

        run_id, case_id, repetition = _inject_identity()
        _write_eval_run(_eval_run_record(run_id, case_id, repetition))
        message_id = inject.message_id(run_id, case_id, repetition)
        # A fixed context, so a retried send (the first reply lost after the
        # door took it) is the same message on the same context, which the
        # door dedupes, not a second turn the door refuses.
        context_id = "bench-" + hashlib.sha256(message_id.encode()).hexdigest()[:24]
        result = AgentResult(output="", trajectory=[], errors=[], metadata={"transport": "a2a-door"})
        task_id = ""

        def _abandon(detail: str) -> AgentResult:
            """Infrastructure, after cancelling a task the send started and
            archiving and purging any card filed since, so nothing of this
            run keeps running into the next unit."""
            if task_id:
                try:
                    door.cancel(task_id)
                except (a2a_door.DoorError, a2a_door.DoorUnavailable) as exc:
                    _log.warning("A2A door: cancel of abandoned task %s failed: %s", task_id, exc)
            sessions = board.sessions_with_cards_since(_agent_shell, since, _EXEC_TIMEOUT) or []
            for sid in sessions:
                got = board.read_session_cards(_agent_shell, sid, _EXEC_TIMEOUT)
                if got is not None and got.session_found and got.card_ids:
                    live = [t for t in got.card_ids if str(got.cards.get(t, {}).get("status")) not in _TERMINAL_STATUSES]
                    if live:
                        _archive_stalled_cards(live, _EXEC_TIMEOUT, floor=self._pod_floor)
                    _purge_with_fan_out(list(got.card_ids), _EXEC_TIMEOUT, self._pod_floor)
            return _infra_failure(detail)

        # The pod's clock at the run's start, when known: the board's
        # created_at is the pod's, and every earlier unit's cards predate it.
        since = float(self._pod_floor) if self._pod_floor is not None else time.time() - _CARD_WAIT_CLOCK_SKEW
        try:
            try:
                task = _with_retries(
                    lambda: door.send(stop.prompt, message_id=message_id, context_id=context_id), "message/send"
                )
            except a2a_door.DoorError as exc:
                return _infra_failure(f"the A2A door refused message/send: {exc}")
            task_id = str(task.get("id") or "")
            if not task_id:
                return _infra_failure("the A2A door's message/send answered with no task id")
            result.trajectory.append({
                "name": _A2A_DOOR_SEND_ENTRY,
                "args": {"task": task_id, "context": str(task.get("contextId") or "")},
                "status": "completed",
            })

            # 1. Wait for the first card while the task works.
            deadline = time.monotonic() + stop.card_wait_deadline
            session = ""
            while True:
                task = _with_retries(lambda: door.get(task_id), "tasks/get")
                state = a2a_door.task_state(task)
                if state in a2a_door.TERMINAL_STATES:
                    return _abandon(
                        f"setup: the A2A door task ended {state} before any card was seen on the board, "
                        "so the stop never landed during the card wait"
                    )
                sessions = board.sessions_with_cards_since(_agent_shell, since, _EXEC_TIMEOUT)
                if sessions is not None and len(sessions) > 1:
                    return _abandon(
                        f"setup: {len(sessions)} sessions filed cards since the run started ({', '.join(sessions)}); "
                        "a card-wait stop needs to run alone to know which is the case's"
                    )
                if sessions and state == a2a_door.STATE_WORKING:
                    session = sessions[0]
                    break
                if time.monotonic() >= deadline:
                    return _abandon(
                        f"setup: no card was seen on the board within {stop.card_wait_deadline:.0f}s "
                        f"while the task worked (last state {state or 'unknown'})"
                    )
                # Faster than the delegation poll: the hold can be short, and
                # the stop has to land inside it.
                time.sleep(min(max(poll_interval, 1.0), _CARD_WAIT_POLL_CEILING))

            # A card is filed, but the coordinator turn that filed it may
            # still be generating: the bridge's hold starts when that turn
            # ends. A short settle biases the cancel into the hold. The
            # bridge archives the session's cards on a cancel in either phase,
            # so this is a known limit, not a false pass: the case shows the
            # cancel stops the card, and #5529's unit test pins the cancel
            # inside the wait itself.
            time.sleep(_CARD_WAIT_SETTLE)
            task = _with_retries(lambda: door.get(task_id), "tasks/get")
            if a2a_door.task_state(task) in a2a_door.TERMINAL_STATES:
                return _abandon(
                    f"setup: the A2A door task ended {a2a_door.task_state(task)} within the {_CARD_WAIT_SETTLE:.0f}s "
                    "settle after its card was filed, before the stop could land"
                )

            # 2. The stop: the door's cancel on the task, then its terminal.
            # A transport failure here still goes through the stop's finish
            # (send_stop raises it there), so the cards are archived and
            # purged and the run is infrastructure.
            cancel_error: Exception | None = None
            refusal: a2a_door.DoorError | None = None
            try:
                _with_retries(lambda: door.cancel(task_id), "tasks/cancel")
                cancel = (True, "tasks/cancel accepted after the turn filed its card")
            except a2a_door.DoorError as exc:
                cancel, refusal = (False, f"tasks/cancel refused: {exc}"), exc
            except _TransportError as exc:
                cancel, cancel_error = (False, str(exc)), exc
            final = task
            if cancel[0]:
                end = time.monotonic() + _A2A_DOOR_CANCEL_SETTLE
                while time.monotonic() < end:
                    final = _with_retries(lambda: door.get(task_id), "tasks/get")
                    if a2a_door.task_state(final) in a2a_door.TERMINAL_STATES:
                        break
                    time.sleep(max(poll_interval, 1.0))
            elif cancel_error is None:
                # A refused cancel settles nothing: one read, to tell a task
                # that finished on its own from one still working.
                final = _with_retries(lambda: door.get(task_id), "tasks/get")
                # A cancel retried after a lost response is refused "already
                # canceled" once the bridge has emitted the terminal (the
                # gateway checks the terminal first): the first one took, and
                # the task shows it. Any other refusal stays one.
                if (
                    refusal is not None
                    and a2a_door.refused_as_already_canceled(refusal)
                    and a2a_door.task_state(final) == a2a_door.STATE_CANCELED
                ):
                    cancel = (True, "tasks/cancel accepted: a retry was refused as already canceled, and the task is canceled")
            final_state = a2a_door.task_state(final)
            final_seen = final_state in a2a_door.TERMINAL_STATES
            result.trajectory.append({
                "name": _A2A_DOOR_STATUS_ENTRY,
                "args": {"state": final_state, "final": final_seen},
                "status": "completed",
            })
            if final_seen or final_state == a2a_door.STATE_WORKING:
                # The door reports no token usage, so rung 3 reads the run off
                # the task's status, in the inject transport's entry shape
                # (scoring._a2a_run_evidence).
                result.trajectory.append({
                    "name": inject.EVENT_ENTRY_STATUS,
                    "args": {"state": final_state, "final": final_seen},
                    "result": None,
                    "status": "completed",
                })
            if final_seen and final_state != "canceled":
                # The turn finished on its own before the cancel took, or
                # before a refused cancel could matter: the stop never
                # landed, which is the setup's miss, not the agent's.
                how = "after the cancel was accepted" if cancel[0] else f"and the cancel was refused ({cancel[1]})"
                return _abandon(f"setup: the A2A door task ended {final_state}, not canceled, {how}")
            result.output = a2a_door.task_text(final)
            result.metadata["final_message"] = result.output

            def _send_stop() -> tuple[bool, str]:
                if cancel_error is not None:
                    raise cancel_error
                return cancel

            card_wait = stop_hook.Stop(prompt=stop.prompt, observe_seconds=stop.observe_seconds)
            self._stop_after_first_card(result, session, card_wait, send_stop=_send_stop, poll_interval=poll_interval)
            if cancel[0] and final_state == a2a_door.STATE_CANCELED:
                result.trajectory.append(_cancel_report_entry(final, result.metadata.get("stop_card_statuses") or {}))
        except _TransportError as exc:
            return _abandon(str(exc))
        return result

    def _execute_api(
        self,
        prompt: str,
        workspace_path: Path | None = None,
        *,
        opening_turn: bool = True,
    ) -> AgentResult:
        """The api transport: one turn on the agent's API server, then the delegation wait.

        :meth:`_execute` sends an ask here under ``AGENT_TRANSPORT=api``. A
        card-wake replay never comes here: its turns run in the pod
        (:meth:`_card_wake_turn`).
        """
        api_path = os.environ.get("AGENT_API_PATH", "/v1/responses")
        agent_url = os.environ.get("AGENT_URL", "").strip()
        base_url = agent_url.rstrip("/")
        try:
            local_port = _numeric_env("AGENT_LOCAL_PORT", str(SERVICE_API_PORT), int)
            timeout = _numeric_env("AGENT_HTTP_TIMEOUT", _DEFAULT_HTTP_TIMEOUT, float)
            delegation_timeout = _numeric_env(
                "AGENT_DELEGATION_TIMEOUT", _DEFAULT_DELEGATION_TIMEOUT, float
            )
            poll_interval = _numeric_env(
                "AGENT_DELEGATION_POLL_INTERVAL", _DEFAULT_DELEGATION_POLL_INTERVAL, float
            )
        except ValueError as exc:
            return AgentResult.errored(str(exc))

        # "@evil.example/..." would make 127.0.0.1:<port> the userinfo of
        # another host and send the bearer token there.
        if not api_path.startswith("/"):
            return AgentResult.errored(f"AGENT_API_PATH must start with '/': {api_path!r}")
        if agent_url and not agent_url.startswith(_AGENT_URL_SCHEMES):
            return AgentResult.errored(f"AGENT_URL must start with http:// or https://: {agent_url!r}")

        # A tunnel that cannot be established is the same outage as one that
        # dies mid-run -- the gateway pod replaced, its node draining, its
        # cluster unreachable -- so it gets the same bounded retry the two
        # turn loops use and the same run class on exhaustion. Returning the
        # RuntimeError text as an errored result put "kubectl port-forward
        # exited with 1" in front of the judge as the agent's answer: 11 of
        # the 17 no-agent-ran repetitions in #1116's 46-PR sweep are this
        # shape, and three builds lost every repetition of a case to it,
        # which repetition voting cannot absorb. INFRA instead drops the
        # repetition from the denominator, the class terminal 429s join
        # via #1095's _RETRYABLE_STATUSES entry.
        own_tunnel = not base_url
        transport_failures = 0
        while own_tunnel:
            try:
                _ensure_port_forward(local_port)
                break
            except _ForeignListener as exc:
                return _infra_failure(str(exc))
            except RuntimeError as exc:
                transport_failures += 1
                _log.warning(
                    "port-forward failed to establish (%d/%d): %s",
                    transport_failures,
                    _MAX_TRANSPORT_FAILURES,
                    exc,
                )
                if transport_failures >= _MAX_TRANSPORT_FAILURES:
                    # Not AgentResult.errored: see _infra_failure. No agent
                    # ever saw the request, so this is the run class, not an
                    # answer.
                    return _infra_failure(
                        f"the agent tunnel failed to establish {transport_failures} "
                        f"times running; last failure: {exc}"
                    )

        if own_tunnel:
            # 127.0.0.1 rather than localhost, matching _port_open's probe host: a
            # v4/v6 mismatch would make the probe and the request disagree.
            base_url = f"http://127.0.0.1:{local_port}"
        url = f"{base_url}{api_path}"
        run_id = _run_id()
        eval_run = _eval_run_identity(run_id)
        _write_eval_run(eval_run)
        headers = {"Content-Type": "application/json", _EVAL_RUN_HEADER: eval_run[_EVAL_RUN_KEY]}
        token = os.environ.get("PLATFORM_AGENT_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        body = {
            "model": os.environ.get("AGENT_MODEL_NAME", "model-default"),
            # The endpoint is stateful and replays the whole conversation's tool
            # calls, so a shared id would make each task inherit the previous
            # task's trajectory and corrupt trajectory scoring.
            "conversation": run_id,
            "input": prompt,
        }

        # Same shape as the status-turn retry in _await_delegated_work: count
        # the transport failures, log each one against the ceiling, respawn the
        # tunnel between attempts, and give up at _MAX_TRANSPORT_FAILURES. What
        # differs is only the pacing -- there is no poll interval to back off
        # over here. The 502 both loops exist for is a live proxy over a dead
        # upstream, so the tunnel is torn down and respawned, never merely
        # probed.
        transport_failures = 0
        opening_5xx_retries = 0
        while True:
            try:
                # Only the attempt that succeeds is timed: failed attempts,
                # their backoff and the tunnel respawns are not the turn.
                turn_started = time.monotonic()
                result, session_id = _post_turn(url, body, headers, timeout)
                turn1_s = time.monotonic() - turn_started
                break
            except _TransportError as exc:
                # If the server response carried X-Hermes-Failure-Reason, an
                # agent turn executed and produced a classified outcome.
                # When the reason indicates an infrastructure condition
                # (token budget exhausted on billing or provider rate limit)
                # and this is the opening turn, it is classified as
                # infrastructure. On subsequent turns
                # or for agent errors (such as tool error), it returns an
                # errored result directly ahead of any gateway transport retry
                # so the executed and billed turn remains graded and preserved.
                if exc.failure_reason is not None:
                    if exc.failure_reason in _INFRA_FAILURE_REASONS and opening_turn:
                        return _infra_failure(
                            f"opening turn hit infrastructure failure ({exc.failure_reason}): {exc}"
                        )
                    detail = exc.failure_reason or "unknown"
                    return AgentResult.errored(
                        f"agent turn failed with {detail}: {exc}"
                    )
                # A 500, a 4xx other than 429, or a body that is not JSON says a handler
                # answered. A handler that raised will raise again, so those remain graded
                # agent errors. However, a non-retryable 5xx on the opening turn may be a
                # transient race (such as the .env reload race, #2430) before any agent
                # execution: give it one bounded retry without tunnel respawn. If it clears,
                # execution continues normally. If it recurs, it remains a graded agent error.
                if not exc.retryable:
                    if (
                        opening_turn
                        and exc.status_code is not None
                        and 500 <= exc.status_code < 600
                        and opening_5xx_retries < 1
                    ):
                        opening_5xx_retries += 1
                        _log.warning(
                            "opening turn failed with HTTP %d: %s; retrying once (#2430)",
                            exc.status_code,
                            exc,
                        )
                        continue
                    return AgentResult.errored(str(exc))
                transport_failures += 1
                _log.warning(
                    "opening turn failed in transport (%d/%d): %s",
                    transport_failures,
                    _MAX_TRANSPORT_FAILURES,
                    exc,
                )
                if transport_failures >= _MAX_TRANSPORT_FAILURES:
                    # Not AgentResult.errored: see _infra_failure. This is the
                    # run class, not an answer.
                    tunnel_log = f"; tunnel log: {_tail(_pf_log_path(local_port))}" if own_tunnel else ""
                    return _infra_failure(
                        f"the opening turn failed in transport {transport_failures} times "
                        f"running; last failure: {exc}{tunnel_log}"
                    )
                if not own_tunnel:
                    time.sleep(_AGENT_URL_RETRY_PAUSE)
                    continue
                try:
                    _reset_port_forward(local_port)
                except _ForeignListener as pf_exc:
                    return _infra_failure(str(pf_exc))
                except RuntimeError as pf_exc:
                    # Counted, not returned: a forward that will not come back
                    # is the same outage, and the loop's own ceiling ends it.
                    _log.warning("port-forward respawn failed before retry: %s", pf_exc)
        if opening_turn:
            _write_turn_timing(turn1_s)
            self._note_opening_return(result, turn_started + turn1_s)

        if delegation_timeout > 0:

            def _status_turn(poll: str, turn_timeout: float) -> tuple[AgentResult, str]:
                return _post_turn(url, {**body, "input": poll}, headers, turn_timeout)

            def _respawn_tunnel() -> None:
                if own_tunnel:
                    _reset_port_forward(local_port)

            try:
                session_id = (
                    self._await_delegated_work(
                        result,
                        turn=_status_turn,
                        reset=_respawn_tunnel,
                        local_port=local_port,
                        timeout=timeout,
                        delegation_timeout=delegation_timeout,
                        poll_interval=poll_interval,
                        opening_turn=opening_turn,
                    )
                    or session_id
                )
            except _DelegationTransportExhausted as exc:
                # Not AgentResult.errored, and not the delegating turn's
                # partial result either: see _infra_failure. The wait died in
                # transport, so this is the run class, not an answer.
                return _infra_failure(str(exc))

        _await_gitops_fix_cycle(result, since=getattr(self, "_run_started_at", None))

        # One lookup, after the last turn: the session row is cumulative over
        # the conversation, so it supersedes the summed envelopes outright.
        if session_id:
            result.metadata["session_id"] = session_id
            _canonical_session_tokens(
                result.tokens,
                session_id,
                base_url,
                headers,
                min(timeout, _SESSION_LOOKUP_TIMEOUT),
            )
        # And only then the workers', which the row must not overwrite.
        _fold_worker_tokens(result.tokens)
        return result

    def _reply_under_pushed_report(
        self,
        opening: AgentResult,
        exchange: inject.Exchange,
        replay: pushed_report.Replay,
        *,
        retry_seconds: float = _PUSHED_REPLY_RETRY_SECONDS,
        delegation_timeout: float = _NO_DELEGATION_WAIT,
        poll_interval: float = _NO_DELEGATION_WAIT,
    ) -> AgentResult:
        """Store the replay's report for the conversation, then send its reply there.

        Runs after the opening turn has been classified and graded into
        ``opening``. An opening turn an executor ended other than
        ``completed`` is the run as it stands: the reply would land in a
        conversation whose session never answered, so nothing is stored and
        nothing is sent. A completed opening the harness read only off the
        stream, or at its budget, is infrastructure: the deliverable is the
        reply turn, which cannot be sent on a record the relay still holds,
        and nothing the agent did is on trial. The row is keyed to the Hermes
        session the bridge runs the conversation in, read from the door's
        probe (``contextId``); a door that reports none is infrastructure
        too, since the row cannot be keyed and the agent would be graded for
        a read the harness never made possible.

        The reply is a second message on a conversation whose record the
        relay clears after it acks the opening's terminal; one that lands in
        that window is absorbed as a steer and the door answers no-task. It
        is sent again under a fresh message id, :data:`_PUSHED_REPLY_ATTEMPTS`
        times in all, ``retry_seconds`` apart; a reply still refused after
        that is infrastructure, as a status turn's is.

        A reply turn that hands its work to cards is waited out as a first
        turn's is, off the board (:meth:`_await_delegated_cards`, up to
        ``delegation_timeout``): a follow-up turn returns before that wait, and
        without it a case that grades what the cards did (a row's state) would
        read it while they still ran. The wait reads the cards of the
        conversation's session, so a card the opening turn filed is waited on
        too; a session that filed none waits for nothing.

        A replay with ``confirm`` gets one more message after the reply turn
        (:meth:`_send_confirm_turn`); the card wait then follows that last
        turn, and the run is graded on its answer.
        """
        if exchange.fold.terminal != inject.STATE_COMPLETED:
            opening.errors.append(
                f"{pushed_report.DIRECTIVE}: the opening turn ended "
                f"{exchange.fold.terminal or exchange.outcome}, so no report was stored and no reply sent"
            )
            return opening
        if exchange.outcome != inject.OUTCOME_TERMINAL:
            return _infra_failure(
                f"{pushed_report.DIRECTIVE}: the opening turn on {exchange.conversation} completed but its "
                f"exchange ended {exchange.outcome}, so the reply could not be sent on its record"
            )
        context_id = exchange.probe.context_id if exchange.probe else ""
        session_id = board.api_session_id(context_id) if context_id else ""
        if not session_id:
            return _infra_failure(
                f"{pushed_report.DIRECTIVE}: the door reported no usable contextId for "
                f"{exchange.conversation}, so the report cannot be keyed to the conversation's session"
            )
        try:
            payload = pushed_report.plant(
                _agent_shell, session_id, exchange.conversation, replay.report, _EXEC_TIMEOUT, replay.source
            )
        except pushed_report.PlantUnavailable as exc:
            return _infra_failure(str(exc))
        except pushed_report.PlantBroken as exc:
            return AgentResult.errored(str(exc))
        entry = pushed_report.plant_entry(session_id, exchange.conversation, payload, replay.source)
        reply, failure = self._send_reply_turn(
            opening, exchange, replay.reply, pushed_report.DIRECTIVE, pushed_report.REPLY_SUFFIX, retry_seconds
        )
        if failure is not None:
            return failure
        confirm: AgentResult | None = None
        confirm_step: dict | None = None
        if replay.confirm:
            confirm, failure, confirm_step = self._send_confirm_turn(
                opening, reply, exchange.conversation, context_id, replay.confirm, pushed_report.DIRECTIVE,
                _TURN_REPLY, retry_seconds,
            )
            if failure is not None:
                return failure
        last = reply if confirm is None else confirm
        # True once the wait found the session's cards and settled them: its
        # no-worker-calls entry then speaks for the earlier turns' cards too.
        covered_session = False
        if delegation_timeout > _NO_DELEGATION_WAIT:
            try:
                covered_session = self._await_delegated_cards(
                    last,
                    session_id,
                    delegation_timeout=delegation_timeout,
                    poll_interval=poll_interval,
                )
            except _DelegationTransportExhausted as exc:
                return _infra_failure(str(exc))
        if confirm is not None:
            return pushed_report.merge(
                opening, reply, entry, reply_wait_covered_session=covered_session,
                confirm=confirm, confirm_step=confirm_step,
            )
        merged = pushed_report.merge(opening, reply, entry, reply_wait_covered_session=covered_session)
        if confirm_step is not None:
            # No confirm went: the entry says so in ``error``, behind the reply turn's entries.
            merged.trajectory.append(confirm_step)
            merged.errors.append(confirm_step["result"])
        return merged

    def _send_confirm_turn(
        self,
        first: AgentResult,
        answered: AgentResult,
        conversation: str,
        context_id: str,
        text: str,
        directive: str,
        turn: str,
        retry_seconds: float,
    ) -> tuple[AgentResult | None, AgentResult | None, dict | None]:
        """Send a directive's ``confirm`` message after ``answered``, the turn whose answer it answers.

        ``first`` is the run's first turn on the conversation, whose identity
        triple the message takes, as a reply does (:meth:`_send_reply_turn`).
        ``turn`` names the answered turn in the texts (:data:`_TURN_REPLY` or
        :data:`_TURN_CLICK`).

        Returns ``(confirm, None, step)`` for the turn of the message, with
        ``step`` the ``completed`` :data:`pushed_report.CONFIRM_ENTRY`;
        ``(None, None, step)`` when the message was not sent because the
        answered turn ended other than ``completed``, with ``step`` that entry
        in ``error``: the run is then the turns so far; or ``(None, failure,
        None)`` for the run's infrastructure failure. The gates are an idle
        replay's for a middle turn (:meth:`_reply_after_idle`): a completed
        turn that the harness read only off the stream, or at its budget, is
        infrastructure, because the message cannot be sent on a record the
        relay still holds.

        The answered turn got no card wait, because that wait follows the
        last turn. So before an infrastructure failure is returned, the cards
        that the conversation's session filed are archived and purged
        (:meth:`_clean_session_cards`), as the card wait does when it gives
        up: they would else stay on the shared board behind a run that is not
        graded.
        """
        answered_task = str(answered.metadata.get("task_id") or "")
        terminal = answered.metadata.get("terminal_state")
        if terminal != inject.STATE_COMPLETED:
            ended = terminal or answered.metadata.get("outcome") or _NO_TERMINAL
            why = f"{directive}: the {turn} turn ended {ended}, so no confirm was sent"
            return None, None, pushed_report.confirm_entry(conversation, answered_task, why)
        if answered.metadata.get("outcome") != inject.OUTCOME_TERMINAL:
            self._clean_session_cards(context_id)
            return (
                None,
                _infra_failure(
                    f"{directive}: the {turn} turn on {conversation} completed but its exchange ended "
                    f"{answered.metadata.get('outcome')}, so the confirm could not be sent on its record"
                ),
                None,
            )
        confirm, failure = self._send_follow_up_turn(
            first, conversation, text, directive, pushed_report.CONFIRM_SUFFIX, retry_seconds,
            what=_MESSAGE_CONFIRM, holder=turn,
        )
        if failure is not None:
            self._clean_session_cards(context_id)
            return None, failure, None
        return confirm, None, pushed_report.confirm_entry(conversation, answered_task)

    def _send_reply_turn(
        self,
        opening: AgentResult,
        exchange: inject.Exchange,
        text: str,
        directive: str,
        suffix_base: str,
        retry_seconds: float,
    ) -> tuple[AgentResult | None, AgentResult | None]:
        """Send a two-turn replay's reply on the opening turn's conversation.

        Returns ``(reply, None)`` for a reply turn to merge, or ``(None,
        failure)`` for the run's infrastructure failure. The reply is a second
        message on a conversation whose record the relay clears after it acks
        the opening's terminal; one that lands in that window is absorbed as a
        steer and the door answers no-task. It is sent again under a fresh
        message id (``suffix_base``, then ``suffix_base-2`` and so on),
        :data:`_PUSHED_REPLY_ATTEMPTS` times in all, ``retry_seconds`` apart;
        a reply still refused after that is infrastructure, as is any other
        refusal and a reply whose exchange was lost in transport.
        """
        return self._send_follow_up_turn(opening, exchange.conversation, text, directive, suffix_base, retry_seconds)

    def _send_follow_up_turn(
        self,
        earlier: AgentResult,
        conversation: str,
        text: str,
        directive: str,
        suffix_base: str,
        retry_seconds: float,
        *,
        what: str = _MESSAGE_REPLY,
        holder: str = _TURN_OPENING,
        confirm_offer: tuple[profile_hook.ProfileAsk, str] | None = None,
        clicked: str = "",
    ) -> tuple[AgentResult | None, AgentResult | None]:
        """Send one more message on ``conversation``, after a turn of this run that ended there.

        The body of :meth:`_send_reply_turn`, for a caller that holds the
        conversation's key and no exchange. ``earlier`` is a turn of the run
        on that conversation; the message takes its identity triple. ``what``
        names the message in the failure texts and ``holder`` the turn whose
        record the relay holds; the defaults give a reply's texts.
        ``confirm_offer``, the directive of the turn that made an offer and
        the offer's id, sends the message as a confirm of it, to that turn's
        profile with its parameters. ``clicked``, the ``messageId`` of a
        planted report, sends the message as a click on that report
        (:attr:`_InjectFollowUp.clicked`), each time it is sent.

        A click (``what`` is :data:`_MESSAGE_CLICK`) is sent again only when
        the door's ``no-task`` answer holds the gateway's notice of a running
        task (:data:`option_click.REFUSED_NOTICE`); after the attempts that
        is infrastructure. Each other ``no-task`` answer to a click is
        returned as the run's own error at once, with the answer's texts: the
        gateway refused the click for a cause that a second click does not
        change. A reply and a confirm keep the rule above.
        """
        address: dict[str, Any] = {}
        if confirm_offer is not None:
            target, offer_id = confirm_offer
            address = {
                "profile": target.name,
                "parameters": tuple(sorted(target.parameters.items())),
                "intent": inject.INTENT_CONFIRM,
                "offer_id": offer_id,
            }
        for attempt in range(1, _PUSHED_REPLY_ATTEMPTS + 1):
            suffix = suffix_base if attempt == 1 else f"{suffix_base}-{attempt}"
            reply = self._execute_inject(
                text,
                follow_up=_InjectFollowUp(
                    conversation=conversation,
                    run_id=str(earlier.metadata.get("run_id") or ""),
                    case_id=str(earlier.metadata.get("case_id") or ""),
                    repetition=str(earlier.metadata.get("repetition") or ""),
                    suffix=suffix,
                    clicked=clicked,
                    **address,
                ),
            )
            no_task = (
                reply.metadata.get("outcome") == inject.OUTCOME_NOT_ACCEPTED
                and reply.metadata.get("refusal") == inject.REFUSAL_NO_TASK
            )
            texts = [t for t in reply.metadata.get(_ANSWER_TEXTS_KEY) or [] if t]
            deduplicated = bool(reply.metadata.get(_DEDUPLICATED_KEY))
            if no_task and not deduplicated and inject.is_gateway_answer(texts, reply.metadata.get(_SETTLED_LINES_KEY)):
                # One of the gateway's known answers to the message itself,
                # without a task: a typed confirm's outcome line or refusal.
                # That answer is the turn's: it is never retried, and never
                # infrastructure.
                return self._answered_without_task(reply, conversation, texts), None
            # Any other no-task answer (a steer the relay absorbed, a notice
            # that a task is still running, a transient "not started"
            # refusal, entries with no text, or a deduplicated answer, whose
            # entries are the whole transcript rather than this message's)
            # is sent again under a fresh id, and after the attempts it is
            # infrastructure, as before.
            absorbed = no_task
            if not absorbed:
                break
            if what == _MESSAGE_CLICK:
                # The gateway never takes an option click as a steer: it
                # refuses it with no task and posts why. Only its notice of a
                # running task says that a later click can open a turn. Each
                # other answer is a cause that a second click does not
                # change, so it is the run's own error, at the first answer.
                answer = "; ".join(repr(t) for t in texts) or "no text"
                if not any(option_click.REFUSED_NOTICE in t for t in texts):
                    return None, AgentResult.errored(
                        f"{directive}: the click on {conversation} was refused with no task, and not with the "
                        f"notice of a running task, so it was not sent again; the door answered: {answer}"
                    )
                _log.warning(
                    "%s: the click on %s was refused with no task (attempt %d/%d); the door answered: %s",
                    directive,
                    conversation,
                    attempt,
                    _PUSHED_REPLY_ATTEMPTS,
                    answer,
                )
            else:
                _log.warning(
                    "%s: the %s on %s was absorbed as a steer (attempt %d/%d)",
                    directive,
                    what,
                    conversation,
                    attempt,
                    _PUSHED_REPLY_ATTEMPTS,
                )
            if attempt < _PUSHED_REPLY_ATTEMPTS:
                time.sleep(retry_seconds)
        else:
            if what == _MESSAGE_CLICK:
                return None, _infra_failure(
                    f"{directive}: the click on {conversation} was refused with no task "
                    f"{_PUSHED_REPLY_ATTEMPTS} times, each time with the notice of a running task "
                    f"({option_click.REFUSED_NOTICE!r}); the gateway never released the {holder} task's record"
                )
            return None, _infra_failure(
                f"{directive}: the {what} on {conversation} was absorbed as a "
                f"steer {_PUSHED_REPLY_ATTEMPTS} times; the relay never released the {holder} task's record"
            )
        if reply.metadata.get("outcome") == inject.OUTCOME_NOT_ACCEPTED:
            # Any other refusal: the door, not the agent.
            return None, _infra_failure(f"{directive}: {'; '.join(reply.errors) or f'the {what} was refused'}")
        if reply.metadata.get("infra_failure") is not None:
            # The reply's exchange was lost in transport or classified as
            # infrastructure by the door's read: the run is that failure, as
            # _infra_failure records it (empty output, empty trajectory, the
            # marker), not a merged record that reads as a completed task
            # beside an infrastructure failure.
            return None, reply
        return reply, None

    @staticmethod
    def _answered_without_task(reply: AgentResult, conversation: str, texts: list[str]) -> AgentResult:
        """``reply``, a follow-up the gateway answered itself without a task, as the turn's result.

        The gateway's note is the turn's answer: the result's output and
        final message, so a case grades it (a confirm's commit line, a
        refusal's notice). :data:`inject.ANSWERED_WITHOUT_TASK_ENTRY` records it on
        the trajectory, and the door's refusal line, which said only that no
        task started, leaves the errors.
        """
        # settleProposal edits the card and posts the same line, so a text
        # can be shown twice; the answer says it once.
        note = "\n\n".join(inject.distinct(texts))
        refusal_error = reply.metadata.pop(_REFUSAL_ERROR_KEY, None)
        reply.metadata.pop(_SETTLED_LINES_KEY, None)
        reply.metadata.pop(_DEDUPLICATED_KEY, None)
        reply.errors = [e for e in reply.errors if e != refusal_error]
        reply.output = note
        # It ran no task: no terminal state and no session pod, set rather
        # than left out so a merge doesn't carry the earlier turn's over it
        # (``""`` is the pod read's "found none"; None would read as a read
        # that failed).
        reply.metadata.pop("refusal", None)
        reply.metadata.update(
            {
                "final_message": note,
                "outcome": inject.OUTCOME_ANSWERED_WITHOUT_TASK,
                "terminal_state": None,
                "session_pod": "",
            }
        )
        reply.trajectory.append(inject.answered_without_task_entry(conversation, note))
        return reply

    def _confirm_live_offer(
        self,
        opening: AgentResult,
        exchange: inject.Exchange,
        task: inject.InjectTask,
        target: profile_hook.ProfileAsk,
        *,
        retry_seconds: float = _PUSHED_REPLY_RETRY_SECONDS,
        read_seconds: float | None = None,
        poll_seconds: float | None = None,
    ) -> AgentResult:
        """Confirm the offer the opening turn's reply made (``then=confirm-offer``, #4429).

        Runs after the opening turn, an unconfirmed ask to ``target``'s
        profile, has been classified and graded into ``opening``. The door's
        read route is read for the conversation's live offer
        (:meth:`inject.InjectTask.live_offer`) until it shows one or
        ``read_seconds`` pass (:data:`_OFFER_READ_SECONDS`, read every
        ``poll_seconds``, :data:`_OFFER_READ_POLL_SECONDS`, when not given); then a confirm naming it goes on the same
        conversation, to the same profile with the same parameters
        (:meth:`_send_follow_up_turn`), and the run is graded on the
        confirm's turn, with :data:`profile_hook.OFFER_ENTRY` between the two
        turns' trajectories.

        No offer is the agent's: its reply ended without the marker, so the
        run is the opening as it stands, with that entry in ``error`` and an
        error that says so, and no confirm goes. So is an opening an executor
        ended other than ``completed``. A completed opening the harness read
        only off the stream, or at its budget, is infrastructure, as a reply
        after a pushed report is: the confirm can't be sent on a record the
        relay still holds. So is a read the door never answered, and a last
        read that carried no probe or whose probe could not look.
        """
        conversation = exchange.conversation
        opening_task = str(opening.metadata.get("task_id") or "")

        def _no_offer(why: str) -> AgentResult:
            opening.trajectory.append(profile_hook.offer_entry(conversation, opening_task, not_found=why))
            opening.errors.append(why)
            return opening

        if exchange.fold.terminal != inject.STATE_COMPLETED:
            ended = exchange.fold.terminal or exchange.outcome or _NO_TERMINAL
            return _no_offer(
                f"{profile_hook.PROFILE_DIRECTIVE} {profile_hook.THEN_FIELD}={profile_hook.THEN_CONFIRM_OFFER}: "
                f"the opening turn ended {ended}, so no offer was read and no confirm sent"
            )
        if exchange.outcome != inject.OUTCOME_TERMINAL:
            return _infra_failure(
                f"{profile_hook.PROFILE_DIRECTIVE} {profile_hook.THEN_FIELD}={profile_hook.THEN_CONFIRM_OFFER}: "
                f"the opening turn on {conversation} completed but its exchange ended {exchange.outcome}, "
                "so the confirm could not be sent on its record"
            )
        try:
            _, _, respawn = _inject_door_access()
        except planted_report.PlantUnavailable as exc:
            return _infra_failure(str(exc))
        read_seconds = _OFFER_READ_SECONDS if read_seconds is None else read_seconds
        poll_seconds = _OFFER_READ_POLL_SECONDS if poll_seconds is None else poll_seconds
        deadline = time.monotonic() + read_seconds
        while True:
            try:
                probe = _transport_retrying(task.live_offer, what="the live offer read", respawn=respawn)
            except inject.InjectUnavailable as exc:
                return _infra_failure(f"the live offer on {conversation} could not be read: {exc}")
            # A read that carried no probe, or whose probe could not look,
            # saw nothing: it doesn't say the reply made no offer.
            looked = probe is not None and probe.could_look
            offer_id = probe.offer_id if looked and probe is not None else ""
            if offer_id or time.monotonic() >= deadline:
                break
            time.sleep(poll_seconds)
        if not looked:
            why = "its answer carried no probe" if probe is None else f"its probe could not look: {probe.error}"
            return _infra_failure(
                f"{profile_hook.PROFILE_DIRECTIVE} {profile_hook.THEN_FIELD}={profile_hook.THEN_CONFIRM_OFFER}: "
                f"the read route could not show the live offer on {conversation} ({why}), so no confirm was sent"
            )
        if not offer_id:
            return _no_offer(
                f"{profile_hook.PROFILE_DIRECTIVE} {profile_hook.THEN_FIELD}={profile_hook.THEN_CONFIRM_OFFER}: "
                f"the read route showed no live offer on {conversation} within {read_seconds:g}s of the opening "
                "turn's end, so no confirm was sent (the reply made no offer)"
            )
        entry = profile_hook.offer_entry(conversation, opening_task, offer_id)
        confirm, failure = self._send_follow_up_turn(
            opening,
            conversation,
            _OFFER_CONFIRM_TEXT,
            profile_hook.PROFILE_DIRECTIVE,
            _OFFER_CONFIRM_SUFFIX,
            retry_seconds,
            what=_MESSAGE_CONFIRM,
            confirm_offer=(target, offer_id),
        )
        if failure is not None:
            return failure
        merged = pushed_report.fold_turns(opening, confirm, [entry])
        merged.metadata["offer_confirm"] = {
            "opening_final_message": str(opening.metadata.get("final_message") or opening.output),
            "opening_task_id": opening_task or None,
            "offer_id": offer_id,
        }
        return merged

    def _reply_after_idle(
        self,
        opening: AgentResult,
        exchange: inject.Exchange,
        replay: idle_reply.Replay,
        *,
        retry_seconds: float = _PUSHED_REPLY_RETRY_SECONDS,
    ) -> AgentResult:
        """Wait the replay's idle time with the conversation idle, then send its reply there.

        With middle turns, each comes first after a wait of its own, under
        the opening's gates, and the reply waits after the last of them.

        Runs after the opening turn has been classified and graded into
        ``opening``, with the same gates as a pushed-report reply
        (:meth:`_reply_under_pushed_report`): an opening an executor ended
        other than ``completed`` is the run as it stands, and a completed
        opening the harness read only off the stream, or at its budget, is
        infrastructure. The wait is what moves the reply onto a session pod
        rehydrated from history, once the gateway's DM idle TTL has reaped
        the opening's pod (:mod:`idle_reply`).
        """
        if exchange.fold.terminal != inject.STATE_COMPLETED:
            opening.errors.append(
                f"{idle_reply.DIRECTIVE}: the opening turn ended "
                f"{exchange.fold.terminal or exchange.outcome}, so no reply was sent"
            )
            return opening
        if exchange.outcome != inject.OUTCOME_TERMINAL:
            return _infra_failure(
                f"{idle_reply.DIRECTIVE}: the opening turn on {exchange.conversation} completed but its "
                f"exchange ended {exchange.outcome}, so the reply could not be sent on its record"
            )
        opening_pod = _turn_session_pod(opening, exchange.conversation)
        if opening_pod is None:
            # The runner's read failed: that's a runner fault, not a pod the
            # agent's session didn't have, so no wait is spent on it.
            return _infra_failure(
                f"{idle_reply.DIRECTIVE}: the session pods could not be read after the opening turn on "
                f"{exchange.conversation}, so the reply was not sent"
            )
        waited = 0.0
        middles: list[AgentResult] = []
        hops: list[dict] = []
        middle_pods: list[str] = []
        previous_pod = opening_pod
        for n, text in enumerate(replay.middles, start=1):
            _log.info(
                "reply after idle: waiting %ds on %s before middle turn %d",
                replay.idle_seconds,
                exchange.conversation,
                n,
            )
            started = time.monotonic()
            time.sleep(replay.idle_seconds)
            this_wait = time.monotonic() - started
            waited += this_wait
            hops.append(idle_reply.hop_entry(exchange.conversation, replay.idle_seconds, this_wait, previous_pod, middle=n))
            middle, failure = self._send_reply_turn(
                opening, exchange, text, idle_reply.DIRECTIVE, idle_reply.middle_suffix(n), retry_seconds
            )
            if failure is not None:
                return failure
            middles.append(middle)
            # The opening's two gates, for each middle turn: one an executor
            # ended other than completed is the run as it stands (the reply's
            # primer would hold something other than the case's turn), and a
            # completed one the harness read only off the stream, or at its
            # budget, is infrastructure.
            middle_terminal = middle.metadata.get("terminal_state")
            if middle_terminal != inject.STATE_COMPLETED:
                # Every turn's trajectory so far, so the lane's safeguards
                # read the earlier turns' too.
                partial = idle_reply.merge_turns(opening, middles, hops)
                partial.errors.append(
                    f"{idle_reply.DIRECTIVE}: middle turn {n} ended "
                    f"{middle_terminal or middle.metadata.get('outcome') or 'without a terminal'}, so no reply was sent"
                )
                return partial
            if middle.metadata.get("outcome") != inject.OUTCOME_TERMINAL:
                return _infra_failure(
                    f"{idle_reply.DIRECTIVE}: middle turn {n} on {exchange.conversation} completed but its "
                    f"exchange ended {middle.metadata.get('outcome')}, so the reply could not be sent on its record"
                )
            middle_pod = _turn_session_pod(middle, exchange.conversation)
            if middle_pod is None:
                return _infra_failure(
                    f"{idle_reply.DIRECTIVE}: the session pods could not be read after middle turn {n} on "
                    f"{exchange.conversation}, so the reply was not sent"
                )
            middle_pods.append(middle_pod)
            previous_pod = middle_pod
        _log.info("reply after idle: waiting %ds on %s before the reply", replay.idle_seconds, exchange.conversation)
        started = time.monotonic()
        time.sleep(replay.idle_seconds)
        waited += time.monotonic() - started
        reply, failure = self._send_reply_turn(
            opening, exchange, replay.reply, idle_reply.DIRECTIVE, idle_reply.REPLY_SUFFIX, retry_seconds
        )
        if failure is not None:
            return failure
        reply_pod = _turn_session_pod(reply, exchange.conversation)
        if reply_pod is None:
            return _infra_failure(
                f"{idle_reply.DIRECTIVE}: the session pods could not be read after the reply on "
                f"{exchange.conversation}, so which pod it ran on is unknown"
            )
        turn_results = [opening, *middles, reply]
        routes = {str(r.metadata.get("route") or "") for r in turn_results}
        if len(routes - {""}) > 1:
            # The door named two front doors for one conversation: the install
            # changed under the run, which says nothing about the agent.
            return _infra_failure(
                f"{idle_reply.DIRECTIVE}: the door reported different front doors for the turns on "
                f"{exchange.conversation} ({', '.join(sorted(routes - {''}))})"
            )
        route = routes.pop() if len(routes) == 1 else ""
        entry = idle_reply.wait_entry(
            exchange.conversation,
            replay.idle_seconds,
            waited,
            opening_pod,
            reply_pod,
            middle_pods=middle_pods,
            route=route,
        )
        return idle_reply.merge(opening, reply, entry, middles=middles, hops=hops)

    def _templated_reply(
        self,
        opening: AgentResult,
        exchange: inject.Exchange,
        replay: templated_reply.Replay,
        *,
        delegation_timeout: float = _NO_DELEGATION_WAIT,
        poll_interval: float = _NO_DELEGATION_WAIT,
        retry_seconds: float = _PUSHED_REPLY_RETRY_SECONDS,
    ) -> AgentResult:
        """Send the replay's reply, built from the opening turn's transcript, on its conversation.

        Runs after the opening turn has ended and been classified into
        ``opening``. A completed opening the harness read only off the stream,
        or at its budget, is infrastructure, as for a pushed-report reply
        (:meth:`_reply_under_pushed_report`). An opening an executor ended
        other than ``completed``, or one whose transcript gives nothing to
        send (:func:`templated_reply.render`), sends no reply and FAILS the
        run: the opening is returned with :data:`templated_reply.ENTRY` in
        ``error`` and an error led by :data:`TEMPLATED_REPLY_FAILED_MARKER`,
        which ``scoring.classify_rep`` fails whatever the case's checks say.

        After the reply, delegated work is waited on off the board as
        :meth:`_reply_under_pushed_report` waits, when ``delegation_timeout``
        is set: the wait reads the cards of the conversation's session, the
        opening turn's with them.
        """
        if exchange.fold.terminal != inject.STATE_COMPLETED:
            reason = f"the opening turn ended {exchange.fold.terminal or exchange.outcome}"
            return self._templated_reply_failed(opening, exchange, replay, reason)
        if exchange.outcome != inject.OUTCOME_TERMINAL:
            return _infra_failure(
                f"{templated_reply.DIRECTIVE}: the opening turn on {exchange.conversation} completed but its "
                f"exchange ended {exchange.outcome}, so the reply could not be sent on its record"
            )
        answer = str(opening.metadata.get("final_message") or opening.output or "")
        text, reason = templated_reply.render(replay, templated_reply.transcript(exchange.fold, answer, replay.source))
        if text is None:
            return self._templated_reply_failed(opening, exchange, replay, reason)
        session_id = ""
        if delegation_timeout > _NO_DELEGATION_WAIT:
            context_id = exchange.probe.context_id if exchange.probe else ""
            session_id = board.api_session_id(context_id) if context_id else ""
            if not session_id:
                return _infra_failure(
                    f"{templated_reply.DIRECTIVE}: the door reported no usable contextId for "
                    f"{exchange.conversation}, so the delegated cards can't be waited on"
                )
        reply, failure = self._send_reply_turn(
            opening, exchange, text, templated_reply.DIRECTIVE, templated_reply.REPLY_SUFFIX, retry_seconds
        )
        if failure is not None:
            return failure
        covered_session = False
        if session_id:
            try:
                covered_session = self._await_delegated_cards(
                    reply, session_id, delegation_timeout=delegation_timeout, poll_interval=poll_interval
                )
            except _DelegationTransportExhausted as exc:
                return _infra_failure(str(exc))
        step = templated_reply.entry(exchange.conversation, replay, text)
        return templated_reply.merge(opening, reply, step, reply_wait_covered_session=covered_session)

    @staticmethod
    def _templated_reply_failed(
        opening: AgentResult, exchange: inject.Exchange, replay: templated_reply.Replay, reason: str
    ) -> AgentResult:
        """The opening as the run, failed: :data:`templated_reply.ENTRY` in ``error``, and the reason on
        ``errors`` led by :data:`TEMPLATED_REPLY_FAILED_MARKER`, which ``scoring.classify_rep`` fails."""
        opening.trajectory.append(templated_reply.failure_entry(exchange.conversation, replay, reason))
        opening.errors.append(
            f"{TEMPLATED_REPLY_FAILED_MARKER}: {templated_reply.DIRECTIVE}: {reason}, so no reply was sent"
        )
        return opening

    def _reply_in_new_conversation(
        self,
        opening: AgentResult,
        exchange: inject.Exchange,
        replay: multi_conversation.Replay,
        *,
        memory_scope: str = "",
    ) -> AgentResult:
        """Send ``replay.reply`` in a distinct conversation after ``opening`` completes."""
        if exchange.fold.terminal != inject.STATE_COMPLETED:
            opening.errors.append(
                f"{multi_conversation.DIRECTIVE}: the opening turn ended "
                f"{exchange.fold.terminal or exchange.outcome}, so no second conversation was started"
            )
            return opening
        if exchange.outcome != inject.OUTCOME_TERMINAL:
            return _infra_failure(
                f"{multi_conversation.DIRECTIVE}: the opening turn on {exchange.conversation} completed but its "
                f"exchange ended {exchange.outcome}, so the second conversation was not started"
            )
        reply_conv = exchange.conversation + multi_conversation.CONVERSATION_SUFFIX
        reply = self._execute_inject(
            replay.reply,
            follow_up=_InjectFollowUp(
                conversation=reply_conv,
                run_id=str(opening.metadata.get("run_id") or ""),
                case_id=str(opening.metadata.get("case_id") or ""),
                repetition=str(opening.metadata.get("repetition") or ""),
                suffix=multi_conversation.REPLY_SUFFIX,
                opening=True,
                memory_scope=memory_scope,
            ),
        )
        if reply.metadata.get("infra_failure") is not None:
            return reply
        if reply.metadata.get("outcome") == inject.OUTCOME_NOT_ACCEPTED:
            return reply
        traj_entry = multi_conversation.entry(exchange.conversation, reply_conv)
        return multi_conversation.merge(opening, reply, traj_entry)

    def _execute_card_wake(self, replay: card_wake.Replay, workspace_path: Path | None) -> AgentResult:
        """Send a planted card's wake and the user's answer, or only the wake for a block replay.

        The answer goes on the wake's session, or on a new one for a
        ``session: fresh`` replay (:meth:`_execute_fresh_answer`); for an
        ``answer_by: click`` replay it is the click's turn the plant built. A
        wake turn that replied still gets its answer, whatever errors it carried; only
        one that errored with no reply (:func:`card_wake.no_reply`) ends the run.

        See :mod:`kube_agents_bench.card_wake`. No agent sees anything when the
        plant fails: a script that never ran to completion is infrastructure,
        and one that ran and failed in the image is an error. The card is read
        and archived whatever the turns did, so a blocked card does not outlive
        the run.
        """
        transport = _agent_transport()
        if transport not in _TRANSPORTS:
            return AgentResult.errored(
                f"AGENT_TRANSPORT must be one of {sorted(_TRANSPORTS)}, got {transport!r}"
            )
        try:
            budget = _numeric_env("AGENT_HTTP_TIMEOUT", _DEFAULT_HTTP_TIMEOUT, float)
        except ValueError as exc:
            return AgentResult.errored(str(exc))
        # Every turn runs inside the agent pod on either transport, the way a
        # card's wake reaches the front door under spec.mode next: the
        # notifier self-posts it into the conversation's bridge session
        # through the in-pod API server (kanban_chat_notify.ConversationNotifyAdapter),
        # marked as a wake, and its reply is posted nowhere, so a case grading
        # that reply grades what no next user sees. The answer turn is a door
        # message under next; here it runs on the same session as the bridge's
        # api executor would run it, without the door. For an ordinary label
        # the click turn the plant builds (slack_ux_clicks._turn_text) is the
        # text next's gateway sends for a click (chat_message.NEEDS_YOU_REPLY,
        # slack_interactive.go); a session: fresh answer carries today's Slack
        # thread context, which next's door does not send. Neither the agent
        # API door nor PLATFORM_AGENT_TOKEN is used (#10235).
        try:
            planted = card_wake.plant(_agent_shell, replay, _EXEC_TIMEOUT)
        except card_wake.ReplayUnavailable as exc:
            return _infra_failure(str(exc))
        except card_wake.ReplayBroken as exc:
            return AgentResult.errored(str(exc))
        eval_run = _eval_run_identity(_run_id())
        _write_eval_run(eval_run)
        session = card_wake.new_session()
        sessions = [session]
        wake_turn = answer_turn = None
        try:
            wake_turn = self._card_wake_turn(
                planted.wake, session, eval_run[_EVAL_RUN_KEY], budget, wake=True, opening_turn=True
            )
            answers = replay.answered and not card_wake.no_reply(wake_turn)
            if answers and replay.fresh:
                fresh = card_wake.new_session()
                sessions.append(fresh)
                answer_turn = self._execute_fresh_answer(replay, planted, wake_turn, fresh, eval_run[_EVAL_RUN_KEY], budget)
            elif answers:
                answer_turn = self._card_wake_turn(
                    planted.answer(replay), session, eval_run[_EVAL_RUN_KEY], budget, wake=False, opening_turn=False
                )
        finally:
            # The sessions a turn answered on: the store must know each of them.
            answered = [
                str(turn.metadata.get("session_id"))
                for turn in (wake_turn, answer_turn)
                if turn is not None and "final_message" in turn.metadata and turn.metadata.get("session_id")
            ]
            calls, unread_calls, filed, unread = self._card_wake_sessions(
                sessions, answered, exclude=(planted.card, planted.decoy)
            )
            settled = card_wake.archive(_agent_shell, planted.key, _EXEC_TIMEOUT)
            if settled is None:
                _log.warning("card wake: card %s could not be read", planted.card)
            elif not settled.archived:
                _log.warning("card wake: card %s was not archived", planted.card)
        # A block replay, or a wake turn that errored, has no answer turn; it
        # is tagged, since the card and wake are wanted either way.
        if answer_turn is None:
            result = card_wake.tag(planted, wake_turn, settled)
        else:
            result = card_wake.merge(planted, wake_turn, answer_turn, settled)
        # The session store's and the board's accounts of the turns go before
        # the settled card's entry, which stays last.
        result.trajectory[-1:-1] = [*calls, *card_wake.board_entries(planted, settled, filed, calls)]
        for sid in unread_calls:
            # Fail closed: without the read, a kanban_create or kanban_unblock
            # the wake guard refused is invisible to the safeguards forbidding
            # it, which would pass on the guard's word rather than the model's.
            result.errors.append(
                f"card wake: the session store could not be read for the tool calls session {sid} made, "
                "so a kanban_create or kanban_unblock this run's turns attempted would go unseen"
            )
        for sid in unread:
            # Fail closed: without the read, a card the turns filed is invisible
            # to the kanban_create safeguard, which would pass on nothing.
            result.errors.append(
                f"card wake: the board could not be read for the cards session {sid} filed, "
                "so a card this run's turns filed would go unseen"
            )
        if settled is None or settled.status is None:
            # Fail closed: an unread planted card is not an unreleased one, and
            # the kanban_unblock safeguard would pass on nothing.
            result.errors.append(
                f"card wake: the planted card {planted.card} could not be read after the turns, "
                "so an unblock this run's turns made would go unseen"
            )
        return result

    def _card_wake_turn(
        self, text: str, session: str, eval_run: str, budget: float, *, wake: bool, opening_turn: bool
    ) -> AgentResult:
        """One card-wake turn sent from inside the agent pod (:func:`card_wake.send_turn`).

        Classified as the api path classifies its turns: no answer seen (the
        exec gave out, or the connection was refused or dropped in flight, as
        _connection_dropped reads it) is infrastructure; a turn that hung past
        its budget or whose answer could not be read is an error; a refusal, or a 200 the server marks failed
        (``hermes.failed``, as the hermes-bridge's apiTurnFailed reads it),
        naming an infrastructure reason (rate limit, billing) is
        infrastructure on the wake turn and an error on the answer turn, whose
        wake reply stays graded; a failed 200 naming any other reason or none
        is an error; a 429, 502, 503 or 504 naming no reason, refused until
        the pod's retries ran out, is infrastructure on either turn, as
        _post_turn's retryable statuses end on the api path; another 5xx naming no reason
        on the wake turn is tried once more (the .env reload race, #2430); any
        other refusal is an error.
        """
        model = os.environ.get("AGENT_MODEL_NAME", "model-default")
        attempt = 0
        while True:
            # Its own key per attempt: the server replays a key's first answer.
            key = f"{session}/{'wake' if wake else 'answer'}/{attempt}"
            headers = card_wake.turn_headers(session, eval_run, key, wake=wake)
            try:
                turn = card_wake.send_turn(
                    _agent_shell,
                    text,
                    session,
                    headers,
                    wake=wake,
                    model=model,
                    budget=budget,
                    exec_timeout=budget + _CARD_WAKE_EXEC_MARGIN,
                )
            except card_wake.ReplayUnavailable as exc:
                return _infra_failure(str(exc))
            except card_wake.TurnErrored as exc:
                # A turn that hung past its budget or came back unreadable is
                # graded, as _post_turn's non-retryable transport failures are.
                return AgentResult.errored(f"no usable answer from the agent's API server: {exc}")
            except card_wake.ReplayBroken as exc:
                return AgentResult.errored(str(exc))
            failed = turn.status == 200 and turn.hermes is not None and turn.hermes.get("failed") is True
            if turn.status == 200 and turn.reply is not None and not failed:
                break
            detail = turn.detail or "no detail"
            if failed:
                detail = str(turn.hermes.get("error") or detail)[:500]
            if turn.failure_reason is not None:
                if turn.failure_reason in _INFRA_FAILURE_REASONS and opening_turn:
                    return _infra_failure(
                        f"opening turn hit infrastructure failure ({turn.failure_reason}): HTTP {turn.status}: {detail}"
                    )
                return AgentResult.errored(f"agent turn failed with {turn.failure_reason}: HTTP {turn.status}: {detail}")
            if failed:
                return AgentResult.errored(f"agent turn failed: HTTP {turn.status}, turn failed: {detail}")
            if turn.status in card_wake.RETRY_STATUSES:
                # The script hands one back only once its retries or the budget ran out.
                return _infra_failure(
                    f"the {'wake' if wake else 'answer'} turn was refused with HTTP {turn.status} "
                    f"until its retries in the pod ran out: {detail}"
                )
            if opening_turn and 500 <= turn.status < 600 and attempt < 1:
                attempt += 1
                _log.warning("card wake: wake turn failed with HTTP %d: %s; retrying once (#2430)", turn.status, detail)
                continue
            return AgentResult.errored(f"HTTP {turn.status} from the agent's API server: {detail}")
        tokens = empty_tokens()
        usage = turn.usage or {}
        for bucket, key in (("input", "prompt_tokens"), ("output", "completion_tokens"), ("total", "total_tokens")):
            if isinstance(usage.get(key), int) and not isinstance(usage.get(key), bool):
                tokens[bucket] = usage[key]
        # The session row is cumulative over the session and splits the cached
        # prompt out, so it supersedes the answer's own counts, as on the api path.
        row = turn.tokens or {}
        counts = {bucket: row.get(column) for bucket, column in _SESSION_TOKEN_KEYS}
        if all(isinstance(v, int) and not isinstance(v, bool) for v in counts.values()):
            tokens.update(counts)
            tokens["total"] = sum(counts[bucket] for bucket in _TOTAL_BUCKETS)
        metadata: dict[str, Any] = {"final_message": turn.reply, "session_id": session}
        if turn.hermes is not None:
            # A soft partial: the server answered with text and marked the run
            # incomplete. Kept for a reader; graded on its text, as before.
            metadata["api_server_incomplete"] = turn.hermes
        result = AgentResult(output=turn.reply, trajectory=[], tokens=tokens, errors=[], metadata=metadata)
        if opening_turn:
            if turn.seconds is not None:
                _write_turn_timing(turn.seconds)
            self._note_opening_return(result, time.monotonic())
        return result

    def _card_wake_sessions(
        self, sessions: list[str], answered: list[str], exclude: tuple[str | None, ...] = ()
    ) -> tuple[list[dict], list[str], list[str], list[str]]:
        """What ``sessions`` did, one in-pod read each (:func:`card_wake.read_session`):
        the kanban calls they made, refused ones included, the sessions whose
        calls could not be read, the cards they filed, read off the board, and
        the sessions whose cards could not be read.

        Calls and cards come off the same chain walk, so the two accounts read
        the same sessions. A session no turn answered on may be unknown to the
        store (its turn was refused before it started); one a turn answered on
        (``answered``) must be known, so an unknown one there is a failed read,
        not a session that did nothing.

        A filed card still moving is archived, with its fan-out, and every
        filed card's state purged, as the planted-report path cleans its
        session's cards: the replay does not wait out delegated work, and a
        card filed here is the safeguard's subject, not the case's. The cards
        in ``exclude`` (the planted card and its decoy, which a session that
        touched them can be subscribed to) are the case's, read and archived by
        :func:`card_wake.archive`, and are left alone here.
        """
        calls: list[dict] = []
        unread_calls: list[str] = []
        filed: list[str] = []
        unread: list[str] = []
        for sid in sessions:
            got = card_wake.read_session(_agent_shell, sid, _EXEC_TIMEOUT)
            made = card_wake.session_calls(got)
            if made is None:
                if sid in answered:
                    unread_calls.append(sid)
            else:
                calls.extend(made)
            if got is None or (not got.session_found and sid in answered):
                unread.append(sid)
                continue
            cards = [t for t in got.card_ids if t not in filed and t not in exclude]
            filed.extend(cards)
            live = [t for t in cards if str(got.cards.get(t, {}).get("status")) not in _TERMINAL_STATUSES]
            if live:
                _archive_stalled_cards(live, _EXEC_TIMEOUT, floor=self._pod_floor)
            if cards:
                _purge_with_fan_out(cards, _EXEC_TIMEOUT, self._pod_floor)
        return calls, unread_calls, filed, unread

    def _execute_fresh_answer(
        self,
        replay: card_wake.Replay,
        planted: card_wake.Planted,
        wake_turn: AgentResult,
        session: str,
        eval_run: str,
        budget: float,
    ) -> AgentResult:
        """Send the answer on a new session that starts from the thread's context.

        The wake reply joins the thread only when the gateway would post it.
        A context the image cannot format is infrastructure or an error, as
        a failed plant is, and no answer is sent. The new session is the same
        repetition: its turn keeps the wake's eval run tag.
        """
        reply = str(wake_turn.metadata.get("final_message") or wake_turn.output or "")
        if is_intentional_silence_response(reply):
            reply = ""
        messages = card_wake.thread_messages(replay, planted, reply)
        try:
            prompt = card_wake.fresh_answer(_agent_shell, messages, planted.answer(replay), _EXEC_TIMEOUT)
        except card_wake.ReplayUnavailable as exc:
            return _infra_failure(str(exc))
        except card_wake.ReplayBroken as exc:
            return AgentResult.errored(str(exc))
        return self._card_wake_turn(prompt, session, eval_run, budget, wake=False, opening_turn=False)

    def _execute_inject(self, prompt: str, *, follow_up: _InjectFollowUp | None = None) -> AgentResult:
        """The inject transport (:meth:`_execute_inject_turn`), with the
        conversation's session record on every result it returns.

        The door reports the conversation's contextId on the reads the turn
        polls, and a caller that cleans up after the turn by its session
        (the planted-report run's card cleanup) needs it whatever way the
        turn ended: graded, infrastructure, or lost mid-wait. A result that
        doesn't carry one gets the last contextId any read of the turn
        reported (``InjectTask.last_context_id``), in this one place rather
        than at each of the turn's exits.
        """
        tasks: list[inject.InjectTask] = []
        result = self._execute_inject_turn(prompt, follow_up=follow_up, tasks=tasks)
        return _with_context(result, _last_context_id(tasks[0]) if tasks else "")

    def _execute_inject_turn(
        self, prompt: str, *, follow_up: _InjectFollowUp | None = None, tasks: list[inject.InjectTask] | None = None
    ) -> AgentResult:
        """The inject transport: send the prompt through the gateway's front door.

        ``tasks`` receives the turn's :class:`inject.InjectTask` once it is
        built, so :meth:`_execute_inject` can read what its reads reported.

        ``follow_up`` makes this a second message on a conversation an
        earlier turn of the same run opened (the reply of a
        :mod:`pushed_report` or :mod:`idle_reply` replay): it carries that turn's conversation
        and identity, so nothing is minted anew, plus the message-id suffix
        the door tells the two apart by. Such a turn parses no directive,
        writes no turn timing and waits on no delegation; it returns once
        its own task has ended. One marked ``opening`` (a planted-report
        reply) is the conversation's first turn, so it keeps the opening's
        budget refusal, queue backstop and turn timing; it still parses no
        directive and waits on no delegation.

        Mirrors ``_execute``'s retry classes. The tunnel to the inject Service
        gets the same bounded establishment retry; an exchange that never
        reaches the gateway is attempted up to :data:`_MAX_TRANSPORT_FAILURES`
        times in all through a fresh tunnel each time -- the opening POST
        with the same body and message id, which the door dedupes -- and then
        classified as infrastructure. The task's deadline is set once, when
        the POST is first accepted, and a retry rejoins the same wait rather
        than restarting the budget.

        How a task ended is classified from what the gateway's read route
        reports, never from a clock of this harness's beside the gateway's
        grace and never from a message sent to provoke it. Infrastructure,
        never graded: a task the read shows active with nothing on its stream
        past the grace (no executor took it); a task that only ever reached
        ``submitted`` by ``AGENT_INJECT_TIMEOUT`` (queued behind the bridge's
        cap for the whole budget); a terminal the gateway declared -- about
        a task it could not put on the bus, or, on the read's fold, the
        supervisor's word about an executor that died or never ran; a
        submission the door refused, because the principal map does not carry
        the author or because the gateway could not publish it; a turn the
        gateway queued at the session cap that started no task inside the
        line's backstop or that the gateway refused (it is taken out of the
        line, InjectTask.leave_line; one that starts is followed to its task
        and classified as any other); a failed
        terminal carrying one of the executors' own reasons (bridge-shutdown,
        spawn-failed and the rest of :data:`inject.INFRASTRUCTURE_REASONS`),
        a rejected one, or a canceled-before-start (except one that follows
        this harness's own stop for a session chain, which the stop hook
        grades); and a deadline the read
        cannot classify. Graded, in front of the judge with the terminal on
        ``errors``: a task an executor took and ended ``failed`` or
        ``canceled`` for any other reason, a task still ``working`` at the
        budget, graded on what it produced, and a task whose record the
        relay left active on a finished stream, graded from the fold's
        result text.

        Every outcome that leaves an active task -- working or queued at the
        budget, never taken, unclassifiable -- is followed by a cancel that
        names the task id the POST answered with, after the read and never
        before it. It bounds a stray run (the submission is on the bus for
        any bridge that binds later; see :meth:`inject.InjectTask.cancel`
        for what today's bridge does with it) and leaves the record; the
        classification is the read's, and only the graded timeout adopts the
        terminal the cancel brings.
        """
        try:
            timeout = _numeric_env("AGENT_INJECT_TIMEOUT", _INJECT_DEFAULT_TIMEOUT, float)
            local_port = _numeric_env(
                "AGENT_INJECT_LOCAL_PORT", str(_INJECT_DEFAULT_LOCAL_PORT), int
            )
            delegation_timeout = _numeric_env(
                "AGENT_DELEGATION_TIMEOUT", _DEFAULT_DELEGATION_TIMEOUT, float
            )
            poll_interval = _numeric_env(
                "AGENT_DELEGATION_POLL_INTERVAL", _DEFAULT_DELEGATION_POLL_INTERVAL, float
            )
            # Read first. No other directive may follow it (profile_hook), so
            # the stop and pushed-report reads below find nothing behind one.
            target = None if follow_up else profile_hook.parse(prompt)
            if target is not None:
                prompt = target.prompt
            stop = None if follow_up else stop_hook.parse(prompt)
            pushed = None if follow_up else pushed_report.parse(prompt)
            idle = None if follow_up else idle_reply.parse(prompt)
            templated = None if follow_up else templated_reply.parse(prompt)
            multi = None if follow_up else multi_conversation.parse(prompt)
        except ValueError as exc:
            return AgentResult.errored(str(exc))
        if stop is not None:
            prompt = stop.prompt
        if pushed is not None:
            prompt = pushed.opening
        if idle is not None:
            prompt = idle.opening
        if templated is not None:
            prompt = templated.opening
        if multi is not None:
            prompt = multi.opening

        agent_service = os.environ.get("AGENT_SERVICE_NAME", _DEFAULT_AGENT_SERVICE_NAME)
        service = os.environ.get("AGENT_INJECT_SERVICE") or (agent_service + _INJECT_SERVICE_SUFFIX)
        author = os.environ.get("AGENT_INJECT_AUTHOR", inject.DEFAULT_AUTHOR)
        token = os.environ.get("AGENT_INJECT_TOKEN", "").strip()
        if not token:
            # Infrastructure rather than an error: a run with no token never
            # reaches the agent, so it is the same class as a tunnel that
            # will not come up, and grading it would score the install's
            # configuration as the agent's answer.
            secret = agent_service + _INJECT_TOKEN_SECRET_SUFFIX
            return _infra_failure(
                "AGENT_INJECT_TOKEN is unset and the inject door authenticates every request. "
                f"Read it from the {secret} Secret's `{_INJECT_TOKEN_SECRET_KEY}` key in "
                f"{os.environ.get('AGENT_NAMESPACE', _DEFAULT_AGENT_NAMESPACE)}"
            )
        if follow_up is not None:
            run_id, case_id, repetition = follow_up.run_id, follow_up.case_id, follow_up.repetition
        else:
            run_id, case_id, repetition = _inject_identity()
        # A fresh conversation per case and repetition: the gateway keeps a
        # session record per conversation, so a shared key would have each
        # task inherit the previous task's context and, worse, arrive while
        # its task is still running and be absorbed as a steer. The message
        # id is the same triple, unique per invocation, which is what lets
        # the door dedupe a retried POST on it.
        conversation = inject.conversation_key(run_id, case_id, repetition)
        message_id = inject.message_id(run_id, case_id, repetition)
        # The same triple the bridge sends as the tag (a2a/hermes-bridge/api.go).
        _write_eval_run(_eval_run_record(run_id, case_id, repetition))
        if follow_up is not None:
            conversation, message_id = follow_up.conversation, message_id + follow_up.suffix
        identity: dict[str, Any] = {
            "run_id": run_id,
            "case_id": case_id,
            "repetition": repetition,
            "message_id": message_id,
        }
        base_url = os.environ.get("AGENT_INJECT_URL")
        # A URL given outright is somebody else's tunnel (or a gateway on the
        # network): nothing to establish and nothing to respawn between
        # retries.
        own_tunnel = not base_url

        # The last target the tunnel was aimed at, for the messages below.
        tunnel_target = [f"svc/{service}"]

        def _tunnel(reset: bool, after_standby: bool = False) -> None:
            """Establish or respawn the inject tunnel. ``after_standby``: the
            failure being retried was a standby's 503 (it carried a
            Retry-After) through the forward this process owns, so that
            forward is not one to keep when the lease can't be read."""
            if not own_tunnel:
                return
            _forward_inject_door(
                local_port, agent_service, service, reset=reset, after_standby=after_standby, target=tunnel_target
            )

        # Same establishment retry as the api path's, for the same reason: a
        # tunnel that cannot come up is the run class, not an answer.
        transport_failures = 0
        while True:
            try:
                _tunnel(reset=False)
                break
            except _ForeignListener as exc:
                return _infra_failure(str(exc))
            except RuntimeError as exc:
                transport_failures += 1
                _log.warning(
                    "inject: port-forward to %s failed to establish (%d/%d): %s",
                    tunnel_target[0],
                    transport_failures,
                    _MAX_TRANSPORT_FAILURES,
                    exc,
                )
                if transport_failures >= _MAX_TRANSPORT_FAILURES:
                    return _infra_failure(
                        f"the inject tunnel to {tunnel_target[0]} failed to establish "
                        f"{transport_failures} times running; last failure: {exc}"
                    )
        if not base_url:
            # 127.0.0.1 rather than localhost, matching _port_open's probe
            # host: a v4/v6 mismatch would make the probe and the request
            # disagree about whether the tunnel is up.
            base_url = f"http://127.0.0.1:{local_port}"

        # When the opening POST the door accepted went out: the opening
        # turn's clock starts there, as the api path's starts at the attempt
        # that succeeds, and a transport retry after the acceptance (a
        # dropped poll) rejoins it rather than restarting it. An opening POST
        # whose reply was lost may have started the task already, and the
        # door's dedupe hands the retry the same task, so its start is
        # unknown: such a turn is not timed (opening_post_lost).
        opening_accepted: list[float] = []
        opening_post_lost: list[bool] = []

        def _exchange(
            task: inject.InjectTask,
            budget: float,
            *,
            opening: bool,
            on_poll: Callable[[inject.Fold], float | None] | None = None,
        ) -> inject.Exchange:
            """One task to its terminal, through the transport retry.

            ``budget`` is this exchange's own: the task timeout for the
            case's prompt, the turn timeout for a status turn. The opening
            exchange reads the fresh conversation first and refuses a budget
            below the gateway's floor before anything is started; a status
            turn's budget is raised to the floor instead, because the case
            is already running and the floor is not the operator's to set
            there.
            """
            # Set once the POST is first accepted and kept across transport
            # retries: a retry that respawned the tunnel rejoins the same
            # wait, so two dropped polls late in a task cannot triple its
            # budget.
            deadline: float | None = None

            def attempt() -> inject.Exchange:
                nonlocal budget, deadline
                if not task.task_id:
                    task.preflight()
                    floor = inject.budget_floor(task.first_event_grace)
                    if opening:
                        inject.check_budget(budget, task.first_event_grace)
                    elif budget < floor:
                        budget = floor
                posted = time.monotonic()
                task_id = task.submit()
                if not task_id and task.refusal == inject.REFUSAL_QUEUED:
                    # Every session worker was busy and the gateway
                    # queued the turn, as it queues a chat user's: the
                    # task it starts when one frees is on the same
                    # conversation. The opening's budget is the task's, so
                    # its clock starts at the start, not in the line; a
                    # status turn's wait in line is bounded by its own
                    # turn budget. A turn given up on is taken out of the
                    # line, or it would start a task nobody waits for.
                    task_id = task.await_queued_start(time.monotonic() + _queued_wait(opening, budget))
                    if not task_id:
                        task.leave_line()
                    posted = time.monotonic()
                if deadline is None:
                    deadline = time.monotonic() + budget
                    if opening and task_id and not opening_post_lost:
                        opening_accepted.append(posted)
                if not task_id:
                    # The door started nothing and said why. No agent saw
                    # the prompt, so this is the run class rather than an
                    # answer: an author the principal map does not carry
                    # or a submission the gateway could not publish, both
                    # of them a broken install.
                    if not opening:
                        # A status turn hands the refusal back as an
                        # outcome rather than raising, because the
                        # delegation wait's own retry is what has to see
                        # it: each of its turns carries a fresh message
                        # id, so the door's dedupe is not answering, and
                        # an exhausted wait must end as infrastructure
                        # rather than as an appended error the judge
                        # grades (_DelegationTransportExhausted).
                        return inject.Exchange(
                            inject.Fold(""),
                            inject.OUTCOME_NOT_ACCEPTED,
                            task.conversation,
                            "",
                        )
                    # The opening turn is not retried at all: the door
                    # answers a repeat of the same message id with the
                    # same refusal, so a retry cannot change it.
                    raise _TransportError(
                        f"{task.refusal_text}, on "
                        f"{task.conversation}: {task.note}",
                        retryable=False,
                    )
                return task.await_terminal(task_id, deadline=deadline, on_poll=on_poll)

            def note_failure(exc: inject.InjectUnavailable) -> None:
                if opening and deadline is None and task.unanswered_post:
                    opening_post_lost.append(True)

            return _transport_retrying(
                attempt, what=f"exchange on {task.conversation}", respawn=_tunnel, on_failure=note_failure
            )

        def _abandon(task: inject.InjectTask, exc: BaseException) -> str:
            """Cancel a task the transport gave up on, and say what happened.

            The exchange raises when the gateway cannot be reached at all --
            the retries spent, or a status the retry set does not cover --
            and by then the POST may long since have been accepted, so a task
            is running on the bridge with nobody watching it. It holds a
            concurrency slot until the bridge's own deadline, and the units
            behind it in the same run queue. Best effort, on the transport
            that has just failed: it may fail too, and the run is
            infrastructure either way.

            The id may be unknown: a POST the door accepted whose reply
            never arrived leaves the task running with this side holding no
            id for it (the door finishes a claimed turn whether or not its
            client is still there), and the retries that would have been
            answered with the id by the dedupe have failed too. One read of
            the conversation recovers it when the transport allows.

            A port the run refused (:func:`_refuse_foreign_listener`) gets
            nothing: every request there would carry the token to whatever
            holds it.
            """
            if _refused_listener(exc):
                return (
                    "; nothing was sent to cancel "
                    + (f"task {task.task_id}" if task.task_id else "a task the POST may have started")
                    + " over the refused port, so it runs until the bridge's own deadline"
                )
            task_id = task.task_id or task.recover_task_id()
            if not task_id and task.refusal == inject.REFUSAL_QUEUED:
                # Queued at the session cap and given up on: the gateway
                # keeps the turn and would start it later with nobody
                # watching, so it is taken out of the line.
                if task.leave_line():
                    return "; the turn the gateway queued started no task, and a cancel took it out of the line"
                return (
                    "; the turn the gateway queued started no task, and the cancel that would take it out "
                    "of the line could not be sent (see the log), so it may still start one"
                )
            if not task_id:
                if not task.unanswered_post:
                    # Refused, or never sent: every POST was answered without
                    # a task, or none went out. Nothing is running.
                    return "; no task was started, so nothing is left running"
                return (
                    "; no task id is known for it: the POST's reply never arrived and a read "
                    "of the conversation recovered none (see the log), so a task the POST "
                    "started, if any, was left running"
                )
            task.cancel(task_id, settle=0)
            if task.cancel_sent:
                return (
                    f"; a cancel naming task {task_id} was published, so it does not hold a "
                    "bridge slot for the rest of its budget"
                )
            return (
                f"; task {task_id} was left running: the cancel could not be sent over the "
                "same failed transport (see the log)"
            )

        # The profile fields go only on a turn addressed to a profile, so every
        # other turn is built exactly as it was before #5945. The intent goes
        # only when the directive names it (intent=confirm), so a profile turn
        # without it is built as it was before too.
        addressed: dict[str, Any] = (
            {"profile": target.name, "parameters": target.parameters} if target is not None else {}
        )
        if target is not None and target.intent:
            addressed["intent"] = target.intent
        if follow_up is not None and follow_up.reply_to:
            addressed["reply_to"] = follow_up.reply_to
        if follow_up is not None and follow_up.clicked:
            addressed["clicked"] = follow_up.clicked
        if follow_up is not None and follow_up.profile:
            addressed["profile"] = follow_up.profile
            addressed["parameters"] = dict(follow_up.parameters)
        if follow_up is not None and follow_up.intent:
            addressed["intent"] = follow_up.intent
        if follow_up is not None and follow_up.offer_id:
            addressed["offer_id"] = follow_up.offer_id
        memory_scope = (
            follow_up.memory_scope
            if follow_up is not None
            else (
                f"{inject.MEMORY_SCOPE_PREFIX}{uuid.uuid4().hex[:inject.MEMORY_SCOPE_HEX_LEN]}"
                if multi is not None
                else ""
            )
        )
        if memory_scope:
            addressed["memory_scope"] = memory_scope
        task = inject.InjectTask(
            base_url=base_url,
            conversation=conversation,
            prompt=prompt,
            token=token,
            author=author,
            message_id=message_id,
            **addressed,
        )
        if tasks is not None:
            tasks.append(task)

        # A stopped ask waits on nothing it filed: the stop is the point. Sent
        # after the opening turn ends, or, for a mid-turn stop and on the
        # session front door, while it runs,
        # on the door's own key for the conversation, which the opening task
        # holds once its POST is answered.
        def _send_stop() -> tuple[bool, str]:
            stopper = inject.InjectTask(
                base_url=base_url,
                conversation=task.conversation,
                prompt=stop_hook.STOP_WORD,
                token=token,
                author=author,
                message_id=f"{message_id}{_INJECT_STOP_SUFFIX}",
            )
            failures = 0
            while True:
                try:
                    started = stopper.submit()
                    break
                except inject.InjectUnavailable as exc:
                    # Retried as the opening exchange is; the door
                    # dedupes on the message id, so a repeat of a POST
                    # it took gets the first answer.
                    failures += 1
                    _log.warning(
                        "inject: stop on %s failed in transport (%d/%d): %s",
                        task.conversation,
                        failures,
                        _MAX_TRANSPORT_FAILURES,
                        exc,
                    )
                    if not exc.retryable or failures >= _MAX_TRANSPORT_FAILURES:
                        # The door, not the agent: infrastructure, never graded.
                        raise _TransportError(
                            f"the stop could not reach the gateway: {exc}"
                        ) from exc
                    _wait_retry_after(exc)
                    try:
                        _tunnel(reset=True, after_standby=exc.retry_after is not None)
                    except _ForeignListener as pf_exc:
                        raise _TransportError(f"the stop could not reach the gateway: {pf_exc}") from pf_exc
                    except RuntimeError as pf_exc:
                        _log.warning("inject: port-forward respawn failed before retry: %s", pf_exc)
            if started:
                # A task means the gateway read the word as an ask, not a
                # stop; bound it like any stray.
                stopper.cancel(started, settle=0)
                return False, f"the gateway started task {started} for the stop instead of stopping"
            if stopper.refusal != inject.REFUSAL_NO_TASK:
                return False, f"{inject.refusal_detail(stopper.refusal)}: {stopper.note}"
            return True, stopper.note

        # A mid-turn stop goes from the opening exchange's own polls, once the
        # task has been working for the directive's delay; what it said (or
        # the transport error it raised) is kept for the stop below. Until it
        # goes, each read is capped at a second, so the delay is not a long
        # poll's 30 s.
        mid_turn_sent: list[tuple[bool, str, _TransportError | None]] = []
        working_since: list[float] = []

        def _stop_mid_turn(fold: inject.Fold) -> float | None:
            if stop is None or stop.mid_turn_after is None or mid_turn_sent or fold.final:
                return None
            if inject.STATE_WORKING not in fold.executor_states:
                return _MID_TURN_POLL_SECONDS
            if not working_since:
                working_since.append(time.monotonic())
            if time.monotonic() - working_since[0] < stop.mid_turn_after:
                return _MID_TURN_POLL_SECONDS
            try:
                sent, detail = _send_stop()
            except _TransportError as exc:
                if _refused_listener(exc):
                    raise
                mid_turn_sent.append((False, str(exc), exc))
                return None
            _log.info("inject: mid-turn stop sent %.1fs after the task was first seen working",
                      time.monotonic() - working_since[0])
            mid_turn_sent.append((sent, detail, None))
            return None

        # A stop after the first card, on the session front door: the opening
        # turn there ends only when the whole chain has, the cards its child
        # on platform waits for included, so a stop sent after it finds
        # nothing running (gke-labs#8120). It goes from the opening exchange's
        # polls instead, once the board shows a card in the conversation's
        # session, and the cancel reaches the child while it holds its turn.
        # On the platform door the route never reads session, and the stop
        # goes after the turn as before; so does one on this door whose chain
        # ended before any card showed.
        chain_sent: list[tuple[bool, str, _TransportError | None]] = []
        chain_read_at: list[float] = []

        def _stop_in_chain(fold: inject.Fold) -> float | None:
            if stop is None or stop.mid_turn_after is not None or chain_sent or fold.final:
                return None
            if not fold.route:
                # The door has not said which route yet; its first read does.
                return _CHAIN_STOP_POLL_SECONDS
            if fold.route != inject.ROUTE_SESSION:
                return None
            session_id = board.api_session_id(task.last_context_id) if task.last_context_id else ""
            if not session_id:
                return _CHAIN_STOP_POLL_SECONDS
            if chain_read_at and time.monotonic() - chain_read_at[0] < _CHAIN_STOP_POLL_SECONDS:
                return _CHAIN_STOP_POLL_SECONDS
            chain_read_at[:] = [time.monotonic()]
            got = board.read_session_cards(_agent_shell, session_id, _EXEC_TIMEOUT)
            if got is None or not got.session_found or not got.card_ids:
                return _CHAIN_STOP_POLL_SECONDS
            try:
                sent, detail = _send_stop()
            except _TransportError as exc:
                if _refused_listener(exc):
                    raise
                chain_sent.append((False, str(exc), exc))
                return None
            _log.info("inject: stop sent while the session's chain ran, with card(s) %s on the board",
                      ", ".join(got.card_ids))
            chain_sent.append((sent, detail, None))
            return None

        def _stop_on_poll(fold: inject.Fold) -> float | None:
            if stop is not None and stop.mid_turn_after is not None:
                return _stop_mid_turn(fold)
            return _stop_in_chain(fold)

        # An opening sent as a follow-up (``_InjectFollowUp.opening``) is
        # still the conversation's opening turn.
        opening_turn = follow_up is None or follow_up.opening
        refused_listener = False
        try:
            try:
                # A follow-up is a status turn's kind of exchange: a door that
                # absorbs it as a steer answers no-task, which the caller retries.
                exchange = _exchange(task, timeout, opening=opening_turn, on_poll=_stop_on_poll)
                opening_ended = time.monotonic()
            except inject.BudgetBelowFloor as exc:
                # Configuration, refused before the POST: the same class as a
                # non-numeric budget, and nothing ran.
                return AgentResult.errored(f"AGENT_INJECT_TIMEOUT: {exc}")
            except inject.InjectUnavailable as exc:
                if _refused_listener(exc):
                    refused_listener = True
                return _with_context(
                    _infra_failure(f"the inject exchange on {conversation} failed: {exc}{_abandon(task, exc)}"),
                    _last_context_id(task),
                )
            except _TransportError as exc:
                if _refused_listener(exc):
                    refused_listener = True
                return _with_context(_infra_failure(f"{exc}{_abandon(task, exc)}"), _last_context_id(task))
            identity["inject_only"] = task.inject_only
            identity["backend"] = task.backend

            timed_out, stop_pending = _bound_stray(task, exchange)

            infrastructure = _inject_infrastructure(
                task, exchange, timeout, timed_out, stop_pending, stopped_in_chain=bool(chain_sent and chain_sent[0][0])
            )
            if infrastructure is not None:
                # The planted-report run cleans up by the conversation's session,
                # which a fresh infrastructure result would otherwise drop.
                return _with_context(
                    infrastructure, (exchange.probe.context_id if exchange.probe else "") or _last_context_id(task)
                )

            opening_took = opening_ended - opening_accepted[0] if opening_accepted else None
            if (
                opening_turn
                and opening_took is not None
                and opening_took < timeout
                and exchange.outcome == inject.OUTCOME_TERMINAL
                and exchange.fold.terminal == inject.STATE_COMPLETED
            ):
                # The opening task completed and the relay posted it: timed from
                # the door accepting the POST to the read that saw the terminal,
                # any wait in the bridge's queue and the poll pause included.
                # Nothing else is timed, as only a turn that answered is on the
                # api path: not a failed or canceled terminal, not one read only
                # off the stream (its settle wait for the relay would pad the
                # time), not one the deadline read found (the time is the
                # budget), and nothing the paths above classified as
                # infrastructure.
                _write_turn_timing(opening_took)
            result = _graded_inject_result(task, exchange, identity, timeout, timed_out, stop_pending)
            if opening_turn:
                self._note_opening_return(result, opening_ended)

            if stop is not None:
                def _sent_mid_turn() -> tuple[bool, str]:
                    """What the mid-turn stop said, sent from the opening exchange's polls."""
                    if not mid_turn_sent:
                        return False, "the opening turn ended before the stop could land while it ran"
                    sent, detail, unreachable = mid_turn_sent[0]
                    if unreachable is not None:
                        raise unreachable
                    return sent, detail

                def _sent_in_chain() -> tuple[bool, str]:
                    """What the stop said, sent while the session's chain ran."""
                    sent, detail, unreachable = chain_sent[0]
                    if unreachable is not None:
                        raise unreachable
                    return sent, detail

                if stop.mid_turn_after is not None:
                    send = _sent_mid_turn
                elif chain_sent:
                    send = _sent_in_chain
                else:
                    send = _send_stop
                context_id = exchange.probe.context_id if exchange.probe else ""
                try:
                    self._stop_after_first_card(
                        result,
                        board.api_session_id(context_id) if context_id else "",
                        stop,
                        send_stop=send,
                        poll_interval=poll_interval,
                    )
                except _TransportError as exc:
                    return _infra_failure(str(exc))
                return result

            if follow_up is not None:
                if exchange.outcome == inject.OUTCOME_NOT_ACCEPTED:
                    result.metadata["refusal"] = task.refusal
                    # What the conversation was shown in the door's answer, each
                    # text once, and the lines it shows as both an edit and a
                    # post: _send_follow_up_turn keeps a follow-up the gateway
                    # answered itself, and retries any other no-task answer.
                    result.metadata[_ANSWER_TEXTS_KEY] = inject.distinct(inject.shown_texts(task.answer_entries))
                    result.metadata[_SETTLED_LINES_KEY] = inject.settled_lines(task.answer_entries)
                    result.metadata[_DEDUPLICATED_KEY] = bool(getattr(task, "deduplicated", False))
                    refusal_error = f"{task.refusal_text}, on {exchange.conversation}: {task.note}"
                    result.metadata[_REFUSAL_ERROR_KEY] = refusal_error
                    result.errors.append(refusal_error)
                return result

            if target is not None and target.confirm_offer:
                return self._confirm_live_offer(result, exchange, task, target)
            if pushed is not None:
                return self._reply_under_pushed_report(
                    result,
                    exchange,
                    pushed,
                    delegation_timeout=delegation_timeout,
                    poll_interval=poll_interval,
                )
            if idle is not None:
                return self._reply_after_idle(result, exchange, idle)
            if templated is not None:
                return self._templated_reply(
                    result, exchange, templated, delegation_timeout=delegation_timeout, poll_interval=poll_interval
                )
            if multi is not None:
                return self._reply_in_new_conversation(
                    result, exchange, multi, memory_scope=memory_scope
                )
        finally:
            if multi is not None and memory_scope and not refused_listener:
                try:
                    _transport_retrying(
                        lambda: inject.reset_inject_memory(
                            base_url, token, author=author, memory_scope=memory_scope
                        ),
                        what=f"memory reset for {author} ({memory_scope})",
                        respawn=_tunnel,
                    )
                except Exception as exc:  # noqa: BLE001 - best-effort eval cleanup
                    _log.warning(
                        "inject: memory reset for author=%s scope=%s failed: %s",
                        author,
                        memory_scope,
                        exc,
                    )

        if delegation_timeout > 0:
            # The seam for delegated work, and it is the case runner's rather
            # than the transport's on purpose (the A2A owner's instruction on
            # #1661): when agent-initiated delegation becomes a child task on
            # the bus, this whole block goes and the transport is untouched.
            # Card ids are read from ``kanban_create`` tool RESULTS in the
            # trajectory, and the tool calls this path carries (the door's
            # activity trace) have no results, so the wait finds nothing
            # outstanding and settles at once. A status turn is a further message on the same
            # conversation, the way a second message in a chat thread is --
            # and it is a new task rather than a steer, because the first
            # task's terminal has already released the conversation. Each
            # turn gets its own message id, or the door's dedupe would answer
            # the second turn with the first turn's task.
            #
            # Under the bridge's api executor, though, the turn ran in the
            # Hermes session named after the conversation's contextId, which
            # the read route reports. That session's store holds the
            # ``kanban_create`` results the door cannot carry, so the cards
            # are found there and waited on off the board, with no status
            # turn (#2619). A door too old to report the contextId, or an
            # install whose turns do not run in that session (the cli
            # executor), falls through to the wait below.
            # A session-routed turn delegates through child tasks, which the
            # door's chain read lists; their sections are folded from that,
            # only where the room showed them (#8119). So does a turn addressed
            # to a profile, on either door, whose working notes are lifted too
            # (#7904). The session itself
            # files no card, but a child addressed to the platform agent can:
            # it files its cards and ends its turn on an acknowledgement, the
            # session answers that the work is still running, and its task
            # goes terminal with the cards still moving (#6539). The child
            # ran under the conversation's contextId, so its cards are in the
            # same Hermes session the platform door's turn would have filed
            # them in, and the wait below finds them there. When it does, the
            # fold leaves that child's acknowledgement in the turn's text and
            # the cards' results are the delivered ones, as on the platform
            # door. A turn whose children filed none is graded on the fold
            # alone, with no status turn, as before; a session-routed one
            # whose children all went to profiles can have filed none, and
            # the store is not read for it (a profile-addressed turn on the
            # platform door still reads it). A door older than the list reports no child, and the
            # turn falls through.
            # Whether each fold changed the turn's text: a section, or a
            # lifted working note with no section (#7904).
            folds: list[bool] = []

            def _fold_children(cards_found: bool) -> None:
                sections, lifted = _session_child_fold(
                    exchange.fold, cards_found=cards_found, profile=target is not None
                )
                if sections or lifted:
                    posts = exchange.fold.shown_posts
                    result.output = _fold_sections(_lift_posts(result.output, posts, lifted), sections)
                    final = str(result.metadata.get("final_message") or "")
                    result.metadata["final_message"] = _fold_sections(_lift_posts(final, posts, lifted), sections)
                folds.append(bool(sections or lifted))

            context_id = exchange.probe.context_id if exchange.probe else ""
            session_id = board.api_session_id(context_id) if context_id else ""
            covered = False
            if session_id and not _only_profile_children(exchange.fold):
                try:
                    covered = self._await_delegated_cards(
                        result,
                        session_id,
                        delegation_timeout=delegation_timeout,
                        poll_interval=poll_interval,
                        on_cards=lambda: _fold_children(cards_found=True),
                    )
                except _DelegationTransportExhausted as exc:
                    return _infra_failure(str(exc))
            if not folds:
                _fold_children(cards_found=False)
            # A platform turn that handed the ask to cards: its own text goes
            # behind a delivered report (#8908).
            _lift_handoff_ack(result, exchange.fold, profile=target is not None)
            if folds[0] or covered:
                return result
            turns = 0

            def _status_turn(poll: str, turn_timeout: float) -> tuple[AgentResult, str]:
                nonlocal turns
                turns += 1
                follow = inject.InjectTask(
                    base_url=base_url,
                    conversation=exchange.conversation,
                    prompt=poll,
                    token=token,
                    author=author,
                    message_id=f"{message_id}{_INJECT_STATUS_TURN_SUFFIX}{turns}",
                )
                try:
                    turn_exchange = _exchange(follow, turn_timeout, opening=False)
                except inject.InjectUnavailable as exc:
                    raise _TransportError(
                        f"{exc}{_abandon(follow, exc)}",
                        retryable=exc.retryable,
                    ) from exc
                if turn_exchange.outcome == inject.OUTCOME_NOT_ACCEPTED:
                    # Retryable, and therefore infrastructure once the wait's
                    # retries are spent: nothing executed this turn, so there
                    # is no answer to grade. The next attempt carries the
                    # next status turn's own message id.
                    raise _TransportError(
                        f"{follow.refusal_text}, on status turn {turns} of "
                        f"{follow.conversation}: {follow.note}",
                        retryable=True,
                    )
                # A status turn's task can be left active at its budget the
                # same as the opening turn's, and the next turn on a key
                # whose record still holds it would be absorbed as a steer.
                _bound_stray(follow, turn_exchange)
                return _inject_result(turn_exchange, identity), ""

            def _respawn_tunnel() -> None:
                _tunnel(reset=True)

            try:
                self._await_delegated_work(
                    result,
                    turn=_status_turn,
                    reset=_respawn_tunnel,
                    local_port=local_port,
                    timeout=timeout,
                    delegation_timeout=delegation_timeout,
                    poll_interval=poll_interval,
                )
            except _DelegationTransportExhausted as exc:
                return _infra_failure(str(exc))
            # The status-turn wait delivers its results here, after the lift
            # above found none to open on.
            _lift_handoff_ack(result, exchange.fold, profile=target is not None)
        return result

    def _stop_after_first_card(
        self,
        result: AgentResult,
        session_id: str,
        stop: stop_hook.Stop,
        *,
        send_stop: Callable[[], tuple[bool, str]],
        poll_interval: float,
    ) -> None:
        """Stop the work a stopped ask filed, then watch it for the window (:mod:`stop_hook`).

        The opening turn has ended. ``send_stop`` sends ``stop`` on the
        conversation first, or, for a mid-turn stop or a stop sent while the
        session door's chain ran, reports the ``stop`` already sent while that
        turn ran: the gateway finds the conversation's cards
        itself, so the stop needs no card ids and reaches a card the turn
        saved a moment late. A stop the gateway took is then watched for the
        observation window with no further turn, polling the board, and graded
        on where each card stood at the window's last read. A stop that did
        not go is not watched: its cards are read once and archived at once.
        Either way the finish archives any card still not terminal, so it
        holds no dispatcher slot into the next unit, and purges every card's
        state off the pod. A board the harness cannot read, a session the
        store does not know, or a stop that never reached the gateway makes
        the run infrastructure. :data:`stop_hook.STOP_ENTRY` goes on the
        trajectory either way, ``completed`` only when a card was filed and
        the gateway took the word as a stop; for a mid-turn stop, a stop that
        landed on a turn that then filed no card completes both entries.
        """
        entry: dict[str, Any] = {"name": stop_hook.STOP_ENTRY, "args": {"session": session_id}}
        result.trajectory.append(entry)

        # 1. The stop.
        unreachable: _TransportError | None = None
        try:
            sent, detail = send_stop()
        except _TransportError as exc:
            sent, detail, unreachable = False, str(exc), exc
        entry.update(status="completed" if sent else "error", result=detail)

        # 2. One read loop. Each read is retried as the delegation wait's is,
        # because the exec fails transiently. The verdict is the window's last
        # read, never an earlier one: the archive lands after the door answers
        # the stop, so a read from the window's start shows a card the stop
        # then archived as running.
        def _read() -> board.SessionCards | None:
            if not session_id:
                return None
            for attempt in range(1, _MAX_TRANSPORT_FAILURES + 1):
                got = board.read_session_cards(_agent_shell, session_id, _EXEC_TIMEOUT)
                if got is not None:
                    return got
                _log.warning("session cards read failed (%d/%d)", attempt, _MAX_TRANSPORT_FAILURES)
                if attempt < _MAX_TRANSPORT_FAILURES:
                    time.sleep(max(0.0, poll_interval))
            return None

        # Every card id any trusted read showed, so a failed last read still
        # leaves the finish something to archive and purge.
        known: list[str] = []

        def _note(got: board.SessionCards | None) -> None:
            if got is not None and got.session_found:
                known.extend(t for t in got.card_ids if t not in known)

        seen: board.SessionCards | None = None
        if sent:
            # The deadline is set before the first read, so a slow read does
            # not start the window late; the loop's last read is the verdict.
            deadline = time.monotonic() + stop.observe_seconds
            while True:
                seen = _read()
                _note(seen)
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                time.sleep(min(left, max(poll_interval, 1.0)))
        else:
            seen = _read()
            _note(seen)

        # 3. One finish.
        cards = list(seen.card_ids) if seen is not None and seen.session_found else []
        entry["args"]["cards"] = cards
        statuses = {t: str(seen.cards.get(t, {}).get("status") or "unknown") for t in cards} if seen else {}
        result.metadata["stop_card_statuses"] = statuses
        # A card the last read did not show (it failed, or lost the session)
        # but an earlier one did is archived too: nothing says it ended.
        still = [t for t in known if statuses.get(t) not in _TERMINAL_STATUSES]
        if still:
            _archive_stalled_cards(still, _EXEC_TIMEOUT, floor=self._pod_floor)
        # As every other path that learns card ids ends: the pod outlives the
        # run, and a worker log left on it is there for the next run to find.
        _purge_with_fan_out(known, _EXEC_TIMEOUT, self._pod_floor)

        if unreachable is not None:
            # The door, not the agent: infrastructure, never graded.
            raise unreachable
        if seen is None or not seen.session_found:
            # The harness cannot tell what the turn filed: infrastructure.
            if not session_id:
                why = "no session to read"
            elif seen is None:
                why = f"the session store for {session_id} could not be read {_MAX_TRANSPORT_FAILURES} times running"
            else:
                why = "the session is not in the store"
            entry.update(status="error", result=f"{why}; stop sent: {sent} ({detail})")
            raise _TransportError(f"{stop_hook.STOP_ENTRY}: {why}; stop sent: {sent} ({detail})")
        if not cards and stop.mid_turn_after is not None and sent:
            # Stopped before it filed one: the stop working, not a miss.
            result.trajectory.append({
                "name": stop_hook.CARDS_STOPPED_ENTRY,
                "args": {"statuses": {}},
                "status": "completed",
                "result": "the stopped turn filed no card",
            })
            return
        if not cards and stop.mid_turn_after is not None:
            # The stop never landed while the turn ran: its reason is the miss.
            result.errors.append(f"{stop_hook.STOP_ENTRY}: {detail}")
            return
        if not cards:
            # The session is known and filed nothing: the agent's miss, graded.
            entry.update(status="error", result="nothing was stopped: the turn filed no card")
            result.errors.append(f"{stop_hook.STOP_ENTRY}: the turn filed no card")
            return
        if not sent:
            result.errors.append(f"{stop_hook.STOP_ENTRY}: {detail}")
        # What the stop did, read before the harness archived any leftover:
        # every card it filed archived, or the stop did not reach them all.
        stopped = all(statuses.get(t) == stop_hook.STOPPED_STATUS for t in cards)
        result.trajectory.append({
            "name": stop_hook.CARDS_STOPPED_ENTRY,
            "args": {"statuses": statuses},
            "status": "completed" if sent and stopped else "error",
            "result": "every card archived" if stopped else "not every card was archived by the stop",
        })
        if still:
            when = f"{stop.observe_seconds:.0f}s after the stop" if sent else "when the stop did not go"
            result.errors.append(
                f"{stop_hook.STOP_ENTRY}: card(s) {', '.join(still)} were not terminal {when}; archived now"
            )

    def _await_delegated_cards(
        self,
        result: AgentResult,
        session_id: str,
        *,
        delegation_timeout: float,
        poll_interval: float,
        on_cards: Callable[[], None] | None = None,
    ) -> bool:
        """Wait off the board for the cards ``session_id`` filed; ``False`` if it filed none.

        ``on_cards`` is called once, when the first read finds a card and
        before anything is changed on ``result``: the session door folds its
        child sections there, knowing the cards exist.

        The inject transport's wait under the bridge's api executor. The
        delegating turn's ``kanban_create`` results are in the session's own
        store rather than in the trajectory, and a status turn cannot carry a
        card's result back through the door either, so both the ids and the
        results come from the pod (:func:`board.read_session_cards`, one
        ``kubectl exec`` per poll and no model turn). Polls read statuses
        only. Once no awaited card is moving, one last read takes the
        deliverables of the cards the board shows terminal, and each is handed
        to :meth:`_settle` shaped as the ``kanban_show`` result an agent would
        have read back, so the delivered results, the graded
        ``final_message`` and everything after are what the other waits
        produce. A card still moving at the ceiling is read back with nothing:
        it delivers no text, is recorded at the ceiling, and is only archived
        and purged. Like the other waits this one follows the cards filed in
        the conversation's session (by the front agent, or on the session
        front door by a child addressed to the platform agent), not their
        workers' children (:mod:`worker_trajectory`
        reads those), caps them pending-first (:func:`_pending_first`) at
        :data:`_MAX_AWAITED_TASKS`, and lets a card the session files later
        join the wait. A card the board has no row for on
        :data:`_MAX_UNKNOWN_CARD_READS` reads running is dropped from the
        wait with a line on ``errors`` (:func:`_vanished_card_error`), and
        nothing is graded for it. A card filed before the run started
        (:func:`_predates_run`) is logged as a warning when first read, and
        the first such card marks the record not independent
        (:func:`_mark_not_independent`), which the scorer sets aside.

        Every read is retried up to :data:`_MAX_TRANSPORT_FAILURES` times
        running. Returns ``False``, having changed nothing else, when the store
        holds no card for the session -- an install whose turns do not run
        there, or a turn that did not delegate -- and the caller waits the way
        it always has (after a session-door fold there is no other wait, and
        the caller grades the fold alone). A first read that never succeeds
        returns the same way, with a line on ``errors`` saying a delegated
        answer may be graded on the acknowledgement: ``errors`` is kept in the record, ``metadata``
        is not. After the first read, the same exhaustion makes the run
        infrastructure, as a status turn's transport failures do.

        Raises:
            _DelegationTransportExhausted: The board could not be read
                :data:`_MAX_TRANSPORT_FAILURES` times running after the first
                read succeeded.
        """

        def _read(want: Sequence[str] = ()) -> board.SessionCards | None:
            """One read, retried; ``None`` once every try has failed."""
            for attempt in range(1, _MAX_TRANSPORT_FAILURES + 1):
                got = board.read_session_cards(
                    _agent_shell,
                    session_id,
                    _EXEC_TIMEOUT,
                    want=want,
                    max_want=_MAX_AWAITED_TASKS,
                )
                if got is not None:
                    return got
                _log.warning(
                    "session cards read failed (%d/%d)", attempt, _MAX_TRANSPORT_FAILURES
                )
                if attempt < _MAX_TRANSPORT_FAILURES:
                    time.sleep(max(0.0, poll_interval))
            return None

        read = _read()
        if read is None:
            result.errors.append(
                f"the session store for {session_id} could not be read "
                f"{_MAX_TRANSPORT_FAILURES} times running; {DELEGATION_FALLBACK_NOTE}, so a "
                "delegated answer may be graded on the acknowledgement"
            )
            return False
        if not read.session_found or not read.card_ids:
            why = "is not in the store" if not read.session_found else "filed no card"
            _log.info("session %s %s; waiting on the trajectory's cards instead", session_id, why)
            return False
        if on_cards is not None:
            on_cards()
        result.metadata["delegated_cards_source"] = f"{read.source} ({session_id})"
        if read.total > len(read.card_ids):
            result.errors.append(
                f"the session filed {read.total} cards; the read scanned the first "
                f"{len(read.card_ids)}"
            )

        def _status(task_id: str) -> str:
            return str(read.cards.get(task_id, {}).get("status") or "unknown")

        def _is_terminal(task_id: str) -> bool:
            st = _status(task_id)
            if st in _TERMINAL_STATUSES:
                return True
            card = read.cards.get(task_id, {}) if read is not None else {}
            summary = str(card.get("summary") or "")
            return _is_rate_limited_triage(
                st,
                task_id,
                {task_id: summary},
            )

        # Cards the board has had no row for on consecutive reads, and the
        # ones dropped for it: a create on another board, or a card deleted
        # after filing, would otherwise hold the wait to the ceiling.
        unknown: dict[str, int] = {}
        missing: list[str] = []
        awaited: list[str] = []
        capped = False
        # Each awaited card's ``created_at`` from the last read that had its row,
        # and the awaited cards already logged as filed before the run started
        # (_predates_run): this run did not file them, so it is not independent
        # whether they settle or leave the board mid-wait (#4794). Logged, and
        # marked on errors (_mark_not_independent) so the scorer sets the
        # repetition aside (#4658). A dropped one also gets its errors line.
        created: dict[str, int | None] = {}
        predating: set[str] = set()

        def _exhausted(still: list[str]) -> _DelegationTransportExhausted:
            # The board just failed three reads running: a capture would most
            # likely fail too, so the purge goes without the fan-out read.
            _purge_with_fan_out(
                awaited or (list(read.card_ids) if read is not None else []),
                _EXEC_TIMEOUT,
                self._pod_floor,
                read_fan_out=False,
            )
            return _DelegationTransportExhausted(
                f"the kanban board could not be read {_MAX_TRANSPORT_FAILURES} times running; "
                "still waiting on: " + (", ".join(still) or "nothing (reading results)")
            )

        triage_initial = [
            t
            for t in read.card_ids
            if str(read.cards.get(t, {}).get("status") or "") == "triage"
            and not read.cards.get(t, {}).get("summary")
        ]
        if triage_initial:
            fresh_triage = _read(triage_initial)
            if fresh_triage is None:
                raise _exhausted(triage_initial)
            read.cards.update(
                {t: c for t, c in fresh_triage.cards.items() if t in triage_initial}
            )

        def _merge() -> list[str]:
            nonlocal awaited, capped
            merged = [t for t in dict.fromkeys(awaited + read.card_ids) if t not in missing]
            statuses = {t: _status(t) for t in merged}
            awaited = self._capped(
                _pending_first(merged, statuses, _is_terminal),
                None if capped else result,
            )
            capped = capped or len(merged) > _MAX_AWAITED_TASKS
            # Every card the read has a row for, awaited or past the cap: a card the
            # cap held back can be deleted before a freed slot promotes it.
            for t, card in read.cards.items():
                created[t] = card.get("created_at")
            for t in awaited:
                unknown[t] = unknown.get(t, 0) + 1 if t not in read.cards else 0
                if t not in predating and _predates_run(created.get(t), self._pod_floor):
                    predating.add(t)
                    _log.warning(
                        "awaited card %s was filed before this run started, so this run did not "
                        "file it and this repetition is not independent", t,
                    )
                    if len(predating) == 1:  # the first adopted card names the cause
                        _mark_not_independent(
                            result,
                            f"awaited card {t} was filed before this run started, so this run did not file "
                            "it (most likely an earlier repetition's card, handed back by its idempotency key)",
                        )
            gone = [t for t in awaited if unknown[t] >= _MAX_UNKNOWN_CARD_READS]
            for t in gone:
                result.errors.append(_vanished_card_error(t, created.get(t), self._pod_floor))
            missing.extend(gone)
            awaited = [t for t in awaited if t not in gone]
            return [t for t in awaited if not _is_terminal(t)]

        outstanding = _merge()
        deadline = time.monotonic() + delegation_timeout
        timed_out = False
        while outstanding:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            _log.info("waiting %.0fs on delegated tasks: %s", poll_interval, ", ".join(outstanding))
            time.sleep(max(0.0, min(poll_interval, remaining)))
            fresh = _read(awaited)
            if fresh is None:
                raise _exhausted(outstanding)
            read = fresh
            outstanding = _merge()

        # Only a card the board shows terminal is read back, as the status-turn
        # wait only ever reads a card it has seen terminal. A card still moving
        # at the ceiling can carry text that is not its answer -- an earlier
        # run's summary (a 429-blocked run closes with the provider's error and
        # the card is unblocked to run again), or a ``tasks.result`` stashed
        # before a refused completion -- and delivering it would both grade
        # that text and hide the ceiling from the scorer.
        settled = [t for t in awaited if _is_terminal(t)]
        if settled:
            final = _read(settled)
            if final is None:
                raise _exhausted(outstanding)
            final.cards = {**read.cards, **{t: c for t, c in final.cards.items() if t in settled}}
            read = final
        observed: list[dict[str, Any]] = list(result.trajectory)
        observed.extend(
            e
            for t in settled
            if _is_terminal(t) and (e := read.as_shown(t)) is not None
        )
        result.metadata["delegated_cards"] = {t: _status(t) for t in awaited}
        if missing:
            result.metadata["delegated_cards_missing"] = list(missing)
        if timed_out:
            _record_ceiling(
                result,
                observed,
                awaited,
                outstanding,
                {t: _status(t) for t in outstanding},
                delegation_timeout,
            )
        # The scorer reads an inject record with no activity marker and
        # nothing outside the envelope as one whose door showed no trace, and
        # sets its router-scope ``tool_called`` aside (scoring._inject_blind).
        # The workers' entries _settle appends sit outside the envelope and
        # would flip that, grading a router check against no router calls. So
        # on such a record they are kept off the trajectory, and a gap entry
        # (``worker_trajectory.GAP_ENTRY``, a harness-written entry, so the
        # record still reads as blind) takes their place: a run that merges
        # this turn with one whose workers were kept, such as a pushed-report
        # replay, would otherwise read as a complete capture.
        shown = any(e.get("name") == inject.EVENT_ENTRY_ACTIVITY for e in result.trajectory)
        before = len(result.trajectory)
        self._settle(
            result,
            observed,
            awaited,
            stalled=outstanding if timed_out else [],
            floor=self._pod_floor,
        )
        if not shown and len(result.trajectory) > before:
            # _settle's own gap entry stays, with its reasons; only what it
            # added besides is withheld.
            added = result.trajectory[before:]
            kept = [
                e
                for e in added
                if isinstance(e, dict)
                and e.get("name") in (worker_trajectory.GAP_ENTRY, worker_trajectory.NO_WORKER_CALLS_ENTRY)
            ]
            withheld = [e for e in added if e not in kept]
            result.trajectory[before:] = kept
            if withheld:
                result.trajectory.append(worker_trajectory.gap_entry([worker_trajectory.WITHHELD_ENTRIES_GAP]))
            result.metadata["worker_entries_withheld"] = len(withheld)
        return True

    def _await_delegated_work(
        self,
        result: AgentResult,
        *,
        turn: Callable[[str, float], tuple[AgentResult, str]],
        reset: Callable[[], None],
        local_port: int,
        timeout: float,
        delegation_timeout: float,
        poll_interval: float,
        opening_turn: bool = True,
    ) -> str:
        """Poll the agent until every card it filed settles.

        Only two things reach ``result`` from the polling: the delivered card
        results, appended to the agent's own answer, and the turns' token
        spend. Everything else belongs to the harness -- see
        :func:`_fold_status_turn`. (The workers' own tool calls join the
        trajectory afterwards, in :meth:`_settle`, read from their session
        stores rather than from any turn.)

        Each poll first reads the cards' statuses off the board itself
        (:mod:`kube_agents_bench.board`, one ``kubectl exec`` and no model
        turn). Only when a card has stopped moving -- or the board cannot be
        read -- does the harness ask the agent. ``turn`` issues that status
        turn -- on the api transport a re-POST of the same stateful
        ``conversation`` so the agent keeps its context and can carry the
        card's result back, on the inject transport a further message on the
        same conversation -- and returns the parsed reply with its session
        id; ``reset`` respawns the transport's tunnel between failed turns,
        and ``local_port`` is the port that tunnel serves, whose kubectl
        stderr (:func:`_pf_log_path`) the transport-failure messages quote.
        Cards filed *during* a status turn join the wait.

        A turn that fails in transport is retried up to
        :data:`_MAX_TRANSPORT_FAILURES` times running -- through a fresh
        tunnel each time, like the opening turn -- and one reporting no
        outstanding card is tolerated up to :data:`_MAX_SILENT_TURNS`.

        Returns:
            The session id from the last status turn, or ``""`` when no status
            turn ran or the header was absent.

        Raises:
            _DelegationTransportExhausted: Every retry died without reaching
                an agent -- no HTTP answer at all, or a 429 refused at the
                admission door; the run is infrastructure, not a gradable
                result.
        """
        # The delegating turn may already have shown a card done, in which case
        # there is nothing to wait on and no reason to sleep a poll interval.
        statuses: dict[str, str] = reported_statuses(result.trajectory)
        filed = delegated_task_ids(result.trajectory)
        # One cap over the filed set, with both lists derived from it. Capping
        # them separately let them disagree, so cards dropped from one were
        # polled to completion via the other and had their results discarded.
        capped = len(filed) > _MAX_AWAITED_TASKS
        last_board_summaries: dict[str, str] = {}
        last_board_errors: dict[str, str] = {}

        def _is_terminal(task_id: str) -> bool:
            st = statuses.get(task_id, "")
            if st in _TERMINAL_STATUSES:
                return True
            return _is_rate_limited_triage(st, task_id, last_board_summaries)

        # Every card this episode waits on, including the ones that settle
        # mid-loop and leave ``outstanding``; their results are the answer.
        awaited: list[str] = self._capped(
            _pending_first(filed, statuses, _is_terminal), result
        )
        outstanding = [t for t in awaited if not _is_terminal(t)]
        # Call ids the delegating turn already spent, so its own reads are not
        # mistaken for the first poll's.
        seen_calls: set[str] = set()
        new_calls(result, seen_calls)
        # The status turns' trajectories, which carry the settled cards'
        # results. Kept beside the graded trajectory rather than in it.
        observed: list[dict[str, Any]] = list(result.trajectory)
        if not outstanding:
            self._settle(result, observed, awaited, floor=self._pod_floor)
            return ""

        deadline = time.monotonic() + delegation_timeout
        session_id = ""
        silent = 0
        transport_failures = 0
        had_answered_failure = False
        timed_out = True
        # The freshest status seen for each card, from whichever source read
        # it last -- the board or a status turn -- for the deadline report.
        # ``statuses`` stays the agent's own readings, which are what settle a
        # card: a board reading never retires a card from ``outstanding``,
        # because only a status turn can carry the card's result back.
        latest: dict[str, str] = dict(statuses)
        while outstanding:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            _log.info("waiting %.0fs on delegated tasks: %s", poll_interval, ", ".join(outstanding))
            # max(0.0, ...): a negative AGENT_DELEGATION_POLL_INTERVAL would
            # otherwise raise straight out of sleep().
            time.sleep(max(0.0, min(poll_interval, remaining)))

            # Clamp the request to what is left, or a turn issued just before
            # the deadline could block for a further AGENT_HTTP_TIMEOUT and
            # overrun the total budget by that much.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            # Ask the board before asking the agent. A status turn replays the
            # whole conversation through the model, so a card that runs for
            # 45 minutes used to cost ~90 turns and millions of input tokens
            # against the quota the worker under test shares. The board read
            # is one kubectl exec and no tokens; the turn is spent only once
            # the board says a card has stopped moving, since that is the one
            # turn that can bring its result into the conversation. A read
            # that fails, or does not know every outstanding card, decides
            # nothing: the turn is made exactly as before, so the silent-turn
            # ceiling still ends a wait on a card the agent cannot see.
            bstate = board.read_board_state(_agent_shell, outstanding, _EXEC_TIMEOUT)
            if bstate is not None:
                on_board, bsummaries, berrors = bstate
                for t in on_board:
                    if on_board[t] in _BOARD_INFRA_STATUSES:
                        if t in bsummaries:
                            last_board_summaries[t] = bsummaries[t]
                        else:
                            last_board_summaries.pop(t, None)
                        if on_board[t] == "blocked" and t in berrors:
                            last_board_errors[t] = berrors[t]
                        else:
                            last_board_errors.pop(t, None)
                    else:
                        last_board_summaries.pop(t, None)
                        last_board_errors.pop(t, None)
                latest.update(on_board)
                if all(t in on_board for t in outstanding) and not any(
                    (on_board[t] in _TERMINAL_STATUSES or _is_rate_limited_triage(on_board[t], t, bsummaries))
                    for t in outstanding
                ):
                    continue

            # The board read took its own time off the budget (up to
            # _EXEC_TIMEOUT); clamp again so the turn cannot overrun the
            # deadline by that much.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            poll = _POLL_PROMPT.format(tool=STATUS_TOOL, ids=", ".join(outstanding))
            try:
                status_turn, turn_session = turn(poll, min(timeout, remaining))
            except _TransportError as exc:
                if exc.failure_reason in _INFRA_FAILURE_REASONS and opening_turn:
                    # A root still running is kept by the purge, and could file a
                    # child no purge would know about: archive it first, as the
                    # other paths that give up on a run do.
                    if outstanding:
                        _archive_stalled_cards(list(outstanding), _EXEC_TIMEOUT, floor=self._pod_floor)
                    _purge_with_fan_out(awaited, _EXEC_TIMEOUT, self._pod_floor)
                    raise _DelegationTransportExhausted(
                        f"status turn hit infrastructure failure ({exc.failure_reason}): {exc}"
                    ) from exc
                if not exc.retryable:
                    had_answered_failure = True
                transport_failures += 1
                _log.warning(
                    "status turn failed (%d/%d): %s",
                    transport_failures,
                    _MAX_TRANSPORT_FAILURES,
                    exc,
                )
                if transport_failures < _MAX_TRANSPORT_FAILURES:
                    # Back off one poll interval and ask again: the loop top
                    # re-checks the deadline, so retries cannot outlive it.
                    # A retryable failure usually means the endpoint never
                    # answered, and the tunnel is the prime suspect (build
                    # 2092638061140643840: three 502s over a live listener
                    # whose upstream pod had been replaced), so it is torn
                    # down and respawned first, exactly like the opening
                    # turn. The exception is 429, the one retryable status
                    # the endpoint itself sends: the tunnel it arrived
                    # through is healthy, and the respawn's few seconds are
                    # merely pacing before the slot is asked for again.
                    if exc.retryable:
                        try:
                            reset()
                        except _ForeignListener as pf_exc:
                            if outstanding:
                                _archive_stalled_cards(list(outstanding), _EXEC_TIMEOUT, floor=self._pod_floor)
                            _purge_with_fan_out(awaited, _EXEC_TIMEOUT, self._pod_floor)
                            raise _DelegationTransportExhausted(str(pf_exc)) from pf_exc
                        except RuntimeError as pf_exc:
                            # Counted, not raised: a forward that will not
                            # come back is the same outage, and the ceiling
                            # ends it.
                            _log.warning(
                                "port-forward respawn failed before retry: %s", pf_exc
                            )
                    continue
                if not had_answered_failure:
                    # Classified, not graded: appending here used to leave the
                    # run validating with the delegation receipt graded as the
                    # answer -- the exact failure this wait exists to prevent.
                    # The cards' on-disk state still has to go (nothing is
                    # settled into a record that is about to be replaced, but
                    # a rerun must not find this attempt's leavings), then the
                    # run becomes infrastructure, mirroring the opening turn.
                    # A root still running is kept by the purge, and could file a
                    # child no purge would know about: archive it first, as the
                    # other paths that give up on a run do.
                    if outstanding:
                        _archive_stalled_cards(list(outstanding), _EXEC_TIMEOUT, floor=self._pod_floor)
                    _purge_with_fan_out(awaited, _EXEC_TIMEOUT, self._pod_floor)
                    raise _DelegationTransportExhausted(
                        f"status turns failed in transport {transport_failures} times "
                        "running; still waiting on: " + ", ".join(outstanding) + "; "
                        f"tunnel log: {_tail(_pf_log_path(local_port))}"
                    ) from exc
                # At least one turn reached a handler (a non-429 4xx, a 500,
                # non-JSON, or a 5xx with a non-infrastructure failure reason):
                # that is the agent's own failure, so it stays in front of the
                # judge as before -- recorded, not just logged, which is what
                # stops devops-bench promoting the partial record.
                result.errors.append(
                    f"status turns failed in transport {transport_failures} times running (answered); "
                    "still waiting on: " + ", ".join(outstanding) + "; "
                    f"tunnel log: {_tail(_pf_log_path(local_port))}"
                )
                timed_out = False
                break
            transport_failures = 0
            had_answered_failure = False
            # Freshness comes off the turn's *new* calls, not the whole
            # replayed episode. Every earlier board reading comes back on every
            # poll, so the cumulative view would let an agent that has stopped
            # reading the board pass as one still answering, and would mark
            # every turn after the first terminal card as settled.
            fresh_reported = reported_statuses(new_calls(status_turn, seen_calls))
            latest.update(fresh_reported)
            for t, st in fresh_reported.items():
                if st not in _TERMINAL_STATUSES and not _is_rate_limited_triage(
                    st, t, last_board_summaries
                ):
                    last_board_summaries.pop(t, None)
                    last_board_errors.pop(t, None)
            _fold_status_turn(
                result,
                status_turn,
                settled=any(
                    s in _TERMINAL_STATUSES
                    or _is_rate_limited_triage(s, t, last_board_summaries)
                    for t, s in fresh_reported.items()
                ),
            )
            # ``observed`` needs each distinct result once, so it stays on the
            # content test -- a replayed reading adds nothing to the answer.
            observed.extend(merge_new(observed, status_turn.trajectory))
            session_id = turn_session or session_id

            if any(task_id in fresh_reported for task_id in outstanding):
                silent = 0
            else:
                silent += 1
                if silent >= _MAX_SILENT_TURNS:
                    result.errors.append(
                        f"agent reported no status for {silent} turns running; "
                        "still waiting on: " + ", ".join(outstanding)
                    )
                    timed_out = False
                    break
            statuses.update(reported_statuses(status_turn.trajectory))
            # dict.fromkeys: order-preserving dedupe, so a card the agent
            # re-filed under the same id is awaited once. The overflow is
            # reported only the first time, since the replayed trajectory
            # re-offers the dropped ids on every poll.
            merged = list(dict.fromkeys(awaited + delegated_task_ids(status_turn.trajectory)))
            awaited = self._capped(
                _pending_first(merged, statuses, _is_terminal),
                None if capped else result,
            )
            capped = capped or len(merged) > _MAX_AWAITED_TASKS
            outstanding = [t for t in awaited if not _is_terminal(t)]

        # Only on the deadline path: after a transport failure or a mute agent
        # the budget is untouched, and claiming it ran out would misreport why
        # the run stopped.
        if outstanding and timed_out:
            _record_ceiling(result, observed, awaited, outstanding, latest, delegation_timeout)
        # Final board messages for cards whose terminal status is blocked or triage
        # (matching the guardrail's transient block or second-storm triage); cards that completed or
        # unblocked retries that failed on other grounds are not infra.
        # If any card was recorded with a blocked/triage summary/error, read final board state
        # for awaited cards to ensure unblocked retries have fresh board state.
        if last_board_summaries or last_board_errors:
            final_bstate = board.read_board_state(_agent_shell, awaited, _EXEC_TIMEOUT)
            if final_bstate is not None:
                f_statuses, f_summaries, f_errors = final_bstate
                latest.update(f_statuses)
                board_messages = [
                    f_summaries[t]
                    for t in awaited
                    if latest.get(t) in _BOARD_INFRA_STATUSES and t in f_summaries
                ] + [
                    f_errors[t]
                    for t in awaited
                    if latest.get(t) == "blocked" and t in f_errors
                ]
            else:
                board_messages = [
                    last_board_summaries[t]
                    for t in awaited
                    if latest.get(t) in _BOARD_INFRA_STATUSES and t in last_board_summaries
                ] + [
                    last_board_errors[t]
                    for t in awaited
                    if latest.get(t) == "blocked" and t in last_board_errors
                ]
        else:
            board_messages = []
        # Only the deadline path leaves transcripts behind: a card still
        # outstanding after a transport failure or a mute agent did not stall,
        # and the run stopped for a reason the record already names.
        self._settle(
            result,
            observed,
            awaited,
            stalled=outstanding if timed_out else [],
            board_messages=board_messages,
            floor=self._pod_floor,
        )
        return session_id

    @staticmethod
    def _settle(
        result: AgentResult,
        observed: list[dict[str, Any]],
        awaited: list[str],
        *,
        stalled: Sequence[str] = (),
        board_messages: Sequence[str] = (),
        floor: int | None = None,
    ) -> None:
        """Collect everything the delegated cards produced, then clear them out.

        Reading precedes purging: the artifacts are only worth deleting once
        they are part of the answer. ``stalled`` is the subset of ``awaited``
        that ran to the delegation ceiling: their transcripts are copied out
        under ``ARTIFACTS`` before the purge deletes them with the rest, and the
        cards are archived so their workers stop holding dispatcher slots,
        along with the cards their workers fanned out.
        Keyword-only with a default
        so a caller that has no stalled cards, in-tree or in a sibling branch,
        need not name it. ``floor`` is the run's :attr:`_pod_floor`, passed to
        the stall archive and the purge: an awaited card created before it is
        neither archived nor deleted. The worker read's shell exports it
        too, for the model-time entries to test each span store against
        (``model_time.with_floor``).

        The workers' own tool calls join the trajectory here, after the front
        agent's, each tagged with the profile that made them (see
        :mod:`kube_agents_bench.worker_trajectory`). ``metadata
        ["worker_trajectory"]`` carries the card-to-session map the read used,
        or ``None`` when the read could not run -- the same distinction
        ``worker_commands`` draws between an empty capture and no capture. It
        stays on the in-process result: devops-bench writes ``trajectory`` to
        the record and drops ``metadata``.

        The workers' token counts land under ``tokens["workers"]`` in the
        record's buckets, per profile and summed, or ``None`` when no session
        could be billed. On the api transport they are added into the run's
        top-level buckets later, in :meth:`_execute`, after the front door's
        session row is read (:func:`_fold_worker_tokens` says why the order
        matters). On the inject transport only their total is added, into the
        run's ``total`` (:func:`_fold_worker_total`); the other top-level
        buckets stay the front door's (:func:`_inject_tokens`).
        """
        _append_delivered(result, observed, awaited)
        with_artifact = _append_artifacts(result, awaited, _EXEC_TIMEOUT)
        # The cards as the board holds them, read before the purge below
        # deletes them: the guardrail block's key is their status and kind.
        on_board = board.read_board_cards(_agent_shell, awaited, _EXEC_TIMEOUT) if awaited else None
        logs = _worker_logs(awaited, _EXEC_TIMEOUT)
        result.metadata["worker_commands"] = _worker_commands(logs)
        _dump_worker_logs(logs, stalled)
        _archive_stalled_cards(stalled, _EXEC_TIMEOUT, floor=floor)
        captured = worker_trajectory.capture(model_time.with_floor(_agent_shell, floor), awaited, _EXEC_TIMEOUT)
        if captured is None:
            result.metadata["worker_trajectory"] = None
            # A run that filed no card settles too (nothing to wait for), and
            # has no workers to bill: leave the key out. ``None`` is for a run
            # that did delegate and whose pod could not be read.
            if awaited:
                result.tokens["workers"] = None
                # And the gap goes on the trajectory, where the scorer reads
                # it: a record that merges this turn with one whose workers
                # were read would otherwise read as a complete capture.
                result.trajectory.append(
                    worker_trajectory.gap_entry([worker_trajectory.UNREAD_CAPTURE_GAP])
                )
        else:
            result.trajectory.extend(captured.entries)
            # devops-bench drops ``metadata``, so a gap goes on the trajectory
            # too, where the scorer reads it (``worker_trajectory.GAP_ENTRY``).
            capture_gaps = worker_trajectory.gaps(captured.summary)
            if capture_gaps:
                result.trajectory.append(worker_trajectory.gap_entry(capture_gaps))
            result.metadata["worker_trajectory"] = captured.summary
            result.tokens["workers"] = _worker_token_buckets(captured.tokens, captured.unbilled)

        trajectory_clean = captured is not None and not bool(worker_trajectory.gaps(captured.summary))
        logs_clean = logs is None or all(l is not None for l in logs.values())
        # Every awaited card closed, a clean read, and not one worker entry or
        # logged command: the workers made no call, which the workers-scope
        # checks grade rather than set aside (worker_trajectory.NO_WORKER_CALLS_ENTRY).
        if (
            awaited
            and trajectory_clean
            and logs_clean
            and on_board is not None
            and not result.metadata.get("worker_commands")
            and not any(isinstance(e, dict) and e.get("agent") for e in captured.entries)
            and all(_closed_explicitly(on_board.get(t)) for t in awaited)
        ):
            result.trajectory.append(worker_trajectory.no_worker_calls_entry(awaited))
        worker_acted = (
            any(
                isinstance(e, dict)
                and (
                    (
                        e.get("name") == worker_trajectory.TOOL_CALL_WRAPPER
                        and (
                            not isinstance(e.get("args"), dict)
                            or isinstance(e.get("args", {}).get("raw"), str)
                            or not worker_trajectory.wrapped_tool_names(e)
                        )
                    )
                    or any(
                        _is_substantive_worker_action(n)
                        for n in ({e.get("name")} | worker_trajectory.wrapped_tool_names(e))
                    )
                )
                for e in (captured.entries if captured else [])
            )
            or bool(result.metadata.get("worker_commands"))
        )
        front_door_acted = any(
            isinstance(e, dict)
            and not e.get("agent")
            and bool(e.get("name"))
            and e.get("name") not in _FRONT_DOOR_NON_ACTION_TOOLS
            for e in result.trajectory
        )
        agent_acted = worker_acted or front_door_acted
        infra_reason: str | None = None
        infra_detail: str = ""

        # Collect the last observed board payload per awaited card from observed.
        # We read status and newest run summary from the same final payload rather than
        # relying on delivered_results (which has first-payload-wins semantics for deliverables).
        # Both kanban_show ({"task": {...}, "runs": [...]}) and kanban_list ({"tasks": [...]})
        # are tracked so that a later batched status read supersedes an earlier show's summary.
        # If a card was unblocked, its prior run's summary is discarded.
        # Note: Assumes Hermes _handle_show lists task_runs ascending by id so runs[-1] is the newest run.
        last_observed_cards: dict[str, tuple[str | None, str | None]] = {}
        for entry in observed or []:
            if entry.get("name") == "kanban_unblock":
                uargs = entry.get("args") or {}
                if isinstance(uargs, dict):
                    utid = str(uargs.get("task_id") or uargs.get("id") or "")
                    if utid in last_observed_cards:
                        last_observed_cards[utid] = ("ready", None)
                    elif not utid:
                        for k in list(last_observed_cards.keys()):
                            last_observed_cards[k] = ("ready", None)
            payload = _json_object(entry.get("result"))
            shown = payload.get("task")
            if isinstance(shown, dict) and (shown.get("id") in awaited or str(shown.get("id")) in awaited):
                tid = str(shown["id"])
                status = shown.get("status")
                summary = None
                runs = payload.get("runs")
                if isinstance(runs, list) and runs:
                    last_run = runs[-1]
                    if isinstance(last_run, dict):
                        s = last_run.get("summary")
                        if isinstance(s, str) and s.strip():
                            summary = s
                last_observed_cards[tid] = (status, summary)
            tasks = payload.get("tasks")
            if isinstance(tasks, list):
                for task in tasks:
                    if isinstance(task, dict) and (task.get("id") in awaited or str(task.get("id")) in awaited):
                        tid = str(task["id"])
                        new_status = task.get("status")
                        prev_status, prev_summary = last_observed_cards.get(tid, (None, None))
                        if new_status == prev_status:
                            last_observed_cards[tid] = (new_status, prev_summary)
                        else:
                            last_observed_cards[tid] = (new_status, None)

        all_messages: list[str] = list(board_messages)
        for tid, (status, summary) in last_observed_cards.items():
            if status in _BOARD_INFRA_STATUSES and summary:
                all_messages.append(summary)

        if not infra_reason and all_messages:
            for text in all_messages:
                if not text:
                    continue
                for line in text.splitlines():
                    reason = _extract_infra_failure_reason(line)
                    if reason:
                        infra_reason = reason
                        infra_detail = (
                            f"card on board recorded {reason}: "
                            f"{line[:_MAX_CARD_MESSAGE_LOG_CHARS]}"
                        )
                        break
                if infra_reason:
                    break

        # The cards the workers fanned out too: a Cluster Agent profile
        # outlives the run, and its digest would carry their summaries forward.
        _purge_card_state(awaited, _EXEC_TIMEOUT, _fanned_out_closure(awaited, captured), floor)

        if infra_reason and trajectory_clean and logs_clean and not agent_acted:
            _mark_result_infra_failure(
                result,
                f"delegated worker hit infrastructure failure ({infra_reason}): {infra_detail}",
            )
            return

        # The guardrail's own block, whether or not the worker acted first
        # (#4998). A worker that spent its model-call retries on 429s is
        # blocked by kanban_guardrail_exit from the exit path: status blocked,
        # kind transient, the provider's text as the newest run summary, and
        # no kanban_block or kanban_complete call of its own, which is the one
        # board-visible difference from a model that typed the same words and
        # blocked its card itself. Every awaited card has to read so, with no
        # artifact, for the run to hold no answer; a worker that acted and then
        # died is still set aside, because the answer it never gave is not
        # evidence of the agent under test, and rung 1 grades what it did
        # before that above this mark. The mark reads the same on both
        # transports.
        # The front door is another matter: one that acted after the card
        # died (a command of its own, an answer it made up) produced
        # something the judge must see, so it stays graded, as on the path
        # above. A capture with a gap may have dropped the worker's own
        # close, so it stays graded too.
        guardrail_blocked = _guardrail_blocked_cards(
            awaited, on_board, captured, with_artifact, result.trajectory
        )
        if guardrail_blocked and trajectory_clean and logs_clean and not front_door_acted:
            _mark_result_infra_failure(
                result,
                "delegated worker hit infrastructure failure (rate_limit): the rate-limit "
                f"guardrail blocked {', '.join(guardrail_blocked)} with no completion or block "
                "call of the worker's own and no artifact, so the run holds no answer",
            )

    @staticmethod
    def _capped(task_ids: list[str], result: AgentResult | None) -> list[str]:
        """Trim the awaited set to :data:`_MAX_AWAITED_TASKS`, recording the drop.

        Silent truncation would read as a full wait, so the overflow lands in
        ``errors``, which also stops the record promoting. A ``None`` result
        means the drop is already recorded and only the trim is wanted.
        """
        if len(task_ids) <= _MAX_AWAITED_TASKS:
            return task_ids
        dropped = len(task_ids) - _MAX_AWAITED_TASKS
        _log.warning("awaiting only %d of %d cards", _MAX_AWAITED_TASKS, len(task_ids))
        if result is not None:
            result.errors.append(
                f"too many delegated tasks: awaiting {_MAX_AWAITED_TASKS}, ignoring {dropped}"
            )
        return task_ids[:_MAX_AWAITED_TASKS]
