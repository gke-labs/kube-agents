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
"""The console transport (#10581), against a fake web console on loopback.

The fake serves the four routes the transport reads, with the console's own
request checks (the fixed marker header and a loopback Host on POSTs), so a
transport that drops either is refused here as it would be by the console.
"""
from __future__ import annotations

import http.client
import http.server
import itertools
import json
import re
import threading
import time
from typing import Any

import pytest

from kube_agents_bench import console_transport as console
from kube_agents_bench import harness

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)


class FakeConsole:
    """A web console's HTTP door: door, one streamed turn, messages, transcript."""

    def __init__(self) -> None:
        self.door = console.DOOR_GATEWAY
        self.events: list[tuple[str, Any]] = []
        self.post_status = 200
        self.post_error: dict[str, Any] | None = None
        self.messages: list[dict[str, Any]] = []
        self.transcript: list[dict[str, Any]] = []
        self.posts: list[dict[str, Any]] = []
        self.refused_posts = 0
        # Keepalive comments sent before the events, one per keepalive_gap
        # seconds, as the console does while a turn's cards run.
        self.keepalives = 0
        self.keepalive_gap = 0.0
        self.status_reads = 0
        # Set to replace the messages route's whole body (a malformed one).
        self.messages_body: Any = None

    def serve(self) -> tuple[http.server.ThreadingHTTPServer, int]:
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _json(self, status: int, body: Any) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path == "/api/status":
                    fake.status_reads += 1
                    self._json(200, {"door": fake.door} if fake.door else {})
                elif re.fullmatch(r"/api/sessions/[^/]+/messages\?after=\d+", self.path):
                    after = int(self.path.rsplit("=", 1)[1])
                    if fake.messages_body is not None:
                        self._json(200, fake.messages_body)
                    else:
                        self._json(200, {"messages": [m for m in fake.messages if m["id"] > after]})
                elif re.fullmatch(r"/api/sessions/[^/]+/transcript", self.path):
                    self._json(200, {"messages": fake.transcript})
                else:
                    self._json(404, {"error": "not_found", "detail": self.path})

            def do_POST(self) -> None:
                if (self.headers.get(console.CONSOLE_HEADER) != console.CONSOLE_HEADER_VALUE
                        or not self.headers.get("Host", "").startswith("localhost:")):
                    fake.refused_posts += 1
                    self._json(403, {"error": "missing_console_header", "detail": "not from the page"})
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.posts.append(body)
                if fake.post_status != 200:
                    self._json(fake.post_status, fake.post_error or {})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for _ in range(fake.keepalives):
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    time.sleep(fake.keepalive_gap)
                for name, data in fake.events:
                    payload = data if isinstance(data, str) else json.dumps(data)
                    self.wfile.write(f"event: {name}\ndata: {payload}\n\n".encode())
                self.wfile.flush()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        return server, server.server_address[1]


@pytest.fixture
def fake():
    f = FakeConsole()
    server, port = f.serve()
    f.port = port
    yield f
    server.shutdown()


def _ticking(step: float = 0.4):
    """A clock that advances ``step`` seconds per read: enough reads for a
    short stream inside a 5 s budget, then one report poll inside a 1 s wait."""
    ticks = itertools.count()
    return lambda: next(ticks) * step


def _reply(text: str, reply_id: int = 10) -> tuple[str, dict[str, Any]]:
    return (console.EVENT_REPLY, {"session_id": "s", "reply": text, "reply_id": reply_id})


class TestParsing:
    def test_events_split_on_blank_lines_and_join_data(self):
        lines = [": keepalive\n", "event: status\n", "data: {\"text\": \"a\"}\n", "\n",
                 "event: reply\n", "data: line one\n", "data: line two\n", "\n"]
        assert list(console.parse_sse(lines)) == [("status", '{"text": "a"}'), ("reply", "line one\nline two")]

    def test_crlf_line_endings_parse_the_same(self):
        lines = ["event: reply\r\n", 'data: {"reply": "x", "reply_id": 3}\r\n', "\r\n"]
        assert list(console.parse_sse(lines)) == [("reply", '{"reply": "x", "reply_id": 3}')]

    def test_an_event_the_stream_ends_inside_is_discarded(self):
        # Cut after its data but before the blank line that dispatches it.
        assert list(console.parse_sse(["event: reply\n", 'data: {"reply": "x"}\n'])) == []

    def test_a_reply_cut_before_its_data_is_no_reply_not_an_empty_one(self):
        # The deadline or a dropped connection between `event: reply` and
        # its data: never graded as an empty answer.
        for lines in (["event: reply\n"], ["event: reply\n", "\n"]):
            assert console.read_turn(console.parse_sse(lines)).outcome == console.OUTCOME_NO_REPLY

    def test_a_reply_event_with_empty_data_is_infrastructure(self):
        with pytest.raises(console.ConsoleUnavailable, match="no data"):
            console.read_turn([("reply", "")])

    def test_a_turn_reads_progress_ignores_deltas_and_ends_on_its_reply(self):
        turn = console.read_turn([
            ("status", json.dumps({"text": "Sending"})),
            ("step", json.dumps({"title": "kubectl get", "detail": "pods", "state": "running"})),
            ("delta", "partial text that is not JSON"),
            ("reply", json.dumps({"reply": "done", "reply_id": 7})),
            ("status", json.dumps({"text": "after the end"})),
        ])
        assert (turn.outcome, turn.reply, turn.reply_id) == (console.OUTCOME_REPLY, "done", 7)
        assert turn.status_lines == ["Sending", "kubectl get pods [running]"]

    def test_a_refused_turn_is_graded_with_the_notice_as_its_reply(self):
        turn = console.read_turn([("error", json.dumps({"error": "turn_refused", "detail": "not allowed here"}))])
        assert (turn.outcome, turn.reply, turn.error) == (console.OUTCOME_REFUSED, "not allowed here", "turn_refused")

    @pytest.mark.parametrize("code", ["gateway_not_answering", "bus_not_connected", "agent_error", "agent_busy",
                                      "turn_timeout", "turn_interrupted", "session_not_found", ""])
    def test_every_error_but_a_refusal_is_infrastructure(self, code):
        with pytest.raises(console.ConsoleUnavailable, match=code or "no error code"):
            console.read_turn([("error", json.dumps({"error": code, "detail": "x"}))])

    def test_a_reply_that_isnt_a_json_object_is_infrastructure(self):
        with pytest.raises(console.ConsoleUnavailable, match="JSON object"):
            console.read_turn([("reply", json.dumps(["not", "an", "object"]))])

    def test_a_reply_id_that_isnt_a_number_reads_as_unknown(self):
        assert console.read_turn([("reply", json.dumps({"reply": "x", "reply_id": "abc"}))]).reply_id == 0

    def test_a_stream_with_no_reply_says_so(self):
        assert console.read_turn([("status", json.dumps({"text": "x"}))]).outcome == console.OUTCOME_NO_REPLY

    def test_session_ids_have_the_consoles_shape_and_differ_per_repetition(self):
        a, b = console.session_id("run", "case", "1"), console.session_id("run", "case", "2")
        assert re.fullmatch(r"web-console-[0-9a-f]{32}", a) and a != b
        assert a == console.session_id("run", "case", "1")

    def test_a_prompt_over_the_doors_cap_is_refused(self):
        console.check_text("x" * console.MAX_TEXT_BYTES)
        with pytest.raises(ValueError, match="at most"):
            console.check_text("x" * (console.MAX_TEXT_BYTES + 1))


class TestRun:
    def test_a_console_not_on_the_gateway_door_is_refused_before_any_turn(self, fake):
        fake.door = "agent-api"
        with pytest.raises(console.ConsoleUnavailable, match="webConsole.gatewayTurns"):
            console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "0" * 32, "hi",
                        timeout=5, report_wait=0)
        assert fake.posts == []

    def test_a_status_body_that_isnt_a_json_object_is_infrastructure(self, fake, monkeypatch):
        monkeypatch.setattr(console.json, "loads", lambda body: [])
        with pytest.raises(console.ConsoleUnavailable, match="JSON object"):
            console.ConsoleClient("127.0.0.1", fake.port).door()

    def test_a_connection_cut_mid_stream_is_infrastructure(self, fake, monkeypatch):
        # The console's stream is chunked: a port-forward that drops mid-turn
        # surfaces as IncompleteRead, an HTTPException rather than an OSError.
        def cut(self):
            raise http.client.IncompleteRead(b"")

        fake.events = [_reply("never read")]
        monkeypatch.setattr(http.client.HTTPResponse, "readline", cut)
        with pytest.raises(console.ConsoleUnavailable, match="IncompleteRead"):
            console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "6" * 32, "q",
                        timeout=5, report_wait=0)

    @pytest.mark.parametrize("body", [
        {"messages": 3}, {"messages": "text"}, {"messages": ["not an object"]},
        {"messages": [{"id": "seven", "role": "assistant", "content": "x"}]},
        {"messages": [{"id": True, "role": "assistant", "content": "x"}]},
        {"messages": [{"id": 8, "role": "assistant", "content": "x", "steps": "not a list"}]},
        {"messages": [{"id": 8, "role": "assistant", "content": "x", "steps": ["not an object"]}]},
    ])
    def test_a_malformed_messages_body_is_infrastructure(self, fake, body):
        # Checked where the body is decoded, so a wrong type never reaches a
        # field read as an AttributeError or TypeError that would be graded.
        fake.events = [_reply("answered", reply_id=5)]
        fake.messages_body = body
        with pytest.raises(console.ConsoleUnavailable, match="GET /api/sessions/"):
            console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "7" * 32, "q",
                        timeout=5, report_wait=1, clock=_ticking(),
                        sleep=lambda s: None)

    def test_null_messages_read_as_none(self, fake):
        fake.events = [_reply("answered", reply_id=5)]
        fake.messages_body = {"messages": None}
        exchange = console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "8" * 32, "q",
                               timeout=5, report_wait=1, clock=_ticking(),
                               sleep=lambda s: None)
        assert exchange.reports == []

    def test_a_console_that_names_no_door_is_refused(self, fake):
        fake.door = ""
        with pytest.raises(console.ConsoleUnavailable):
            console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "0" * 32, "hi",
                        timeout=5, report_wait=0)

    def test_reports_after_the_reply_and_transcript_steps_are_collected(self, fake):
        fake.events = [("status", {"text": "Sending"}), _reply("both values: a, b", reply_id=10)]
        fake.messages = [
            {"id": 9, "role": "assistant", "content": "before the turn"},
            {"id": 11, "role": "assistant", "content": "late card result"},
            {"id": 12, "role": "user", "content": "someone else"},
        ]
        fake.transcript = [{"steps": [{"tool": "kanban_create", "title": "Create card"}, {"title": "thinking"}]}]
        now = [0.0]
        exchange = console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "1" * 32, "q",
                               timeout=5, report_wait=1, clock=lambda: now[0],
                               sleep=lambda s: now.__setitem__(0, now[0] + 10))
        assert exchange.turn.reply == "both values: a, b"
        assert [m["id"] for m in exchange.reports] == [11]
        assert console.report_id(exchange.reports[0]) == "console-11"
        assert exchange.steps == [{"tool": "kanban_create", "title": "Create card", "detail": ""}]
        assert fake.posts == [{"message": "q", "session_id": "web-console-" + "1" * 32}]
        assert fake.refused_posts == 0

    @pytest.mark.parametrize("status,code", [(409, "turn_in_progress"), (503, "agent_busy"),
                                             (403, "host_not_allowed"), (400, "invalid_session_id")])
    def test_a_refused_request_that_isnt_a_turn_refusal_is_infrastructure(self, fake, status, code):
        fake.post_status, fake.post_error = status, {"error": code, "detail": "x"}
        with pytest.raises(console.ConsoleUnavailable, match=f"HTTP {status}"):
            console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "2" * 32, "q",
                        timeout=5, report_wait=0)

    def test_a_turn_refused_before_the_stream_is_graded(self, fake):
        fake.post_status, fake.post_error = 403, {"error": "turn_refused", "detail": "not here"}
        turn = console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "2" * 32, "q",
                           timeout=5, report_wait=0).turn
        assert (turn.outcome, turn.reply) == (console.OUTCOME_REFUSED, "not here")

    def test_with_no_reply_id_nothing_past_the_turn_is_read(self, fake):
        # Reading from 0 would file the turn's own text under a delegated-task header.
        fake.events = [(console.EVENT_REPLY, {"reply": "Final answer."})]
        fake.messages = [{"id": 3, "role": "assistant", "content": "working note"},
                         {"id": 4, "role": "assistant", "content": "Final answer."}]
        exchange = console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "4" * 32, "q",
                               timeout=5, report_wait=5)
        assert exchange.turn.reply_id == 0 and exchange.reports == []

    def test_the_timeout_bounds_the_whole_turn_despite_keepalives(self, fake):
        # Each keepalive arrives well inside a socket timeout, and the reply
        # only after 1.5 s of them, past the 0.6 s budget: the turn ends with
        # no reply. No wall-clock bound is asserted (a loaded runner would
        # stretch it); without the deadline the reply would be read.
        fake.keepalives, fake.keepalive_gap = 6, 0.25
        fake.events = [_reply("too late")]
        turn = console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "5" * 32, "q",
                           timeout=0.6, report_wait=0).turn
        assert turn.outcome == console.OUTCOME_NO_REPLY

    def test_a_console_server_error_is_infrastructure(self, fake):
        fake.post_status, fake.post_error = 502, {"error": "upstream", "detail": "x"}
        with pytest.raises(console.ConsoleUnavailable, match="HTTP 502"):
            console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "3" * 32, "q",
                        timeout=5, report_wait=0)


class TestHarness:
    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, fake):
        monkeypatch.setenv("AGENT_TRANSPORT", harness.TRANSPORT_CONSOLE)
        monkeypatch.setenv("AGENT_CONSOLE_URL", f"http://localhost:{fake.port}")
        monkeypatch.setenv("AGENT_CONSOLE_REPORT_WAIT", "0")

    def test_the_report_is_the_turns_reply_then_each_late_card_report(self, fake):
        fake.events = [_reply("Here is what I found.", reply_id=5)]
        fake.messages = [{"id": 6, "role": "assistant", "content": "the late answer"}]
        result = harness._execute_console("what is running?")
        assert result.errors == [] and result.trajectory == []
        assert result.output.startswith("Here is what I found.")
        assert "the late answer" not in result.output  # report_wait 0: none read
        assert result.metadata["transport"] == harness.TRANSPORT_CONSOLE
        assert result.metadata["turn_reply"] == "Here is what I found."

    def test_late_reports_fold_in_when_the_wait_allows(self, fake, monkeypatch):
        monkeypatch.setenv("AGENT_CONSOLE_REPORT_WAIT", "0.2")
        fake.events = [_reply("Opened a card.", reply_id=5)]
        fake.messages = [{"id": 6, "role": "assistant", "content": "the late answer"}]
        result = harness._execute_console("what is running?")
        assert "Result of delegated task console-6:\nthe late answer" in result.output
        assert result.metadata["turn_reply"] == "Opened a card."

    def test_a_console_on_the_agent_api_door_is_infrastructure(self, fake):
        # The console would answer (a reply is queued), but on the agent API
        # door: the run is infrastructure for that reason, and nothing is sent.
        fake.door = "agent-api"
        fake.events = [_reply("an answer from the agent API door")]
        result = harness._execute_console("hi")
        assert result.output == "" and result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
        assert "webConsole.gatewayTurns" in result.errors[0]
        assert fake.posts == []

    @pytest.mark.parametrize("url,why", [("http://web-console.example.com:8080", "loopback"),
                                         ("http://localhost:abc", "AGENT_CONSOLE_URL"),
                                         ("http://localhost:0", "port 0")])
    def test_a_bad_console_url_is_infrastructure(self, monkeypatch, url, why):
        monkeypatch.setenv("AGENT_CONSOLE_URL", url)
        result = harness._execute_console("hi")
        assert result.output == "" and result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
        assert why in result.errors[0]

    def test_a_healthy_forwarded_run_reads_the_door_once(self, fake, monkeypatch):
        monkeypatch.delenv("AGENT_CONSOLE_URL")
        monkeypatch.setenv("AGENT_CONSOLE_PORT", str(fake.port))
        monkeypatch.setattr(harness, "_ensure_port_forward", lambda port, **kw: None)
        monkeypatch.setattr(harness, "_reset_port_forward", lambda port, **kw: pytest.fail("no reset on a healthy forward"))
        fake.events = [_reply("answered", reply_id=5)]
        assert harness._execute_console("hi").output == "answered"
        assert fake.status_reads == 1

    def test_a_stale_forward_gets_one_fresh_forward_before_the_turn(self, fake, monkeypatch):
        # The forwarded path: the first door read fails as a dead forward
        # would, the harness forwards afresh once, and the turn then runs.
        monkeypatch.delenv("AGENT_CONSOLE_URL")
        monkeypatch.setenv("AGENT_CONSOLE_PORT", str(fake.port))
        calls = []
        monkeypatch.setattr(harness, "_ensure_port_forward", lambda port, **kw: calls.append(("ensure", port, kw["service"])))
        monkeypatch.setattr(harness, "_reset_port_forward", lambda port, **kw: calls.append(("reset", port, kw["service"])))
        reads = {"n": 0}
        real_door = console.ConsoleClient.door

        def flaky_door(client):
            reads["n"] += 1
            if reads["n"] == 1:
                raise console.ConsoleUnavailable("connection refused")
            return real_door(client)

        monkeypatch.setattr(console.ConsoleClient, "door", flaky_door)
        fake.events = [_reply("answered after a fresh forward", reply_id=5)]
        result = harness._execute_console("hi")
        assert result.errors == [] and result.output == "answered after a fresh forward"
        assert calls == [("ensure", fake.port, harness._CONSOLE_DEFAULT_SERVICE),
                         ("reset", fake.port, harness._CONSOLE_DEFAULT_SERVICE)]

    def test_the_transport_is_accepted_by_name(self):
        assert harness.TRANSPORT_CONSOLE in harness._TRANSPORTS


class TestHistoryUnavailable:
    """A door-on console (#10256) refuses a tokenless history read with 403
    history_needs_login. The bench holds no login, so the turn grades on the
    stream's result, and the later reports and steps are unknown, recorded as
    such, never an infrastructure failure."""

    def test_a_refused_history_read_leaves_the_turn_graded_and_says_why(self, fake, monkeypatch):
        fake.events = [_reply("both values: alpha and beta", reply_id=5)]

        def refused(self, path):
            raise console.HistoryUnavailable(path)

        monkeypatch.setattr(console.ConsoleClient, "_rows", refused)
        exchange = console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "a" * 32, "q",
                               timeout=5, report_wait=1, clock=_ticking(), sleep=lambda s: None)
        assert exchange.turn.reply == "both values: alpha and beta"
        assert exchange.history_unavailable == console.HISTORY_NEEDS_LOGIN
        assert exchange.reports == [] and exchange.steps == []

    def test_the_door_on_403_body_is_read_as_history_needs_login(self):
        # The body doorreads.go writes: {"error": "history_needs_login", "detail": ...}.
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                data = json.dumps({"error": console.HISTORY_NEEDS_LOGIN,
                                   "detail": "Conversation history needs the ingress login; turns still work."}).encode()
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = console.ConsoleClient("127.0.0.1", server.server_address[1])
            with pytest.raises(console.HistoryUnavailable):
                client.messages("web-console-" + "b" * 32, 0)
            with pytest.raises(console.HistoryUnavailable):
                client.transcript("web-console-" + "b" * 32)
        finally:
            server.shutdown()

    def test_any_other_403_is_still_infrastructure(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                data = json.dumps({"error": "forbidden", "detail": "x"}).encode()
                self.send_response(403)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with pytest.raises(console.ConsoleUnavailable, match="HTTP 403"):
                console.ConsoleClient("127.0.0.1", server.server_address[1]).transcript("web-console-" + "c" * 32)
        finally:
            server.shutdown()


class TestSessionNotFound:
    """A gateway-door console older than its own history reads (#10256) looks
    the console's id up in Hermes, where the gateway's turn never ran, and
    answers 404 session_not_found: the history is not available, as for the
    403, never infrastructure. Any other 404 still is."""

    def _serve(self, status: int, body: dict) -> tuple[http.server.ThreadingHTTPServer, int]:
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, server.server_address[1]

    def test_a_session_not_found_is_history_unavailable(self):
        server, port = self._serve(404, {"error": console.SESSION_NOT_FOUND, "detail": "no such session"})
        try:
            client = console.ConsoleClient("127.0.0.1", port)
            for read in (lambda: client.messages("web-console-" + "d" * 32, 0), lambda: client.transcript("web-console-" + "d" * 32)):
                with pytest.raises(console.HistoryUnavailable) as got:
                    read()
                assert got.value.reason == console.SESSION_NOT_FOUND
        finally:
            server.shutdown()

    def test_any_other_404_is_still_infrastructure(self):
        server, port = self._serve(404, {"error": "not_found", "detail": "x"})
        try:
            with pytest.raises(console.ConsoleUnavailable, match="HTTP 404"):
                console.ConsoleClient("127.0.0.1", port).transcript("web-console-" + "e" * 32)
        finally:
            server.shutdown()


def test_reports_read_before_a_refused_transcript_are_kept(fake, monkeypatch):
    """/messages answers, then /transcript is refused: the late reports read so
    far are kept, and the reason says the rest (the steps) is unknown."""
    fake.events = [_reply("turn reply", reply_id=5)]
    fake.messages = [{"id": 6, "role": "assistant", "content": "a late card report"}]

    def refused(self, session):
        raise console.HistoryUnavailable(f"/api/sessions/{session}/transcript")

    monkeypatch.setattr(console.ConsoleClient, "transcript", refused)
    exchange = console.run(console.ConsoleClient("127.0.0.1", fake.port), "web-console-" + "f" * 32, "q",
                           timeout=5, report_wait=1, clock=_ticking(), sleep=lambda s: None)
    assert [m["content"] for m in exchange.reports] == ["a late card report"]
    assert exchange.steps == [] and exchange.history_unavailable == console.HISTORY_NEEDS_LOGIN


class TestHistoryToleranceIsNarrow:
    """Only a session history read tolerates the refusal, and only with the
    exact code in a JSON body: a body that isn't UTF-8, or the same refusal on
    /api/status, is infrastructure as before."""

    def _serve(self, status: int, body: bytes):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, console.ConsoleClient("127.0.0.1", server.server_address[1])

    def test_a_403_body_that_isnt_utf8_is_infrastructure(self):
        server, client = self._serve(403, b"{\"error\": \"\xc3\x28\"}")
        try:
            with pytest.raises(console.ConsoleUnavailable, match="HTTP 403"):
                client.messages("web-console-" + "1" * 32, 0)
        finally:
            server.shutdown()

    def test_the_refusal_on_api_status_is_infrastructure(self):
        server, client = self._serve(403, json.dumps({"error": console.HISTORY_NEEDS_LOGIN}).encode())
        try:
            with pytest.raises(console.ConsoleUnavailable, match="HTTP 403"):
                client.door()
        finally:
            server.shutdown()
