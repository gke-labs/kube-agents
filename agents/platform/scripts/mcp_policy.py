#!/usr/bin/env python3
"""Which remote MCP calls the credential proxy relays for the agent.

The broker's `POST /v1/mcp/<server>` route forwards one JSON-RPC message from
the agent's `mcp-remote` child to a remote MCP server on the broker's own
credential. This module is the whole of what decides whether it may: a table
of servers, each with the exact tool names it may call, in the style of
`api_policy.API_READ_ROUTES`, reviewed as a diff and widened only by pull
request.

**The table is the enforcement.** The token the broker forwards carries the
`cloud-platform` scope, and the GKE server offers tools that create clusters
and patch workloads on it. This table decides what reaches Google, and,
through `filter_tools_list`, what the model is offered. A Hermes
`tools.include` list in an agent config can narrow that offer further, but
nothing here depends on one. A name missing here is refused whatever the model
was offered, so a tool added upstream is refused until someone adds it by pull
request.

Standard library only, like `api_policy`: the process holding the credential
imports it, and so do its tests. `Decision` is reused from `command_policy` so
the audit line names a rule the same way for every door.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from command_policy import Decision
import credential_proxy_client

# The route prefix. The server name is the one path segment after it.
MCP_RELAY_PREFIX = "/v1/mcp/"
DEFAULT_UNIVERSE_DOMAIN = credential_proxy_client.DEFAULT_UNIVERSE_DOMAIN

# The JSON-RPC methods relayed. These are what a stateless tools-only server
# needs: the handshake, a liveness ping, the tool list and the tool call.
# Everything else (resources, prompts, completion, logging/setLevel, sampling
# replies) is refused, because no server in the table offers it today and an
# unread method is an unread door.
RELAYED_METHODS = frozenset(
    {
        "initialize",
        "notifications/initialized",
        "ping",
        "tools/list",
        "tools/call",
    }
)
METHOD_TOOLS_CALL = "tools/call"
METHOD_TOOLS_LIST = "tools/list"

# Rule ids, in the order `evaluate` answers. The audit line and the refusal
# carry them verbatim. None of the messages repeat caller text: the
# conformance suite (A1) holds every refusal to that.
RULE_SERVER = "gcp.mcp.server"
RULE_UNREADABLE = "gcp.mcp.unreadable-request"
RULE_METHOD = "gcp.mcp.method"
RULE_READ_ONLY = "gcp.mcp.read-only"

# The code a refused request that is not a tool call answers with. -32601 is
# JSON-RPC's "method not found", which is what a refused method looks like to
# a client that cannot read our rule id.
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_VERSION = "2.0"

# The gke server's read tools: the 16 of its 24 that the server annotates
# `readOnlyHint: true` (the 15 read from a live `tools/list` on 2026-10-13 plus
# `run_preflight_check`). This set
# is the one source: a Hermes `tools.include` list added to an agent config
# should be held to it by test, not kept by hand. Every name left out mutates
# something:
# create_cluster, update_cluster, cancel_operation, create_node_pool,
# update_node_pool, apply_k8s_manifest, delete_k8s_resource, patch_k8s_resource.
#
# `get_k8s_resource` and `describe_k8s_resource` take any kind, Secrets
# included. This table is per tool, not per argument; what a read returns is
# bounded by the broker's IAM roles (`roles/container.viewer` in the shipped
# read-only set), as it is for the kubectl path.
GKE_READ_TOOLS = frozenset(
    {
        "check_k8s_auth",
        "describe_k8s_resource",
        "get_cluster",
        "get_k8s_cluster_info",
        "get_k8s_logs",
        "get_k8s_resource",
        "get_k8s_rollout_status",
        "get_k8s_version",
        "get_node_pool",
        "get_operation",
        "list_clusters",
        "list_k8s_api_resources",
        "list_k8s_events",
        "list_node_pools",
        "list_operations",
        "run_preflight_check",
    }
)

# The gke tools that reach a cluster's Kubernetes API rather than the GKE
# control plane (`k8s_tool_clusters`).
GKE_K8S_TOOLS = frozenset(tool for tool in GKE_READ_TOOLS if "_k8s_" in tool)
# The gke control-plane tools that read one named cluster or its node pools
# (`metadata_tool_clusters`). spec.scope.exclude.clusters holds these too; a
# spec.hold, which pauses the agents' reach into a cluster, doesn't. The project-wide ones (list_clusters, the operations) name no
# cluster and are left as they were.
GKE_CLUSTER_METADATA_TOOLS = frozenset({"get_cluster", "get_node_pool", "list_node_pools", "run_preflight_check"})

# A cluster's resource name, as the gke server's in-cluster tools take it in
# `parent` (or `name`), matched whole. A `-` location is every location, not
# one cluster. RESOURCE_LIKE is what makes a string argument one that has to
# match it: any spelling of a resource path segment, or a percent escape.
RESOURCE_LIKE = re.compile(r"(?i)projects|locations|zones|clusters|%")
# A node pool's resource name, matched whole: a cluster's, then
# /nodePools/<pool>. get_node_pool takes this, run_preflight_check takes either
# this or a cluster's (CLUSTER_RESOURCE), and the other cluster-metadata tools
# take CLUSTER_RESOURCE.
NODE_POOL_RESOURCE = re.compile(
    r"projects/(?P<project>(?:[a-z][a-z0-9-]{0,15}:)?[a-z0-9][a-z0-9-]*)/locations/(?P<location>[a-z0-9][a-z0-9-]*|-)"
    r"/clusters/(?P<cluster>[a-z0-9][a-z0-9-]*)/nodePools/[a-z0-9][a-z0-9-]*"
)
NODE_POOL_TOOL = "get_node_pool"
PREFLIGHT_CHECK_TOOL = "run_preflight_check"
# The gke project-wide listing tools whose replies drop excluded clusters
# (`filter_listing_reply`, #7031), and the list each reply carries.
GKE_LISTING_TOOLS = {"list_clusters": "clusters", "list_operations": "operations"}
# Where a listed cluster or operation names its cluster: a cluster's selfLink,
# an operation's targetLink (a node pool's link names its cluster too).
LISTING_LINK_KEYS = {"clusters": "selfLink", "operations": "targetLink"}
LINKED_CLUSTER = re.compile(
    r"/projects/(?P<project>[^/]+)/(?:locations|zones)/(?P<location>[^/]+)/clusters/(?P<cluster>[^/]+)(?:/|\Z)"
)
# The arguments a cluster-metadata tool names its resource in: get_cluster,
# get_node_pool, and run_preflight_check take `name`; list_node_pools takes `parent`.
METADATA_NAME_ARGUMENTS = ("name", "parent")
CLUSTER_RESOURCE = re.compile(
    r"projects/(?P<project>(?:[a-z][a-z0-9-]{0,15}:)?[a-z0-9][a-z0-9-]*)/locations/(?P<location>[a-z0-9][a-z0-9-]*|-)"
    r"/clusters/(?P<cluster>[a-z0-9][a-z0-9-]*)"
)

# The Developer Knowledge server's tools: all three are annotated
# `readOnlyHint: true`. Read from a live `tools/list` on 2026-10-13.
DEVELOPER_KNOWLEDGE_READ_TOOLS = frozenset(
    {
        "answer_query",
        "get_documents",
        "search_documents",
    }
)


@dataclass(frozen=True)
class McpServer:
    """One remote MCP server the broker relays to."""

    name: str  # the path segment after MCP_RELAY_PREFIX
    host: str  # the upstream host, over HTTPS on 443
    path: str  # the upstream path, with its leading slash
    tools: frozenset[str]  # every tools/call name permitted


MCP_SERVERS: tuple[McpServer, ...] = (
    McpServer("gke", "container.googleapis.com", "/mcp", GKE_READ_TOOLS),
    McpServer(
        "developer_knowledge",
        "developerknowledge.googleapis.com",
        "/mcp",
        DEVELOPER_KNOWLEDGE_READ_TOOLS,
    ),
)

_SERVERS_BY_NAME = {server.name: server for server in MCP_SERVERS}

# What a profile worker (the broker's `profile` role, #3658) may reach on the
# relay: the Developer Knowledge server's two document reads, and nothing else.
# `gke` stays out because the relay has no per-task target check: a tool call
# names its project and cluster in its arguments, so a task confined to one
# cluster could read any other through it. Its kubectl and gcloud already reach
# its target through /v1/exec. `answer_query` stays out because every agent of
# an install shares its small daily quota. Widened only by pull request.
PROFILE_SERVER_TOOLS: dict[str, frozenset[str]] = {
    "developer_knowledge": frozenset({"get_documents", "search_documents"}),
}
RULE_PROFILE_SERVER = "gcp.mcp.profile-server"
RULE_PROFILE_TOOL = "gcp.mcp.profile-tool"


def _validate_servers(servers: tuple[McpServer, ...]) -> None:
    """Refuse a table that cannot enforce what it appears to say. Raises at import."""
    names: set[str] = set()
    for index, server in enumerate(servers):
        where = f"MCP_SERVERS[{index}]"
        if server.name in names:
            raise ValueError(f"{where}: server name {server.name!r} is already used")
        names.add(server.name)
        if not server.name or "/" in server.name:
            raise ValueError(f"{where}: server name must be one non-empty path segment")
        if not server.host.endswith(".googleapis.com"):
            raise ValueError(f"{where}: host {server.host!r} is not a Google API host")
        if not server.path.startswith("/"):
            raise ValueError(f"{where}: path {server.path!r} must start with /")
        if not server.tools or not all(isinstance(tool, str) and tool for tool in server.tools):
            raise ValueError(f"{where}: tools must be a non-empty set of names")


_validate_servers(MCP_SERVERS)


class _DuplicateKey(ValueError):
    """A JSON object named the same key twice."""


def _refuse_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """`object_pairs_hook` that refuses a repeated key.

    Python keeps the last of two equal keys and other parsers keep the first,
    so `{"name": "get_cluster", "name": "patch_k8s_resource"}` would be
    evaluated as one tool and could be run upstream as the other. The broker
    forwards its own re-serialisation, so the upstream sees what was evaluated
    either way; this refuses the request outright, rather than relying on that.
    """
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise _DuplicateKey(key)
        seen[key] = value
    return seen


def k8s_tool_clusters(server_name: str, message: dict[str, Any] | None) -> list[tuple[str, str, str]] | None:
    """The clusters a gke in-cluster tool call names, or None when it isn't one.

    Strict, so one readable name can't vouch for a call that names another the
    broker can't read: every string argument that looks like a resource name
    (it mentions projects, locations, zones or clusters, in any case or
    encoding the broker doesn't decode) has to be exactly one cluster's
    resource name, and at least one has to be. Otherwise the list is empty: a
    call the broker can't tie to a cluster, which the caller refuses while any
    cluster is excluded. So is a `-` location, which is every location.
    """
    if server_name != "gke" or not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") not in GKE_K8S_TOOLS:
        return None
    arguments = params.get("arguments")
    values = list(arguments.values()) if isinstance(arguments, dict) else []
    clusters = []
    while values:
        value = values.pop()
        if isinstance(value, dict):
            values.extend(value.values())
        elif isinstance(value, list):
            values.extend(value)
        elif isinstance(value, str) and RESOURCE_LIKE.search(value):
            match = CLUSTER_RESOURCE.fullmatch(value)
            if match is None or match["location"] == "-":
                return []
            clusters.append((match["project"], match["location"], match["cluster"]))
    return clusters


def server(name: str, *, universe_domain: str = DEFAULT_UNIVERSE_DOMAIN) -> McpServer | None:
    """The table entry for `name` resolved against `universe_domain`, or None."""
    entry = _SERVERS_BY_NAME.get(name)
    if entry is None:
        return None
    try:
        host = credential_proxy_client.rewrite_google_api_host(entry.host, universe_domain)
    except ValueError:
        return None
    if host == entry.host:
        return entry
    return McpServer(entry.name, host, entry.path, entry.tools)


def parse(body: bytes) -> dict[str, Any] | None:
    """The request as one JSON object, or None if it is not exactly that.

    None for: bytes that are not UTF-8 JSON, a repeated key at any depth, a
    batch (a JSON array; refused rather than evaluated member by member, because
    one reply per refused member is a second protocol), or any other top-level
    value. Never raises.
    """
    try:
        message = json.loads(body.decode("utf-8"), object_pairs_hook=_refuse_duplicate_keys)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(message, dict):
        return None
    return message


def evaluate(server_name: str, message: dict[str, Any] | None) -> Decision:
    """Allow or refuse one relayed JSON-RPC message.

    Answers in this order:

    1. Server not in MCP_SERVERS -> ``gcp.mcp.server``.
    2. Not one JSON object (see `parse`), or `method` not a string ->
       ``gcp.mcp.unreadable-request``.
    3. Method not in RELAYED_METHODS -> ``gcp.mcp.method``.
    4. ``tools/call`` whose ``params.name`` is not a string in that server's
       set -> ``gcp.mcp.read-only``. A tool the server has never heard of
       answers the same way as a write tool: absence from the table is the
       refusal, so there is no list of tools to forget to add a new one to.
    5. Otherwise allowed, carrying the method for the audit line.

    Never raises.
    """
    entry = server(server_name)
    if entry is None:
        return Decision(
            allowed=False,
            rule_id=RULE_SERVER,
            message=(
                "This MCP server is not one the credential proxy relays. Servers are "
                "added to mcp_policy.MCP_SERVERS by pull request."
            ),
        )
    if message is None or not isinstance(message.get("method"), str):
        return Decision(
            allowed=False,
            rule_id=RULE_UNREADABLE,
            message=(
                "The credential proxy relays one JSON-RPC message per request: a single "
                "object with no repeated keys and a string method. Batches are refused."
            ),
        )
    method = message["method"]
    if method not in RELAYED_METHODS:
        return Decision(
            allowed=False,
            rule_id=RULE_METHOD,
            message=(
                "The credential proxy relays only initialize, ping, tools/list and "
                "tools/call to remote MCP servers."
            ),
        )
    if method == METHOD_TOOLS_CALL:
        params = message.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        if not isinstance(name, str) or name not in entry.tools:
            return Decision(
                allowed=False,
                rule_id=RULE_READ_ONLY,
                message=(
                    f"The credential proxy allows only the read-only tools of the "
                    f"{entry.name} MCP server; this tool is not one of them. Changes to "
                    f"cloud resources go through a pull request, not an MCP tool."
                ),
            )
    return Decision(allowed=True, rule_id=method, message="")


def evaluate_for_profile(server_name: str, message: dict[str, Any] | None) -> Decision:
    """`evaluate`, narrowed to PROFILE_SERVER_TOOLS for a profile worker.

    The table's own answer first, so every refusal `evaluate` gives a profile
    worker reads the same as anyone's. Then a server outside the profile set
    answers ``gcp.mcp.profile-server``, and a ``tools/call`` outside its tools
    answers ``gcp.mcp.profile-tool``. Never raises.
    """
    decision = evaluate(server_name, message)
    if not decision.allowed:
        return decision
    tools = PROFILE_SERVER_TOOLS.get(server_name)
    if tools is None:
        return Decision(
            allowed=False,
            rule_id=RULE_PROFILE_SERVER,
            message=(
                f"Profile workers may not use the {server_name} MCP server. Use kubectl "
                f"or gcloud, which the credential proxy holds to the task's target."
            ),
        )
    if decision.rule_id == METHOD_TOOLS_CALL:
        name = message["params"]["name"]  # evaluate() admitted a string name
        if name not in tools:
            return Decision(
                allowed=False,
                rule_id=RULE_PROFILE_TOOL,
                message=f"Profile workers may use only {', '.join(sorted(tools))} on the {server_name} MCP server.",
            )
    return decision


def refusal(message: dict[str, Any] | None, decision: Decision) -> dict[str, Any] | None:
    """The JSON-RPC reply that carries a refusal to the model, or None.

    A refused ``tools/call`` answers as a tool *result* with ``isError: true``:
    that is what Hermes hands the model as the call's output, so the model reads
    SECURITY_POLICY_BLOCKED and the rule id where it reads every other tool
    failure. Any other refused request with an id answers as a JSON-RPC error.
    A notification (no id) gets None, and the handler answers HTTP 403 with no
    JSON-RPC body, because JSON-RPC forbids replying to one.
    """
    request_id = message.get("id") if message is not None else None
    if message is None:
        return {
            "jsonrpc": JSONRPC_VERSION,
            "id": None,
            "error": {"code": JSONRPC_INVALID_REQUEST, "message": _blocked_text(decision)},
        }
    if request_id is None:
        return None
    if message.get("method") == METHOD_TOOLS_CALL:
        return {
            "jsonrpc": JSONRPC_VERSION,
            "id": request_id,
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": _blocked_text(decision)}],
            },
        }
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "error": {"code": JSONRPC_METHOD_NOT_FOUND, "message": _blocked_text(decision)},
    }


def _blocked_text(decision: Decision) -> str:
    """The text the model reads: the code, the message, and the rule on its own line.

    The same three parts, in the same order, that `credential_proxy_client`
    prints for a refused command, so one pattern reads both.
    """
    return f"SECURITY_POLICY_BLOCKED: {decision.message}\npolicy rule: {decision.rule_id}"


def filter_tools_list(server_name: str, body: bytes, allowed: frozenset[str] | None = None) -> bytes | None:
    """The upstream `tools/list` reply with every tool outside the table removed.

    Returns the re-serialised reply, or None when the body is not a JSON-RPC
    result carrying a `tools` array, which the handler answers as an upstream
    fault rather than passing on unfiltered. A JSON-RPC *error* reply has no
    tools to filter and comes back unchanged. A `nextCursor` is dropped: a later
    page would be fetched with a `tools/list` that this filters too, but no
    server in the table pages, and dropping it keeps that an assumption that
    fails closed. `allowed`, when given, narrows the table's set further (a
    profile worker's, PROFILE_SERVER_TOOLS).
    """
    entry = server(server_name)
    if entry is None:
        return None
    tools = entry.tools if allowed is None else entry.tools & allowed
    try:
        reply = json.loads(body.decode("utf-8"), object_pairs_hook=_refuse_duplicate_keys)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(reply, dict):
        return None
    if "error" in reply and "result" not in reply:
        return body
    result = reply.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return None
    result["tools"] = [
        tool
        for tool in result["tools"]
        if isinstance(tool, dict)
        and isinstance(tool.get("name"), str)
        and tool["name"] in tools
    ]
    result.pop("nextCursor", None)
    return json.dumps(reply, separators=(",", ":")).encode("utf-8")


def metadata_tool_clusters(server_name: str, message: dict[str, Any] | None) -> list[tuple[str, str, str]] | None:
    """The cluster a gke cluster-metadata tool call names, or None when it isn't one.

    Read from the arguments that carry the resource name (METADATA_NAME_ARGUMENTS),
    each held whole to its grammar (a node pool's for get_node_pool, either a
    cluster's or a node pool's for run_preflight_check), so a field
    mask that names `locations` is left alone. At least one has to be there and
    every one present has to match; otherwise the list is empty, a call the
    broker can't tie to a cluster, which the caller refuses while any cluster is
    excluded. So is a `-` location.
    """
    if server_name != "gke" or not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    if not isinstance(params, dict) or params.get("name") not in GKE_CLUSTER_METADATA_TOOLS:
        return None
    arguments = params.get("arguments")
    arguments = arguments if isinstance(arguments, dict) else {}
    tool_name = params.get("name")
    if tool_name == NODE_POOL_TOOL:
        grammars = (NODE_POOL_RESOURCE,)
    elif tool_name == PREFLIGHT_CHECK_TOOL:
        grammars = (CLUSTER_RESOURCE, NODE_POOL_RESOURCE)
    else:
        grammars = (CLUSTER_RESOURCE,)
    clusters = []
    for key in METADATA_NAME_ARGUMENTS:
        if key not in arguments:
            continue
        value = arguments[key]
        match = None
        if isinstance(value, str):
            for grammar in grammars:
                match = grammar.fullmatch(value)
                if match is not None:
                    break
        if match is None or match["location"] == "-":
            return []
        clusters.append((match["project"], match["location"], match["cluster"]))
    return clusters


def filter_listing_reply(tool: str, body: bytes, excluded) -> bytes | None:
    """A gke listing tool's JSON-RPC reply less the clusters (or the operations on
    clusters) for which excluded(project, location, cluster) is true, or None
    when the reply isn't a shape the broker can read, which the caller refuses.

    The server answers in two places, `content[].text` (a JSON document) and
    `structuredContent`, each holding the list, whose items are JSON objects or
    JSON strings encoding one. Each is filtered and written back in the form it
    came in. Every item has to name its cluster through its link; one that
    doesn't makes the whole reply unreadable. So does a reply with neither
    carrier, or a carrier without the list: that fails closed, including an empty
    listing whose server leaves the empty list out.
    """
    key = GKE_LISTING_TOOLS.get(tool)
    if key is None:
        return body
    try:
        message = json.loads(body)
    except ValueError:
        return None
    result = message.get("result") if isinstance(message, dict) else None
    if not isinstance(result, dict) or result.get("isError"):
        return body

    def keep(items):
        if not isinstance(items, list):
            return None
        kept = []
        for item in items:
            obj = item
            if isinstance(item, str):
                try:
                    obj = json.loads(item)
                except ValueError:
                    return None
            link = obj.get(LISTING_LINK_KEYS[key]) if isinstance(obj, dict) else None
            match = LINKED_CLUSTER.search(link) if isinstance(link, str) else None
            if match is None:
                return None
            if not excluded(match["project"], match["location"], match["cluster"]):
                kept.append(item)
        return kept

    carriers = 0
    for entry in result.get("content") or []:
        if not isinstance(entry, dict) or entry.get("type") != "text":
            return None
        try:
            document = json.loads(entry.get("text", ""))
        except ValueError:
            return None
        if not isinstance(document, dict) or key not in document:
            return None
        kept = keep(document[key])
        if kept is None:
            return None
        entry["text"] = json.dumps({**document, key: kept}, separators=(",", ":"))
        carriers += 1
    structured = result.get("structuredContent")
    if structured is not None:
        if not isinstance(structured, dict) or key not in structured:
            return None
        kept = keep(structured[key])
        if kept is None:
            return None
        result["structuredContent"] = {**structured, key: kept}
        carriers += 1
    if not carriers:
        return None
    return json.dumps(message, separators=(",", ":")).encode()
