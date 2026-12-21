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
the console sends turns to the gateway, the streamed turn, the poll for the
agent's later messages on the session, which is how a card that outlives the
turn's wait reports, and the transcript read), the classification of how a
turn ended, and one exchange. Only a ``turn_refused`` is graded without a
reply; every other error is infrastructure. Environment, the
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

# The one error a graded run can end on: the gateway refused the turn, and its
# notice is the reply (#9983), which may be a case's expected answer. Every
# other code the console sends is a fault of the console, the bus, Hermes or
# the harness's own request (agent_error, agent_busy, turn_timeout,
# turn_interrupted, session_not_found, gateway_not_answering,
# bus_not_connected, host_not_allowed, missing_console_header, ...), so it is
# infrastructure and never graded.
REFUSED_ERROR = "turn_refused"

# How a turn ended.
OUTCOME_REPLY = "reply"
OUTCOME_REFUSED = "refused"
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

    Per the SSE format: multiple ``data:`` lines join with newlines, a blank
    line dispatches the event, comment lines (``:``) are skipped, an event
    with no data is not dispatched, and an event the input ends inside (no
    blank line after it) is discarded. So a stream cut between ``event:
    reply`` and its ``data:``, by the deadline or a dropped connection, yields
    no reply rather than an empty one.
    """
    event, data = "", []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            if data:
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

    A stream that ends with neither is ``no_reply``. An error other than
    ``turn_refused`` raises :class:`ConsoleUnavailable`: only a refusal is graded.
    """
    turn = Turn(outcome=OUTCOME_NO_REPLY)
    for name, data in events:
        if name in (EVENT_STATUS, EVENT_STEP):
            turn.status_lines.append(_progress_line(name, data))
            continue
        if name not in (EVENT_REPLY, EVENT_ERROR):
            continue
        if not data.strip():
            raise ConsoleUnavailable(f"console sent a {name} event with no data")
        try:
            body = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ConsoleUnavailable(f"console sent a {name} event that isn't JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise ConsoleUnavailable(f"console sent a {name} event that isn't a JSON object")
        if name == EVENT_REPLY:
            turn.outcome = OUTCOME_REPLY
            turn.reply = str(body.get("reply", ""))
            try:
                turn.reply_id = int(body.get("reply_id") or 0)
            except (TypeError, ValueError):
                turn.reply_id = 0
            return turn
        code, detail = str(body.get("error", "")), str(body.get("detail", ""))
        if code != REFUSED_ERROR:
            raise ConsoleUnavailable(f"console turn failed: {code or 'no error code'}: {detail}")
        turn.outcome, turn.reply, turn.error, turn.detail = OUTCOME_REFUSED, detail, code, detail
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


# How often, after a turn's reply, the session is read for the agent's later
# messages while AGENT_CONSOLE_REPORT_WAIT runs.
REPORT_POLL_SECONDS = 5.0

# How long one read of the console may block: a status, messages or
# transcript GET, and each line of a turn's stream (the console sends
# keepalives well inside this while a turn's cards run).
REQUEST_TIMEOUT_SECONDS = 30.0


#: The error code a door-on console answers a history read with when the
#: request carries no ingress login (#10256's doorreads.go): turns still work,
#: as the shared principal, but the session's history is listed to nobody.
HISTORY_NEEDS_LOGIN = "history_needs_login"
#: The error code a console answers a history read with for a session it can't
#: find: a gateway-door console older than #10256 looks the console's own id up
#: in Hermes, where the gateway's turn never ran.
SESSION_NOT_FOUND = "session_not_found"


class HistoryUnavailable(Exception):
    """A history read that can't be answered for the bench: refused for want of
    an ingress login (HISTORY_NEEDS_LOGIN), or, on a gateway-door console older
    than its own history reads, not found (SESSION_NOT_FOUND). The session's
    later messages and transcript aren't available. Not infrastructure: the
    turn itself is unaffected."""

    def __init__(self, path: str, reason: str = HISTORY_NEEDS_LOGIN) -> None:
        super().__init__(path)
        self.reason = reason


class ConsoleClient:
    """The web console's HTTP door at ``host:port`` (a local port-forward)."""

    def __init__(self, host: str, port: int, *, timeout: float = REQUEST_TIMEOUT_SECONDS) -> None:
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
        except (OSError, http.client.HTTPException) as exc:
            raise ConsoleUnavailable(f"GET {path}: {exc!r}") from exc
        finally:
            conn.close()
        if resp.status == 403:
            try:
                code = json.loads(body).get("error")
            except (json.JSONDecodeError, AttributeError):
                code = None
            if code == HISTORY_NEEDS_LOGIN:
                raise HistoryUnavailable(path)
        if resp.status == 404:
            # A console that sends turns through the gateway door but predates
            # its own history reads there looks the session up in Hermes by
            # the console's id, while the turn ran in the gateway's session:
            # not found. The history is not available, as above.
            try:
                code = json.loads(body).get("error")
            except (json.JSONDecodeError, AttributeError):
                code = None
            if code == SESSION_NOT_FOUND:
                raise HistoryUnavailable(path, SESSION_NOT_FOUND)
        if resp.status != 200:
            raise ConsoleUnavailable(f"GET {path}: HTTP {resp.status}: {body[:200]!r}")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ConsoleUnavailable(f"GET {path}: not JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ConsoleUnavailable(f"GET {path}: not a JSON object")
        return parsed

    def door(self) -> str:
        """The door ``/api/status`` names, or "" from a console that names none."""
        return str(self._get_json("/api/status").get("door", ""))

    def stream_turn(self, session: str, text: str, timeout: float,
                    clock: Callable[[], float] = time.monotonic) -> Turn:
        """One turn on ``session`` through ``POST /api/chat/stream``, within ``timeout`` seconds in all.

        The console relays keepalives while a turn's cards run, so a socket
        timeout alone never ends a slow turn; the deadline is checked on every
        line read, and a turn past it ends as ``no_reply``. A response other
        than 200 is infrastructure unless it is a ``turn_refused``.
        """
        payload = json.dumps({"message": text, "session_id": session})
        deadline = clock() + timeout
        conn = self._connection(min(timeout, self.timeout) if timeout > 0 else self.timeout)
        try:
            conn.request("POST", "/api/chat/stream", body=payload, headers=self._headers(post=True))
            resp = conn.getresponse()
            if resp.status != 200:
                body = resp.read()
                try:
                    err = json.loads(body)
                except json.JSONDecodeError:
                    err = {}
                if isinstance(err, dict) and err.get("error") == REFUSED_ERROR:
                    return read_turn([(EVENT_ERROR, json.dumps(err))])
                raise ConsoleUnavailable(f"POST /api/chat/stream: HTTP {resp.status}: {body[:200]!r}")

            def lines() -> Iterator[str]:
                for raw in iter(resp.readline, b""):
                    if clock() > deadline:
                        return
                    yield raw.decode("utf-8", "replace")

            return read_turn(parse_sse(lines()))
        except (OSError, http.client.HTTPException) as exc:
            # A connection dropped mid-stream (the console's stream is
            # chunked, so a cut shows as IncompleteRead) is infrastructure.
            raise ConsoleUnavailable(f"POST /api/chat/stream: {exc!r}") from exc
        finally:
            conn.close()

    def _rows(self, path: str) -> list[dict[str, Any]]:
        """A body's ``messages``: a list of objects, ``null`` or absent read as none.

        Each row's ``id`` must be an integer and its ``steps``, if any, a list
        of objects, so nothing past this point reads a field of the wrong type.
        Anything else is infrastructure.
        """
        rows = self._get_json(path).get("messages")
        if rows is None:
            return []
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ConsoleUnavailable(f"GET {path}: messages is not a list of objects")
        for row in rows:
            row_id, steps = row.get("id", 0), row.get("steps")
            if isinstance(row_id, bool) or not isinstance(row_id, int):
                raise ConsoleUnavailable(f"GET {path}: a message id is not an integer")
            if steps is not None and (not isinstance(steps, list) or not all(isinstance(st, dict) for st in steps)):
                raise ConsoleUnavailable(f"GET {path}: a message's steps are not a list of objects")
        return rows

    def messages(self, session: str, after: int) -> list[dict[str, Any]]:
        """Messages on ``session`` with an ID above ``after``, oldest first."""
        return self._rows(f"/api/sessions/{urllib.parse.quote(session)}/messages?after={after}")

    def transcript(self, session: str) -> list[dict[str, Any]]:
        """The session's transcript rows, oldest first."""
        return self._rows(f"/api/sessions/{urllib.parse.quote(session)}/transcript")


@dataclasses.dataclass
class Exchange:
    """One case's turn and what followed it on the console session."""

    session: str
    turn: Turn
    reports: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    steps: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    #: "" when the session's history was read, else why it wasn't
    #: (HISTORY_NEEDS_LOGIN): later card reports and tool steps are then
    #: unknown, not absent.
    history_unavailable: str = ""


def run(
    client: ConsoleClient,
    session: str,
    text: str,
    *,
    timeout: float,
    report_wait: float,
    poll_interval: float = REPORT_POLL_SECONDS,
    door: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Exchange:
    """Send one turn, then collect card reports that arrive after it.

    ``door``, when the caller has just read it, saves a second status read.

    The console must name the gateway door first: a console still on the agent
    API door would run the turn without the console-origin card wait, and a
    run graded there would say nothing about the console's gateway turns.
    After a reply, the agent's later messages on the session (above the
    reply's ID) are polled for up to ``report_wait`` seconds: when a card
    outlives the turn's own wait, its result comes back as a later assistant
    message, as the page shows it. The transcript's tool steps are read last.
    """
    check_text(text)
    if door is None:
        door = client.door()
    if door != DOOR_GATEWAY:
        raise ConsoleUnavailable(
            f"the web console sends turns through {door or 'an unnamed door'!r}, not {DOOR_GATEWAY!r}: "
            "the console transport needs webConsole.gatewayTurns on"
        )
    exchange = Exchange(session=session, turn=client.stream_turn(session, text, timeout, clock=clock))
    # Without the reply's own message ID there is no telling the reply from
    # what came after it, so nothing is read past the turn: reading from 0
    # would file the turn's own text under a delegated-task header.
    # A door-on console lists a session's history only to a logged-in reader
    # (#10256), and the bench holds no login: a refused read leaves the later
    # reports and the steps unknown, and the turn is graded as it stands.
    try:
        if exchange.turn.outcome == OUTCOME_REPLY and exchange.turn.reply_id > 0:
            seen, deadline = exchange.turn.reply_id, clock() + report_wait
            while clock() < deadline:
                for message in client.messages(session, seen):
                    seen = max(seen, message.get("id", 0))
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
    except HistoryUnavailable as exc:
        exchange.history_unavailable = exc.reason
    return exchange


def report_id(message: dict[str, Any]) -> str:
    """A later message's section ID. The console names no card on the agent's
    own messages, so it is named by its message ID, as the Slack transport
    names a post by its timestamp."""
    return f"console-{message.get('id', '')}"
