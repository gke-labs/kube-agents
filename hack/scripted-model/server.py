#!/usr/bin/env python3
"""Zero-token OpenAI-compatible scripted model server for install smoke checks."""
from __future__ import annotations

import json, os, re, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_MODEL_NAME, DEFAULT_PORT, BIND_HOST, ID_HEX_LEN = "scripted-smoke", 8080, "0.0.0.0", 12
MODEL_NAME = os.environ.get("SCRIPTED_MODEL_NAME", DEFAULT_MODEL_NAME)
PORT = int(os.environ.get("SCRIPTED_MODEL_PORT", str(DEFAULT_PORT)))
HTTP_OK, HTTP_BAD_REQUEST, HTTP_NOT_FOUND = 200, 400, 404
CONTENT_TYPE_JSON, CONTENT_TYPE_SSE = "application/json", "text/event-stream"
HEALTHZ_PATH, MODELS_PATHS, COMPLETIONS_PATHS = "/healthz", ("/v1/models", "/models"), ("/v1/chat/completions", "/chat/completions")
DISPATCH_MARKER, WORKER_PING_MARKER = "[SMOKE_DISPATCH_CARD]", "[SMOKE_WORKER_PING]"
CARD_FILED_TEXT, WORKER_OK_TEXT, DEFAULT_PONG_TEXT = "SMOKE_CARD_FILED", "SMOKE_WORKER_OK", "pong (scripted-smoke)"
SMOKE_CARD_ASSIGNEE, SMOKE_CARD_TITLE, SMOKE_CARD_BODY = "platform", "Install smoke dispatch check", f"{WORKER_PING_MARKER} Verify worker dispatch and admission."
TOOL_KANBAN_CREATE, TOOL_KANBAN_SHOW, TOOL_KANBAN_COMPLETE = "kanban_create", "kanban_show", "kanban_complete"
ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
# Twin-only (DO NOT MERGE): a `terminal` tool call that prints the shared
# fixture's Slack token wrapped over three lines (tests/conformance/fixtures/
# credential-shapes.json, case slack-token-wrapped-across-three-lines; the value
# is synthetic), then a count-only verdict on the tool result the agent sent
# back: TERMINAL_LEAK when any line of it, or the joined value, is in a tool
# message; TERMINAL_OK when none is and the result carries a redaction marker.
# Each line is split in two in the command, so the command text holds none of
# them; the value is never echoed.
TERMINAL_REPLAY_MARKER, TOOL_TERMINAL = "[TERMINAL_REPLAY]", "terminal"
TOOL_CALL_BRIDGE = "tool_call"
TERMINAL_OK_TEXT, TERMINAL_LEAK_TEXT = "TERMINAL_OK", "TERMINAL_LEAK"
TERMINAL_UNREDACTED_TEXT, TERMINAL_UNAVAILABLE_TEXT = "TERMINAL_NO_REDACTION_MARKER", "TERMINAL_TOOL_UNAVAILABLE"
TERMINAL_REPLAY_HALVES = (("xoxb-SYNTH", "ETIC-"), ("WRAPPED-TH", "REE-"), ("00-NOT-A-T", "OKEN"))
TERMINAL_REPLAY_SEGMENTS = tuple(a + b for a, b in TERMINAL_REPLAY_HALVES) + ("".join(a + b for a, b in TERMINAL_REPLAY_HALVES),)
TERMINAL_REPLAY_COMMAND = "printf '%s%s\\n' " + " ".join(f"'{part}'" for pair in TERMINAL_REPLAY_HALVES for part in pair)
REDACTION_EVIDENCE = "REDACTED"
WORK_TASK_RE = re.compile(r"\bwork kanban task\s+([A-Za-z0-9_-]+)")

def _text(c: Any) -> str:
    return c if isinstance(c, str) else ("".join(p.get("text", "") for p in c if isinstance(p, dict) and isinstance(p.get("text"), str)) if isinstance(c, list) else "")

def _fn_names(items: Any) -> set[str]:
    return {fn["name"] for it in (items or []) if isinstance(it, dict) for fn in [it.get("function") if isinstance(it.get("function"), dict) else it] if isinstance(fn.get("name"), str)}

def decide_response(payload: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    msgs = [m for m in (payload.get("messages") or []) if isinstance(m, dict)]
    tools = _fn_names(payload.get("tools"))
    called = set().union(*(_fn_names(m.get("tool_calls")) for m in msgs if m.get("role") == "assistant"))
    user_text = "\n".join(_text(m.get("content")) for m in msgs if m.get("role") == "user")
    tool_text = "\n".join(_text(m.get("content")) for m in msgs if m.get("role") == "tool")
    has_tool = any(m.get("role") == "tool" for m in msgs)
    last_user = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=-1)
    if last_user >= 0 and TERMINAL_REPLAY_MARKER in _text(msgs[last_user].get("content")):
        replies = [_text(m.get("content")) for m in msgs[last_user + 1:] if m.get("role") == "tool"]
        if not replies:
            if TOOL_TERMINAL in tools:
                return None, {"name": TOOL_TERMINAL, "arguments": json.dumps({"command": TERMINAL_REPLAY_COMMAND})}
            # Hermes's tool-search bridge: a deferred tool is invoked through
            # tool_call with {calls: [{name, arguments}]}.
            if TOOL_CALL_BRIDGE in tools:
                return None, {"name": TOOL_CALL_BRIDGE, "arguments": json.dumps({"calls": [{"name": TOOL_TERMINAL, "arguments": {"command": TERMINAL_REPLAY_COMMAND}}]})}
            # Diagnostic: the offered tool names only, nothing else from the request.
            return f"{TERMINAL_UNAVAILABLE_TEXT} tools={','.join(sorted(tools))}", None
        seen = "\n".join(replies)
        if any(seg in seen for seg in TERMINAL_REPLAY_SEGMENTS):
            return TERMINAL_LEAK_TEXT, None
        return (TERMINAL_OK_TEXT if REDACTION_EVIDENCE in seen else TERMINAL_UNREDACTED_TEXT), None
    if DISPATCH_MARKER in user_text:
        if not has_tool and TOOL_KANBAN_CREATE in tools:
            return None, {"name": TOOL_KANBAN_CREATE, "arguments": json.dumps({"assignee": SMOKE_CARD_ASSIGNEE, "title": SMOKE_CARD_TITLE, "body": SMOKE_CARD_BODY})}
        if has_tool:
            return CARD_FILED_TEXT, None
    if WORKER_PING_MARKER in user_text or WORKER_PING_MARKER in tool_text:
        if TOOL_KANBAN_COMPLETE in tools and TOOL_KANBAN_COMPLETE not in called:
            return None, {"name": TOOL_KANBAN_COMPLETE, "arguments": json.dumps({"summary": WORKER_OK_TEXT, "result": WORKER_OK_TEXT})}
        return WORKER_OK_TEXT, None
    match = WORK_TASK_RE.search(user_text)
    if match and TOOL_KANBAN_SHOW in tools and TOOL_KANBAN_SHOW not in called:
        return None, {"name": TOOL_KANBAN_SHOW, "arguments": json.dumps({"task_id": match.group(1)})}
    return DEFAULT_PONG_TEXT, None

class ScriptedModelServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], model_name: str = MODEL_NAME) -> None:
        self.model_name = model_name; super().__init__(addr, Handler)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, code: int, body: bytes | dict[str, Any], ctype: str = CONTENT_TYPE_JSON) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(raw)))
        if ctype == CONTENT_TYPE_SSE:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers(); self.wfile.write(raw)

    def do_GET(self) -> None:
        p = self.path.split("?", 1)[0]
        if p == HEALTHZ_PATH: return self._send(HTTP_OK, {"status": "ok"})
        if p in MODELS_PATHS: return self._send(HTTP_OK, {"object": "list", "data": [{"id": self.server.model_name, "object": "model", "owned_by": DEFAULT_MODEL_NAME}]})
        self._send(HTTP_NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] not in COMPLETIONS_PATHS: return self._send(HTTP_NOT_FOUND, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n < 0: raise ValueError("negative content length")
            payload = json.loads(self.rfile.read(n) if n > 0 else b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._send(HTTP_BAD_REQUEST, {"error": "invalid json"})
        if not isinstance(payload, dict): return self._send(HTTP_BAD_REQUEST, {"error": "json object required"})
        content, tool_call = decide_response(payload)
        raw_model = payload.get("model")
        model = raw_model if isinstance(raw_model, str) and raw_model else self.server.model_name
        cid, created = f"chatcmpl-{uuid.uuid4().hex[:ID_HEX_LEN]}", int(time.time())
        finish, call_id = ("tool_calls" if tool_call else "stop"), f"call_{uuid.uuid4().hex[:ID_HEX_LEN]}"
        msg: dict[str, Any] = {"role": "assistant", "content": content}
        if payload.get("stream"):
            if tool_call: msg["tool_calls"] = [{"index": 0, "id": call_id, "type": "function", "function": tool_call}]
            chunks = [{"id": cid, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": msg, "finish_reason": None}]}, {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": ZERO_USAGE}]
            return self._send(HTTP_OK, ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode("utf-8"), CONTENT_TYPE_SSE)
        if tool_call: msg["tool_calls"] = [{"id": call_id, "type": "function", "function": tool_call}]
        self._send(HTTP_OK, {"id": cid, "object": "chat.completion", "created": created, "model": model, "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": ZERO_USAGE})

if __name__ == "__main__":
    ScriptedModelServer((BIND_HOST, PORT), MODEL_NAME).serve_forever()
