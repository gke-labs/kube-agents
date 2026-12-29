#!/usr/bin/env python3
"""Deterministic OpenAI-compatible mock LLM for zero-cost fleet scale testing.

Answers LiteLLM ``openaiCompatible`` completions with repeatable tool-call and
streaming SSE responses, so a kube-agents install can run its request path with
no model spend. mocks/llm/README.md has the script and its limits.
"""

from __future__ import annotations

import argparse
import json
import signal
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_MODEL_ID = "mock-fleet-scripted-v1"
DEFAULT_SSE_CHUNKS = 4
DEFAULT_SSE_DELAY_MS = 25
MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024
CHARS_PER_TOKEN_ESTIMATE = 4
MIN_TOTAL_TOKENS = 2
MS_PER_SECOND = 1000.0
MOCK_TOOL_CALL_ID = "call_mock_001"
# The one tool the script calls: its arguments are a shell command, which is
# the shape of the agent's terminal tool and of no other.
SHELL_TOOL_NAME = "terminal"
# A client that sends no request, or stops in the middle of one, holds a
# handler thread no longer than this.
REQUEST_SOCKET_TIMEOUT_S = 30
KEY_MESSAGES = "messages"
KEY_TOOLS = "tools"
LIST_OF_OBJECTS_KEYS = (KEY_MESSAGES, KEY_TOOLS)
KEY_COMMAND = "command"
KEY_ERROR = "error"
NOT_FOUND_MESSAGE = "not found"
ENCODING_UTF8 = "utf-8"
HEADER_CONNECTION = "Connection"
CONNECTION_CLOSE = "close"
HEADER_TRANSFER_ENCODING = "Transfer-Encoding"
ROLE_TOOL = "tool"
PROMPT_ROLES = ("system", "user")
HEALTH_PATH = "/healthz"
MODELS_PATH = "/v1/models"
COMPLETIONS_PATH = "/v1/chat/completions"
STATS_PATH = "/admin/stats"
AUDIT_SKILL_MARKER = "fleet-audit"
INCIDENT_MARKER = "incident"
CONTENT_TYPE_JSON = "application/json"
CONTENT_TYPE_SSE = "text/event-stream"
SSE_DONE_FRAME = b"data: [DONE]\n\n"
AUDIT_TOOL_COMMAND = "kubectl get deploy,sts,ds,cronjob -A --chunk-size=500 -o json | head -c 4096"
INCIDENT_TOOL_COMMAND = "kubectl get events -A --chunk-size=500 -o json | head -c 4096"
READY_LINE_PREFIX = "listening on "


class MockLLMState:
    """Thread-safe configuration and request counters for the scripted LLM."""

    def __init__(self, sse_delay_ms: int = DEFAULT_SSE_DELAY_MS) -> None:
        self.sse_delay_ms = sse_delay_ms
        self._lock = threading.Lock()
        self.requests = 0
        self.stream_requests = 0
        self.tool_call_turns = 0
        self.prompt_chars_total = 0

    def record(self, *, streaming: bool, tool_call: bool, prompt_chars: int) -> None:
        with self._lock:
            self.requests += 1
            if streaming:
                self.stream_requests += 1
            if tool_call:
                self.tool_call_turns += 1
            self.prompt_chars_total += prompt_chars

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "requests": self.requests,
                "stream_requests": self.stream_requests,
                "tool_call_turns": self.tool_call_turns,
                "prompt_chars_total": self.prompt_chars_total,
            }


def validate_payload(payload: dict[str, Any]) -> str | None:
    """Return why the request is not a chat completion, or None when it is one."""
    for key in LIST_OF_OBJECTS_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            return f"{key} must be a list"
        if not all(isinstance(entry, dict) for entry in value):
            return f"each entry of {key} must be an object"
    return None


def _offers_shell_tool(tools: list[dict[str, Any]]) -> bool:
    for entry in tools:
        function = entry.get("function")
        if isinstance(function, dict) and function.get("name") == SHELL_TOOL_NAME:
            return True
    return False


def decide_response(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]] | None]:
    """Choose a deterministic assistant reply or tool call from message history.

    The payload has passed validate_payload. The script calls the terminal
    tool one time, before any tool result; a request that does not offer that
    tool gets the text reply, because the script knows the arguments of no
    other tool.
    """
    messages = payload.get(KEY_MESSAGES) or []
    tools = payload.get(KEY_TOOLS) or []
    has_tool_result = any(m.get("role") == ROLE_TOOL for m in messages)
    joined = "\n".join(
        str(m.get("content") or "") for m in messages if m.get("role") in PROMPT_ROLES
    ).lower()

    if not has_tool_result and _offers_shell_tool(tools):
        # A prompt with both markers, or with neither, gets the audit command.
        incident_only = INCIDENT_MARKER in joined and AUDIT_SKILL_MARKER not in joined
        cmd = INCIDENT_TOOL_COMMAND if incident_only else AUDIT_TOOL_COMMAND
        return "", [
            {
                "id": MOCK_TOOL_CALL_ID,
                "type": "function",
                "function": {
                    "name": SHELL_TOOL_NAME,
                    "arguments": json.dumps({KEY_COMMAND: cmd}),
                },
            }
        ]

    if AUDIT_SKILL_MARKER in joined:
        return (
            "Audit sweep completed deterministically against mock fleet. "
            "All paginated collector checks finished with zero truncation errors.",
            None,
        )
    if INCIDENT_MARKER in joined:
        return (
            "Incident triage completed against mock fleet. Checked recent Warning events "
            "and verified remediation PR status.",
            None,
        )
    return "Mock fleet status verified: all virtual clusters reachable and healthy.", None


def split_reply(text: str) -> list[str]:
    """Split a reply into DEFAULT_SSE_CHUNKS pieces, or one per character when it is shorter."""
    count = min(DEFAULT_SSE_CHUNKS, len(text))
    bounds = [len(text) * i // count for i in range(count + 1)] if count else []
    return [text[start:end] for start, end in zip(bounds, bounds[1:])]


def make_handler(
    state: MockLLMState, socket_timeout_s: float = REQUEST_SOCKET_TIMEOUT_S
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = socket_timeout_s

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj).encode(ENCODING_UTF8)
            self.send_response(code)
            self.send_header("Content-Type", CONTENT_TYPE_JSON)
            self.send_header("Content-Length", str(len(raw)))
            if self.close_connection:
                self.send_header(HEADER_CONNECTION, CONNECTION_CLOSE)
            self.end_headers()
            self.wfile.write(raw)

        def _refuse_unread(self, code: int, reason: str) -> None:
            """Answer a request whose body was not read, then end the connection.

            On a kept-alive connection the unread body would be parsed as the
            next request.
            """
            self.close_connection = True
            self._send_json(code, {KEY_ERROR: reason})

        def do_GET(self) -> None:  # noqa: N802
            if self.path == HEALTH_PATH:
                self._send_json(HTTPStatus.OK, {"status": "ok"})
            elif self.path == MODELS_PATH:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "object": "list",
                        "data": [{"id": DEFAULT_MODEL_ID, "object": "model"}],
                    },
                )
            elif self.path == STATS_PATH:
                self._send_json(HTTPStatus.OK, state.snapshot())
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {KEY_ERROR: NOT_FOUND_MESSAGE})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != COMPLETIONS_PATH:
                self._refuse_unread(HTTPStatus.NOT_FOUND, NOT_FOUND_MESSAGE)
                return
            if self.headers.get(HEADER_TRANSFER_ENCODING):
                # The server reads a body by its length only; a chunked body
                # would stay on the connection.
                self._refuse_unread(HTTPStatus.LENGTH_REQUIRED, "send the body with a Content-Length")
                return
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError:
                self._refuse_unread(HTTPStatus.BAD_REQUEST, "invalid Content-Length")
                return
            if length < 0 or length > MAX_REQUEST_BODY_BYTES:
                self._refuse_unread(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                    if length > MAX_REQUEST_BODY_BYTES
                    else HTTPStatus.BAD_REQUEST,
                    "request body length out of bounds",
                )
                return
            body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(body.decode(ENCODING_UTF8))
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {KEY_ERROR: str(exc)})
                return
            if not isinstance(payload, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {KEY_ERROR: "request body must be a JSON object"})
                return
            problem = validate_payload(payload)
            if problem:
                self._send_json(HTTPStatus.BAD_REQUEST, {KEY_ERROR: problem})
                return

            model = str(payload.get("model") or DEFAULT_MODEL_ID)
            streaming = bool(payload.get("stream"))
            text, tool_calls = decide_response(payload)
            prompt_chars = len(body)
            state.record(streaming=streaming, tool_call=bool(tool_calls), prompt_chars=prompt_chars)
            now = int(time.time())
            completion_id = f"chatcmpl-mock-{now}"

            if not streaming:
                message: dict[str, Any] = {"role": "assistant", "content": text or None}
                finish_reason = "stop"
                if tool_calls:
                    message["tool_calls"] = tool_calls
                    finish_reason = "tool_calls"
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "id": completion_id,
                        "object": "chat.completion",
                        "created": now,
                        "model": model,
                        "choices": [
                            {"index": 0, "message": message, "finish_reason": finish_reason}
                        ],
                        "usage": {
                            "prompt_tokens": max(1, prompt_chars // CHARS_PER_TOKEN_ESTIMATE),
                            "completion_tokens": max(1, len(text) // CHARS_PER_TOKEN_ESTIMATE),
                            "total_tokens": max(
                                MIN_TOTAL_TOKENS,
                                (prompt_chars + len(text)) // CHARS_PER_TOKEN_ESTIMATE,
                            ),
                        },
                    },
                )
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", CONTENT_TYPE_SSE)
            self.send_header("Cache-Control", "no-cache")
            self.send_header(HEADER_CONNECTION, CONNECTION_CLOSE)
            self.end_headers()
            # The stream has no length, so the end of the connection ends it.
            self.close_connection = True
            delay_s = max(0, state.sse_delay_ms) / MS_PER_SECOND
            if tool_calls:
                indexed_calls = [{"index": idx, **call} for idx, call in enumerate(tool_calls)]
                chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": now,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "tool_calls": indexed_calls},
                            "finish_reason": "tool_calls",
                        }
                    ],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode(ENCODING_UTF8))
                self.wfile.flush()
                self.wfile.write(SSE_DONE_FRAME)
                self.wfile.flush()
                return

            parts = split_reply(text)
            for idx, piece in enumerate(parts):
                if delay_s > 0:
                    time.sleep(delay_s)
                delta: dict[str, Any] = {"content": piece}
                if idx == 0:
                    delta["role"] = "assistant"
                finish = "stop" if idx == len(parts) - 1 else None
                chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": now,
                    "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode(ENCODING_UTF8))
                self.wfile.flush()
            self.wfile.write(SSE_DONE_FRAME)
            self.wfile.flush()

    return Handler


def make_sigterm_handler(server: ThreadingHTTPServer) -> Callable[[int, object], None]:
    """Return a handler that ends serve_forever on SIGTERM, which is how a pod is stopped.

    The handler raises nothing: Python runs it in whatever frame the main thread
    is in, and an exception raised inside a weakref callback or a finalizer is
    printed and dropped, which leaves the server running. shutdown() waits for
    serve_forever to return, so the thread that serves cannot call it itself.
    """

    def _stop_on_sigterm(signum: int, frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    return _stop_on_sigterm


def main() -> None:
    parser = argparse.ArgumentParser(description="Scripted mock OpenAI Chat Completions server")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--sse-delay-ms", type=int, default=DEFAULT_SSE_DELAY_MS)
    args = parser.parse_args()

    state = MockLLMState(sse_delay_ms=args.sse_delay_ms)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    try:
        signal.signal(signal.SIGTERM, make_sigterm_handler(server))
        host, port = server.server_address[0], server.server_address[1]
        print(f"{READY_LINE_PREFIX}{host}:{port}", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
