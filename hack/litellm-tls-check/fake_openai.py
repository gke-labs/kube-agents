"""A fake OpenAI-compatible model server over HTTPS, for check.py.

It answers POST /v1/chat/completions the way a vLLM server does, streamed or
not, and picks its answer from a scenario marker anywhere in the request body
(the marker reaches it inside the user message LiteLLM translated):

- ``SCENARIO:text`` answers ``pong`` with no tool call.
- ``SCENARIO:tool-ok`` calls ``kubectl_get`` with valid JSON arguments, split
  across two stream chunks the way a server streams them.
- ``SCENARIO:tool-bad-json`` calls ``kubectl_get`` with arguments that never
  become valid JSON (the closing brace never arrives), as a small model's
  malformed call does.

Anything else is a 400, so a request that lost its marker on the way fails
loudly. Each request's path and scenario are appended to ``requests``, which
check.py reads to tell "the gateway never reached the server" (a TLS failure)
from "the server answered and the gateway dropped part of it".

Standard library only: it runs on the CI runner's own Python, not in the
LiteLLM image.
"""

from __future__ import annotations

import http.server
import json
import ssl
import threading
from typing import Any

MODEL = "test-model"
TOOL_NAME = "kubectl_get"
TEXT_ANSWER = "pong"
SCENARIOS = ("text", "tool-ok", "tool-bad-json")
MARKER_PREFIX = "SCENARIO:"
HANDSHAKE_TIMEOUT_SECONDS = 10
# The valid call's arguments, in the two pieces the stream sends.
GOOD_ARGUMENT_CHUNKS = ('{"resource": ', '"pods"}')
# Never closed: no prefix of this, nor the whole, parses as JSON.
BAD_ARGUMENT_CHUNKS = ('{"resource": ', '"pods"')


def scenario_of(body: bytes) -> str | None:
    """The scenario a request names, or None. The longest name wins, so
    ``tool-ok`` is not read as a prefix of another name."""
    text = body.decode("utf-8", errors="replace")
    found = [name for name in SCENARIOS if f"{MARKER_PREFIX}{name}" in text]
    return max(found, key=len) if found else None


def _tool_call(arguments: str, *, with_header: bool) -> dict[str, Any]:
    call: dict[str, Any] = {"index": 0, "function": {"arguments": arguments}}
    if with_header:
        call.update({"id": "call_1", "type": "function"})
        call["function"]["name"] = TOOL_NAME
    return call


def stream_chunks(scenario: str) -> list[dict[str, Any]]:
    """The chat.completion.chunk objects a streamed answer sends, in order."""

    def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
        return {
            "id": "chatcmpl-fake",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": MODEL,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    if scenario == "text":
        return [chunk({"role": "assistant", "content": TEXT_ANSWER}), chunk({}, "stop")]
    pieces = GOOD_ARGUMENT_CHUNKS if scenario == "tool-ok" else BAD_ARGUMENT_CHUNKS
    return [
        chunk({"role": "assistant", "content": None, "tool_calls": [_tool_call(pieces[0], with_header=True)]}),
        chunk({"tool_calls": [_tool_call(pieces[1], with_header=False)]}),
        chunk({}, "tool_calls"),
    ]


def completion(scenario: str) -> dict[str, Any]:
    """The chat.completion object an answer that is not streamed returns."""
    message: dict[str, Any] = {"role": "assistant", "content": None}
    finish = "tool_calls"
    if scenario == "text":
        message["content"] = TEXT_ANSWER
        finish = "stop"
    else:
        pieces = GOOD_ARGUMENT_CHUNKS if scenario == "tool-ok" else BAD_ARGUMENT_CHUNKS
        message["tool_calls"] = [
            {"id": "call_1", "type": "function", "function": {"name": TOOL_NAME, "arguments": "".join(pieces)}}
        ]
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "created": 0,
        "model": MODEL,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    }


class FakeServer:
    """The server on a background thread. ``requests`` holds (path, scenario)."""

    def __init__(self, host: str, port: int, certfile: str | None = None, keyfile: str | None = None) -> None:
        self.requests: list[tuple[str, str | None]] = []
        self._lock = threading.Lock()
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # quiet: check.py reports
                return

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/v1/models":
                    self._json(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})
                else:
                    self._json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                scenario = scenario_of(body)
                with server._lock:
                    server.requests.append((self.path, scenario))
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self._json(404, {"error": {"message": "not found"}})
                    return
                if scenario is None:
                    self._json(400, {"error": {"message": "no scenario marker in the request"}})
                    return
                try:
                    stream = bool(json.loads(body).get("stream"))
                except ValueError:
                    self._json(400, {"error": {"message": "body is not JSON"}})
                    return
                if not stream:
                    self._json(200, completion(scenario))
                    return
                payload = "".join(f"data: {json.dumps(c)}\n\n" for c in stream_chunks(scenario))
                payload += "data: [DONE]\n\n"
                data = payload.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _json(self, status: int, obj: dict[str, Any]) -> None:
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        context: ssl.SSLContext | None = None
        if certfile:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile, keyfile)

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def finish_request(self, request: Any, client_address: Any) -> None:
                # The TLS handshake runs here, on the request's own thread and
                # under a timeout, not in accept(): a client that never sends
                # a ClientHello cannot stall the server, and a refused one
                # (the control run) only ends its own thread.
                if context is not None:
                    request.settimeout(HANDSHAKE_TIMEOUT_SECONDS)
                    try:
                        request = context.wrap_socket(request, server_side=True)
                    except (ssl.SSLError, OSError):
                        return
                    request.settimeout(None)
                super().finish_request(request, client_address)

        self._httpd = Server((host, port), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> "FakeServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def seen(self) -> list[tuple[str, str | None]]:
        with self._lock:
            return list(self.requests)

    def clear(self) -> None:
        with self._lock:
            self.requests.clear()
