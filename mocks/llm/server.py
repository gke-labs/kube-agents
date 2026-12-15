#!/usr/bin/env python3
"""Deterministic OpenAI-compatible mock LLM for zero-cost fleet scale testing.

Routes LiteLLM ``openaiCompatible`` completions to repeatable tool-call and
streaming SSE responses so real kube-agents pods (sandbox, credential-proxy,
Envoy, NATS, SQLite ledger) execute production workloads at $0 model spend.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
DEFAULT_MODEL_ID = "mock-fleet-scripted-v1"
DEFAULT_SSE_CHUNKS = 4
DEFAULT_SSE_DELAY_MS = 25
MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024
CHARS_PER_TOKEN_ESTIMATE = 4
MIN_TOTAL_TOKENS = 2
MS_PER_SECOND = 1000.0
MOCK_TOOL_CALL_ID = "call_mock_001"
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


def decide_response(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]] | None]:
    """Choose a deterministic assistant reply or tool call from message history."""
    messages = payload.get("messages") or []
    tools = payload.get("tools") or []
    has_tool_result = any(m.get("role") == "tool" for m in messages if isinstance(m, dict))
    joined = "\n".join(
        str(m.get("content") or "")
        for m in messages
        if isinstance(m, dict) and m.get("role") in ("system", "user")
    ).lower()

    if tools and not has_tool_result:
        tool_name = None
        for entry in tools:
            fn = (entry.get("function") or {}) if isinstance(entry, dict) else {}
            if fn.get("name"):
                tool_name = str(fn["name"])
                break
        if tool_name:
            cmd = (
                AUDIT_TOOL_COMMAND
                if AUDIT_SKILL_MARKER in joined
                else (INCIDENT_TOOL_COMMAND if INCIDENT_MARKER in joined else AUDIT_TOOL_COMMAND)
            )
            return "", [
                {
                    "id": MOCK_TOOL_CALL_ID,
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "arguments": json.dumps({"command": cmd}),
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


def make_handler(state: MockLLMState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", CONTENT_TYPE_JSON)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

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
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != COMPLETIONS_PATH:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
                return
            if length < 0 or length > MAX_REQUEST_BODY_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                    if length > MAX_REQUEST_BODY_BYTES
                    else HTTPStatus.BAD_REQUEST,
                    {"error": "request body length out of bounds"},
                )
                return
            body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if not isinstance(payload, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "request body must be a JSON object"})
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
            self.send_header("Connection", "close")
            self.end_headers()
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
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.flush()
                self.wfile.write(SSE_DONE_FRAME)
                self.wfile.flush()
                return

            step = max(1, len(text) // DEFAULT_SSE_CHUNKS)
            parts = [text[i : i + step] for i in range(0, len(text), step)]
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
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(SSE_DONE_FRAME)
            self.wfile.flush()

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Scripted mock OpenAI Chat Completions server")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--sse-delay-ms", type=int, default=DEFAULT_SSE_DELAY_MS)
    args = parser.parse_args()

    state = MockLLMState(sse_delay_ms=args.sse_delay_ms)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
