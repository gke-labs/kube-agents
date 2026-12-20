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
"""The console transport behind ``AGENT_TRANSPORT=console`` (#10581).

The harness hands a case's prompt to the agent the way a person does in the
web console: one ``POST /api/chat/stream`` on the console's own HTTP door,
reached by ``kubectl port-forward`` like every console user. With
``webConsole.gatewayTurns`` on, the console sends the turn to the A2A gateway's
console door (``chat.console.<conversation>.in``) under its own bus identity,
and the hermes-bridge treats it as a console turn: it waits in the turn for
the kanban cards it files and, with several, gives the model a synthesis turn
(``a2a/hermes-bridge/route.go`` ``isConsoleOrigin``). That reply is what a
console user reads, so it is what a verifier grades.

The harness holds no credential for this. The console has no login of its
own: its boundary is the port-forward (pods/portforward on the namespace),
the access the ``api`` transport already needs. ``X-Kube-Agents-Console: 1``
is a fixed marker the console's own page sends so that another origin can't
post a turn without a CORS preflight (``requireConsoleRequest``); it is not a
secret. The turn runs as the console's shared principal (``nats:console``) at
``read``, as any port-forwarded console user's does.

This module is the door half: the HTTP calls (the status read that confirms
the console sends turns to the gateway, the streamed turn, the message poll
for card reports that outlive the turn, and the transcript read), the
classification of how a turn ended, and one exchange. Environment, the
port-forward and the mapping onto ``AgentResult`` stay in
:mod:`kube_agents_bench.harness`.

What it does not carry: a full tool-call trace. The inject transport reads
that through the inject door's read route, which serves only ``inject:``
conversations (``injectConversationKey``). The console's transcript gives each
step's tool name and a short argument preview, which goes into the result's
metadata, not its trajectory: a case that checks a worker's tool calls
fails here rather than passing on a preview, as on the Slack transport.
"""
from __future__ import annotations

import dataclasses
import hashlib
import http.client
import json
import time
import urllib.parse
from typing import Any, Callable, Iterable, Iterator

# The web console's Service and port, as the chart renders them
# (charts/kube-agents/templates/web-console.yaml).
SERVICE = "svc/kube-agents-web-console"
SERVICE_PORT = 8080

# The console's fixed request marker (a2a/cmd/web-console/main.go consoleHeader
# and consoleHeaderValue; the page sends the same literal). Not a credential.
CONSOLE_HEADER = "X-Kube-Agents-Console"
CONSOLE_HEADER_VALUE = "1"

# A console session ID: the prefix and 32 hex digits (sessionIDPattern).
SESSION_PREFIX = "web-console-"

# The console door's text cap (16 KiB, against the inject door's 64K runes).
MAX_TEXT_BYTES = 16 * 1024

# /api/status names the door the console sends turns through (#9983):
# "gateway" with webConsole.gatewayTurns on, "agent-api" otherwise.
DOOR_GATEWAY = "gateway"

# The stream's events (a2a/cmd/web-console/stream.go). ``status`` and ``step``
# lines are the turn's progress; ``delta`` is reply text as it streams, which
# the final ``reply`` event carries whole, so it is not read here.
EVENT_STATUS = "status"
EVENT_STEP = "step"
EVENT_REPLY = "reply"
EVENT_ERROR = "error"

# Error codes that say the console or the bus failed, not the agent: graded
# runs never see these (#9983). ``turn_refused`` is not here: a refusal carries
# the gateway's notice as the reply and may be a case's expected answer.
INFRA_ERRORS = frozenset({"gateway_not_answering", "bus_not_connected"})
REFUSED_ERROR = "turn_refused"

# How a turn ended.
OUTCOME_REPLY = "reply"
OUTCOME_REFUSED = "refused"
OUTCOME_ERROR = "error"
OUTCOME_NO_REPLY = "no_reply"


def session_id(run_id: str, case_id: str, repetition: str) -> str:
    """A fresh console session per case and repetition, the shape the page mints.

    A conversation whose turn was abandoned keeps running and would steer the
    next message sent on it (#10021), so no two runs share one.
    """
    digest = hashlib.sha256(f"{run_id}\x00{case_id}\x00{repetition}".encode()).hexdigest()
    return SESSION_PREFIX + digest[:32]


def check_text(text: str) -> None:
    """Refuse a prompt the console door would cut, naming the cap."""
    size = len(text.encode())
    if size > MAX_TEXT_BYTES:
        raise ValueError(f"the prompt is {size} bytes; the console door takes at most {MAX_TEXT_BYTES}")


class ConsoleUnavailable(RuntimeError):
    """The console, or the bus behind it, failed: infrastructure, never graded."""


def parse_sse(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    """``(event, data)`` for each server-sent event in ``lines``.

    Multiple ``data:`` lines join with newlines, a blank line ends an event,
    and comment lines (``:``) are skipped, per the SSE format.
    """
    event, data = "", []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            if data or event:
                yield event or "message", "\n".join(data)
            event, data = "", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if data or event:
        yield event or "message", "\n".join(data)


@dataclasses.dataclass
class Turn:
    """One streamed turn: its status lines and how it ended."""

    outcome: str
    reply: str = ""
    reply_id: int = 0
    status_lines: list[str] = dataclasses.field(default_factory=list)
    error: str = ""
    detail: str = ""


def read_turn(events: Iterable[tuple[str, str]]) -> Turn:
    """Fold a turn's events: progress lines, then one reply or one error.

    A stream that ends with neither is ``no_reply``. An error whose code is a
    console or bus failure raises :class:`ConsoleUnavailable`.
    """
    turn = Turn(outcome=OUTCOME_NO_REPLY)
    for name, data in events:
        if name in (EVENT_STATUS, EVENT_STEP):
            turn.status_lines.append(_progress_line(name, data))
            continue
        if name not in (EVENT_REPLY, EVENT_ERROR):
            continue
        try:
            body = json.loads(data) if data else {}
        except json.JSONDecodeError as exc:
            raise ConsoleUnavailable(f"console sent a {name} event that isn't JSON: {exc}") from exc
        if name == EVENT_REPLY:
            turn.outcome = OUTCOME_REPLY
            turn.reply = str(body.get("reply", ""))
            turn.reply_id = int(body.get("reply_id") or 0)
            return turn
        if name == EVENT_ERROR:
            code, detail = str(body.get("error", "")), str(body.get("detail", ""))
            if code in INFRA_ERRORS:
                raise ConsoleUnavailable(f"console turn failed: {code}: {detail}")
            turn.error, turn.detail = code, detail
            if code == REFUSED_ERROR:
                turn.outcome, turn.reply = OUTCOME_REFUSED, detail
            else:
                turn.outcome = OUTCOME_ERROR
            return turn
    return turn


def _progress_line(name: str, data: str) -> str:
    """A progress event as one line: a status's text, or a step's title and state.

    A step event repeats once per state change (running, then done or failed)
    under one ID; each change is kept, so the line count is not a step count.
    """
    try:
        body = json.loads(data)
    except json.JSONDecodeError:
        return data.strip()
    if not isinstance(body, dict):
        return data.strip()
    if name == EVENT_STEP:
        return " ".join(filter(None, [str(body.get("title", "")), str(body.get("detail", "")),
                                      f"[{body.get('state')}]" if body.get("state") else ""]))
    return str(body.get("text", "")).strip()


class ConsoleClient:
    """The web console's HTTP door at ``host:port`` (a local port-forward)."""

    def __init__(self, host: str, port: int, *, timeout: float = 30.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout

    def _connection(self, timeout: float) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def _headers(self, *, post: bool) -> dict[str, str]:
        # A loopback Host: the console refuses any other (requireLocalHost).
        headers = {"Host": f"localhost:{self.port}"}
        if post:
            headers.update({CONSOLE_HEADER: CONSOLE_HEADER_VALUE, "Content-Type": "application/json"})
        return headers

    def _get_json(self, path: str) -> dict[str, Any]:
        conn = self._connection(self.timeout)
        try:
            conn.request("GET", path, headers=self._headers(post=False))
            resp = conn.getresponse()
            body = resp.read()
        except OSError as exc:
            raise ConsoleUnavailable(f"GET {path}: {exc}") from exc
        finally:
            conn.close()
        if resp.status != 200:
            raise ConsoleUnavailable(f"GET {path}: HTTP {resp.status}: {body[:200]!r}")
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise ConsoleUnavailable(f"GET {path}: not JSON: {exc}") from exc

    def door(self) -> str:
        """The door ``/api/status`` names, or "" from a console that names none."""
        return str(self._get_json("/api/status").get("door", ""))

    def stream_turn(self, session: str, text: str, timeout: float) -> Turn:
        """One turn on ``session`` through ``POST /api/chat/stream``."""
        payload = json.dumps({"message": text, "session_id": session})
        conn = self._connection(timeout)
        try:
            conn.request("POST", "/api/chat/stream", body=payload, headers=self._headers(post=True))
            resp = conn.getresponse()
            if resp.status != 200:
                body = resp.read()
                try:
                    err = json.loads(body)
                except json.JSONDecodeError:
                    err = {}
                code = str(err.get("error", ""))
                if code and code not in INFRA_ERRORS and resp.status < 500:
                    # A refusal the agent's side made (a busy thread, a
                    # refused turn): graded as how the turn ended.
                    return read_turn([(EVENT_ERROR, json.dumps(err))])
                raise ConsoleUnavailable(f"POST /api/chat/stream: HTTP {resp.status}: {body[:200]!r}")
            lines = (raw.decode("utf-8", "replace") for raw in iter(resp.readline, b""))
            return read_turn(parse_sse(lines))
        except OSError as exc:
            raise ConsoleUnavailable(f"POST /api/chat/stream: {exc}") from exc
        finally:
            conn.close()

    def messages(self, session: str, after: int) -> list[dict[str, Any]]:
        """Messages on ``session`` with an ID above ``after``, oldest first."""
        path = f"/api/sessions/{urllib.parse.quote(session)}/messages?after={after}"
        return list(self._get_json(path).get("messages") or [])

    def transcript(self, session: str) -> list[dict[str, Any]]:
        """The session's transcript rows, oldest first."""
        return list(self._get_json(f"/api/sessions/{urllib.parse.quote(session)}/transcript").get("messages") or [])


@dataclasses.dataclass
class Exchange:
    """One case's turn and what followed it on the console session."""

    session: str
    turn: Turn
    reports: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    steps: list[dict[str, Any]] = dataclasses.field(default_factory=list)


def run(
    client: ConsoleClient,
    session: str,
    text: str,
    *,
    timeout: float,
    report_wait: float,
    poll_interval: float = 5.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Exchange:
    """Send one turn, then collect card reports that arrive after it.

    The console must name the gateway door first: a console still on the agent
    API door would run the turn without the console-origin card wait, and a
    run graded there would say nothing about the console's gateway turns.
    After a reply, assistant messages above the reply's ID are polled for up
    to ``report_wait`` seconds; a card that outlives the turn's own wait
    reports that way, as it does on the page. The transcript's tool steps are
    read last.
    """
    check_text(text)
    door = client.door()
    if door != DOOR_GATEWAY:
        raise ConsoleUnavailable(
            f"the web console sends turns through {door or 'an unnamed door'!r}, not {DOOR_GATEWAY!r}: "
            "the console transport needs webConsole.gatewayTurns on"
        )
    exchange = Exchange(session=session, turn=client.stream_turn(session, text, timeout))
    if exchange.turn.outcome == OUTCOME_REPLY:
        seen, deadline = exchange.turn.reply_id, clock() + report_wait
        while clock() < deadline:
            for message in client.messages(session, seen):
                seen = max(seen, int(message.get("id") or 0))
                if message.get("role") == "assistant" and str(message.get("content", "")).strip():
                    exchange.reports.append(message)
            if clock() >= deadline:
                break
            sleep(min(poll_interval, max(0.0, deadline - clock())))
    exchange.steps = [
        {"tool": step.get("tool", ""), "title": step.get("title", ""), "detail": step.get("detail", "")}
        for row in client.transcript(session)
        for step in (row.get("steps") or [])
        if step.get("tool")
    ]
    return exchange


def report_task_id(message: dict[str, Any]) -> str:
    """The card a report belongs to, or a stand-in named by the message ID."""
    card = message.get("card") or {}
    return str(card.get("task_id") or f"console-{message.get('id', '')}")
