"""Stage 2 E2E Promotion Test: the agent answers a turn through its MCP server.

One ``send_message`` through the install's MCP server (``<agent>-a2a-mcp``,
on by default, the door an external coding agent or IDE uses; see the
``mcp_server`` fixture), which waits for the agent's answer. It replaced a
turn through the agent API door, which #9209 retires (#10236).

What this proves: the agent takes a turn and answers it. What it doesn't: a
turn through the MCP server runs as a console user at the read tier, so it
says nothing about the agent's write path.

It passes only on a completed turn with an answer (tests/e2e/mcp_answer.py):
a turn that failed, is still running, delegated to a child that didn't
complete, came back with notices only, or completed with no answer fails it,
and so does an error from the server or the tool. Only a failure to reach the
server (a refused or reset connection, or HTTP 502/503/504 from the tunnel)
is retried, once, on a fresh conversation; a timeout after the turn was sent
is not, since the turn may still be running. The token goes in a header, by a
direct connection (no proxy), and is never printed.
"""

import json
import socket
import urllib.error
import urllib.request
import uuid

import pytest
from mcp_answer import completed_answer

# How long send_message waits for the answer (its maximum is 300s), and the
# HTTP timeout around it, which outlasts the longest the server holds the
# request (its MaxTurnWait: the wait plus 40s).
_WAIT_SECONDS = 240
_HTTP_TIMEOUT_SECONDS = _WAIT_SECONDS + 60
_TRANSPORT_ATTEMPTS = 2
# HTTP statuses that are the transport's, not the server's answer.
_TRANSPORT_STATUSES = {502, 503, 504}
# A direct opener: the token never goes through a proxy from the environment.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _Transport(Exception):
    """A failure to reach the server, before any answer: safe to retry."""


def _rpc(url: str, token, method: str, params: dict, timeout: float) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}).encode()
    req = urllib.request.Request(
        url + "/mcp",
        data=body,
        headers={"Authorization": f"Bearer {token.value}", "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    # Every failure is raised or failed after the try, never inside an except
    # block or "from exc": the request's header bytes (the bearer token) sit in
    # urllib's and http.client's frame locals, and a chained exception would
    # carry those frames into a --showlocals traceback.
    raw, transport, failure = None, None, None
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code in _TRANSPORT_STATUSES:
            transport = f"HTTP {exc.code}"
        else:
            failure = f"the MCP server answered {method} with HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:500]}"
        exc.close()
    except (socket.timeout, TimeoutError) as exc:
        # The request may have reached the server and the turn may be
        # running: a retry would send a second turn.
        failure = f"no answer to {method} within {timeout}s ({type(exc).__name__}); not retried, the turn may still be running"
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            failure = f"no answer to {method} within {timeout}s; not retried, the turn may still be running"
        else:
            transport = f"{type(exc).__name__}: {exc.reason}"
    except ConnectionError as exc:
        transport = f"{type(exc).__name__}: {exc}"
    if transport is not None:
        raise _Transport(transport)
    if failure is not None:
        pytest.fail(failure)
    reply = json.loads(raw)
    if "error" in reply:
        pytest.fail(f"the MCP server refused {method}: {json.dumps(reply['error'])[:500]}")
    return reply.get("result") or {}


def _send_ping(url: str, token) -> str:
    _rpc(url, token, "initialize", {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "kube-agents-e2e", "version": "1"},
    }, timeout=30)
    result = _rpc(url, token, "tools/call", {
        "name": "send_message",
        "arguments": {
            "text": "ping: reply with one short sentence.",
            "conversation": f"e2e-health-{uuid.uuid4().hex[:12]}",
            "wait_seconds": _WAIT_SECONDS,
        },
    }, timeout=_HTTP_TIMEOUT_SECONDS)
    text = "".join(c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text")
    if result.get("isError"):
        pytest.fail(f"send_message ended in an error: {text[:800]}")
    return text


def test_platform_agent_api_health_ping(mcp_server) -> None:
    """The agent answers one turn sent through its MCP server (read tier)."""
    url, token = mcp_server
    last = ""
    for attempt in range(1, _TRANSPORT_ATTEMPTS + 1):
        try:
            text = _send_ping(url, token)
            break
        except _Transport as exc:
            last = str(exc)
    else:
        # Failed outside the except block, so no transport frame is chained.
        pytest.fail(f"send_message failed on the transport twice; last: {last}")
    answer, why = completed_answer(text)
    assert answer, f"{why}: {text[:800]}"
