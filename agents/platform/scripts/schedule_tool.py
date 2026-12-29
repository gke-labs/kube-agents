#!/usr/bin/env python3
"""The `schedule` MCP tool's surface, which the credential proxy answers.

docs/designs/scheduling-on-profiles.md §6: a brokered MCP tool named
`schedule`, with `cronjob` kept as an alias, and the verbs list, get, history,
create, update, pause, resume, delete and run. A worker reaches it the way it
reaches any brokered MCP server, through the broker's relay route, here
`POST /v1/mcp/schedule` (SCHEDULE_ROUTE).

The broker answers `initialize`, `ping` and `tools/list` itself, and relays
each `tools/call` from a person's own turn that names no cluster (a
claims-only credential) to the A2A gateway, which verifies the credential
again and acts with its own ServiceAccount (decided on #4685). The gateway
serves list, get, history, pause, resume and delete on the person's own
schedules, and run, which sets the run-now annotation on the person's own
schedule (the creator policy lets the namespace's listed gateway change it,
#9233). Create and update write nothing on the call: the gateway posts the
exact schedule for the person to confirm, and writes it once they do. The broker's ServiceAccount is
shared with the exec tier, so it can't hold AgentSchedule RBAC itself. A call
it can't relay (no relay, no answer, a timeout) is SCHEDULE_NOT_AVAILABLE: the
route fails closed.

The broker offers the tool only while SCHEDULE_TOOL_ENV is "true" in the
broker's own environment, read the way the gateway reads its copy
(gateway.EnvMintRunClaims): the requester and interactive claims the tool
rests on exist only while the gateway mints them. The operator renders the
broker's copy only where the gateway's is on, AgentSchedules is on and the
session cluster view is on (scheduleToolServed). With it off,
the route answers with the relay's refusal for a server it doesn't know.

Standard library only, like `mcp_policy`, whose reply shapes this reuses.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import credential_proxy_client
import mcp_policy
from command_policy import Decision

# The relay's server name, and the one route the tool is reached on. The worker
# clients send a claims-only credential on this route and no other besides the
# audit-report routes (credential_proxy_client.task_credential_headers,
# a2a/worker-adapter/mcprelay.go relayCredentials).
SCHEDULE_SERVER = "schedule"
SCHEDULE_ROUTE = credential_proxy_client.SCHEDULE_ROUTE
# The broker answers this route itself, and with the tool off it answers the
# relay's unknown-server refusal; a relayed server of the same name would make
# both wrong, so it stops the broker at import.
if mcp_policy.server(SCHEDULE_SERVER) is not None:
    raise RuntimeError(f"mcp_policy.MCP_SERVERS names {SCHEDULE_SERVER!r}, the schedule tool's server")

# What arms the tool: the gateway's run-claims switch, "true" and nothing else.
SCHEDULE_TOOL_ENV = "A2A_MINT_RUN_CLAIMS"
SCHEDULE_TOOL_ENV_ON = "true"

# The tool's name and its alias (the Hermes built-in it replaces).
TOOL_SCHEDULE = "schedule"
TOOL_CRONJOB = "cronjob"
TOOL_NAMES = (TOOL_SCHEDULE, TOOL_CRONJOB)

# The verbs, in the design's order.
VERBS = ("list", "get", "history", "create", "update", "pause", "resume", "delete", "run")

# The MCP version `initialize` answers with: the relay bridge's own
# (a2a/worker-adapter/mcp.go mcpProtocolVersion).
PROTOCOL_VERSION = "2025-06-18"
METHOD_PING = "ping"
METHOD_INITIALIZED = "notifications/initialized"

# The fail-closed answer for a call the broker can't relay: a tool result
# with isError true, whose text starts with the code. The code and its
# meaning are a contract: a later release keeps the code for anything it does
# not serve.
SCHEDULE_NOT_AVAILABLE = "SCHEDULE_NOT_AVAILABLE"
SCHEDULE_NOT_AVAILABLE_TEXT = (
    "The schedule tool is not available on this install right now, and nothing was changed."
)
# The audit rule a call is logged under.
RULE_NOT_AVAILABLE = "schedule.not-available"
# A tools/call naming another tool, and a method the tool doesn't answer.
RULE_TOOL = "schedule.tool"
RULE_METHOD = "schedule.method"
RULE_UNREADABLE = "schedule.unreadable-request"

_TOOL_DESCRIPTION = (
    "Manage your own scheduled agent runs (AgentSchedule): list, get, history, pause, resume, "
    "delete, create, update and run. Create and update write nothing yet: they post the exact "
    "schedule for the person to confirm, and it is written only once they confirm it. "
    "Run asks for one run now, only when the operator would start it; otherwise, and "
    "while a run is still going, it says why and asks for none."
)
_ALIAS_DESCRIPTION = "An alias of the schedule tool. " + _TOOL_DESCRIPTION

# The argument schema, from the AgentSchedule spec (§1) and the §6 verbs:
# `name` picks a schedule, the content fields are what create and update set.
INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": list(VERBS), "description": "What to do."},
        "name": {"type": "string", "description": "The schedule's name, for every action but list."},
        "schedule": {"type": "string", "description": "A 5-field UTC cron expression, for create and update."},
        "prompt": {"type": "string", "description": "What each run is asked to do, for create and update."},
        "profileRef": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
            "description": "The AgentProfile each run uses, for create and update.",
        },
        "parameters": {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "description": "The run's parameters, for create and update.",
        },
        "skills": {"type": "array", "items": {"type": "string"}, "description": "Skills each run loads."},
        "delivery": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["chat", "local"]},
                "silentWhenClean": {"type": "boolean"},
            },
            "additionalProperties": False,
            "description": "Where each run's result goes, for create and update.",
        },
    },
    "required": ["action"],
    "additionalProperties": False,
}

# The audit rule for a call the broker relayed to the gateway (cron epic #4685,
# piece 4), whose answer the gateway gave.
RULE_RELAYED = "schedule.relayed"
# The audit rule for a call the broker sent to the relay that came back with
# no answer (none running, a timeout, no responders): answered
# SCHEDULE_NOT_AVAILABLE, failing closed, and logged apart from the gateway's.
RULE_UNANSWERED = "schedule.unanswered"
# The answer code the gateway gives for success (lib.ScheduleCodeOK).
ANSWER_OK = "ok"
# The most of the gateway's code, text and result carried into the tool result.
MAX_ANSWER_CODE_CHARS = 64
MAX_ANSWER_TEXT_CHARS = 2000
MAX_ANSWER_RESULT_CHARS = 60000

# A person's turn that names a cluster carries a targeted credential, not a
# claims-only one; the schedule tool serves only the latter, so the broker
# refuses such a call itself rather than relay it to be refused.
SCHEDULE_REFUSED = "SCHEDULE_REFUSED"
SCHEDULE_TARGETED_TEXT = (
    "The schedule tool works from a turn that names no cluster. Ask again without naming one; "
    "nothing was changed."
)
RULE_TARGETED = "schedule.targeted-credential"

# A call the relay refused as malformed (its 400: arguments the bus ask can't
# carry, too large, or not plain JSON, such as NaN), and one the broker can't
# encode as plain JSON in the first place. It is the caller's input, not the
# tool being unavailable, so it gets its own code and audit rule.
SCHEDULE_INVALID = "SCHEDULE_INVALID"
SCHEDULE_INVALID_TEXT = (
    "The call's arguments couldn't be sent on: they are too large or aren't plain JSON "
    "(no NaN or Infinity). Send the call again with plain values; nothing was changed."
)
RULE_MALFORMED = "schedule.malformed-call"


def enabled(environ: Any) -> bool:
    """Whether the broker offers the tool: SCHEDULE_TOOL_ENV is exactly "true"."""
    return environ.get(SCHEDULE_TOOL_ENV, "") == SCHEDULE_TOOL_ENV_ON


def is_route(path: str) -> bool:
    """Whether a raw request path is SCHEDULE_ROUTE, whole: no query, slash or segment after it."""
    return path == SCHEDULE_ROUTE


def tools() -> list[dict[str, Any]]:
    """The tools `tools/list` offers: the tool and its alias, one schema."""
    return [
        {"name": TOOL_SCHEDULE, "description": _TOOL_DESCRIPTION, "inputSchema": copy.deepcopy(INPUT_SCHEMA)},
        {"name": TOOL_CRONJOB, "description": _ALIAS_DESCRIPTION, "inputSchema": copy.deepcopy(INPUT_SCHEMA)},
    ]


def not_available(request_id: Any) -> dict[str, Any]:
    """The fail-closed tool result for a call to `request_id`."""
    return {
        "jsonrpc": mcp_policy.JSONRPC_VERSION,
        "id": request_id,
        "result": {
            "isError": True,
            "content": [{"type": "text", "text": f"{SCHEDULE_NOT_AVAILABLE}: {SCHEDULE_NOT_AVAILABLE_TEXT}"}],
        },
    }


def reply(message: dict[str, Any] | None) -> tuple[str, dict[str, Any] | None]:
    """The audit rule and the JSON-RPC reply for one message; the reply is None for a notification.

    Reads nothing but the message: `initialize`, `ping` and `tools/list` are
    answered here, a `tools/call` of the tool or its alias is
    SCHEDULE_NOT_AVAILABLE (the answer the broker gives when it doesn't
    relay the call to the gateway), and anything else is refused in
    mcp_policy's shapes. Never raises.
    """
    method = message.get("method") if isinstance(message, dict) else None
    if not isinstance(method, str):
        decision = Decision(
            allowed=False,
            rule_id=RULE_UNREADABLE,
            message="The schedule tool reads one JSON-RPC message per request: a single object with a string method.",
        )
        return decision.rule_id, mcp_policy.refusal(message, decision)
    request_id = message.get("id")
    if method == METHOD_INITIALIZED and request_id is None:
        return method, None
    if request_id is not None:
        if method == mcp_policy.METHOD_INITIALIZE:
            return method, {
                "jsonrpc": mcp_policy.JSONRPC_VERSION,
                "id": request_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SCHEDULE_SERVER, "version": mcp_policy.SERVED_SERVER_VERSION},
                },
            }
        if method == METHOD_PING:
            return method, {"jsonrpc": mcp_policy.JSONRPC_VERSION, "id": request_id, "result": {}}
        if method == mcp_policy.METHOD_TOOLS_LIST:
            return method, {"jsonrpc": mcp_policy.JSONRPC_VERSION, "id": request_id, "result": {"tools": tools()}}
        if method == mcp_policy.METHOD_TOOLS_CALL:
            params = message.get("params")
            name = params.get("name") if isinstance(params, dict) else None
            if name in TOOL_NAMES:
                return RULE_NOT_AVAILABLE, not_available(request_id)
            decision = Decision(
                allowed=False,
                rule_id=RULE_TOOL,
                message=f"The schedule MCP server has only the tools {' and '.join(TOOL_NAMES)}.",
            )
            return decision.rule_id, mcp_policy.refusal(message, decision)
    decision = Decision(
        allowed=False,
        rule_id=RULE_METHOD,
        message="The schedule MCP server answers only initialize, ping, tools/list and tools/call.",
    )
    return decision.rule_id, mcp_policy.refusal(message, decision)


def call_arguments(message: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """The action and arguments of a `tools/call` of the tool or its alias, or None.

    None for any other message, and for a call whose arguments aren't an
    object naming one of VERBS as its action: such a call is answered
    SCHEDULE_NOT_AVAILABLE and never relayed.
    """
    if not isinstance(message, dict) or message.get("method") != mcp_policy.METHOD_TOOLS_CALL:
        return None
    if message.get("id") is None:
        return None
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") not in TOOL_NAMES:
        return None
    arguments = params.get("arguments")
    if not isinstance(arguments, dict):
        return None
    action = arguments.get("action")
    if not isinstance(action, str) or action not in VERBS:
        return None
    return action, arguments


def malformed(request_id: Any) -> dict[str, Any]:
    """The tool result for a call whose arguments the relay refused or the broker can't encode."""
    return answer(request_id, {"code": SCHEDULE_INVALID, "text": SCHEDULE_INVALID_TEXT})


def targeted(request_id: Any) -> dict[str, Any]:
    """The tool result for a call from a turn whose credential names a cluster."""
    return answer(request_id, {"code": SCHEDULE_REFUSED, "text": SCHEDULE_TARGETED_TEXT})


def answer(request_id: Any, gateway_answer: dict[str, Any]) -> dict[str, Any]:
    """The tool result for the gateway's answer: an error result unless its code is ANSWER_OK."""
    code = str(gateway_answer.get("code", ""))[:MAX_ANSWER_CODE_CHARS]
    text = str(gateway_answer.get("text", ""))[:MAX_ANSWER_TEXT_CHARS]
    content = [{"type": "text", "text": f"{code}: {text}" if code != ANSWER_OK else text}]
    result = gateway_answer.get("result")
    if code == ANSWER_OK and result is not None:
        content.append({"type": "text", "text": json.dumps(result, sort_keys=True)[:MAX_ANSWER_RESULT_CHARS]})
    return {
        "jsonrpc": mcp_policy.JSONRPC_VERSION,
        "id": request_id,
        "result": {"isError": code != ANSWER_OK, "content": content},
    }
