#!/usr/bin/env python3
"""Which remote MCP calls the credential proxy relays for the agent.

The broker's `POST /v1/mcp/<server>` route forwards one JSON-RPC message from
the agent's `mcp-remote` child to a remote MCP server on the broker's own
credential. This module is the whole of what decides whether it may: a table
of servers, each with the exact tool names it may call, in the style of
`api_policy.API_READ_ROUTES`, reviewed as a diff and widened only by pull
request. That holds for every entry: its host, its tools and its credential
mode change only in this file. An admin of an install turns an external entry
on; the host, the tools and the mode are not the admin's to change.

**The table is the enforcement.** The token the broker forwards carries the
`cloud-platform` scope, and the GKE server offers tools that create clusters
and patch workloads on it. This table decides what reaches Google, and,
through `filter_tools_list`, what the model is offered. A Hermes
`tools.include` list in an agent config can narrow that offer further, but
nothing here depends on one. A name missing here is refused whatever the model
was offered, so a tool added upstream is refused until someone adds it by pull
request.

**Two credential modes.** A `google` entry is a Google API host and gets the
broker's Google token. A `static-header` entry is a vendor's hosted server
outside Google (an external entry): its credential is one key, read from a
Secret, in the one header the entry names, and never the Google token. An
external entry also holds the text the model reads about it: `initialize` and
`tools/list` are answered from the entry (`served_initialize`,
`served_tools_list`), so the server's own text reaches the model only as a
tool result. MCP_SERVERS holds no external entry yet, and the relay's handler
does not call the functions for one yet: it refuses a request that the policy
allows for an external entry as a server it does not relay (`not_relayed`).

Standard library only, like `api_policy`: the process holding the credential
imports it, and so do its tests. `Decision` is reused from `command_policy` so
the audit line names a rule the same way for every door.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, replace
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
METHOD_INITIALIZE = "initialize"
METHOD_TOOLS_CALL = "tools/call"
METHOD_TOOLS_LIST = "tools/list"

# Rule ids, in the order `evaluate` answers. The audit line and the refusal
# carry them verbatim. None of the messages repeat caller text: the
# conformance suite (A1) holds every refusal to that.
RULE_SERVER = "gcp.mcp.server"
RULE_UNREADABLE = "gcp.mcp.unreadable-request"
RULE_METHOD = "gcp.mcp.method"
RULE_READ_ONLY = "gcp.mcp.read-only"
# The same three answers for an external entry, under a prefix that is not
# `gcp.`: what is refused there is not a Google call.
RULE_EXTERNAL_UNREADABLE = "external.mcp.unreadable-request"
RULE_EXTERNAL_METHOD = "external.mcp.method"
RULE_EXTERNAL_READ_ONLY = "external.mcp.read-only"

# The credential modes. The mode is part of an entry in this file, never
# something an admin sets.
CREDENTIAL_GOOGLE = "google"  # the broker's Google token, to a Google API host
CREDENTIAL_STATIC_HEADER = "static-header"  # one key of a Secret, in one fixed header
GOOGLE_API_HOST_SUFFIX = ".googleapis.com"
# Names that no external entry may have as a host, each with every name
# under it: other domains of Google (the key of a vendor is not for Google),
# and names that only resolve inside a cluster, a network or a machine.
EXTERNAL_HOST_REFUSED_DOMAINS = (
    "google.com",
    "googleusercontent.com",
    "gcr.io",
    "pkg.dev",
    "goog",
    "internal",
    "local",
    "localhost",
    "svc",
    "arpa",
    "test",
    "invalid",
)
UPSTREAM_PORT = 443

# What `_validate_servers` holds the fields of an external entry to. A host or
# a site is a lower-case DNS name of two labels or more whose last label starts
# with a letter, so an IP address is not one. A path and a fixed query hold no
# `?`, `#`, space or control character, so neither can end the other or start
# a second header line.
EXTERNAL_HOST_SHAPE = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z"
)
EXTERNAL_PATH_SHAPE = re.compile(r"/[A-Za-z0-9_.~/-]*\Z")
EXTERNAL_QUERY_SHAPE = re.compile(r"[A-Za-z0-9_.~%=&,+-]*\Z")
EXTERNAL_HEADER_SHAPE = re.compile(r"[A-Za-z][A-Za-z0-9-]*\Z")
EXTERNAL_HEADER_VALUE_PREFIX_SHAPE = re.compile(r"(?:[A-Za-z]+ )?\Z")
EXTERNAL_TOOL_NAME_SHAPE = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
# Headers that cannot carry the key, in lower case: those the relay writes
# itself (an entry that named one would put the key into a second copy of it),
# and those that a hop of the connection reads or removes.
EXTERNAL_HEADER_REFUSED = frozenset(
    {
        "accept",
        "connection",
        "content-length",
        "content-type",
        "cookie",
        "expect",
        "forwarded",
        "host",
        "keep-alive",
        "mcp-protocol-version",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "user-agent",
        "x-goog-user-project",
    }
)
PATH_DOT_SEGMENTS = frozenset({".", ".."})
PROTOCOL_VERSION_SHAPE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
TOOL_INPUT_SCHEMA_TYPE = "object"
# `serverInfo.version` of an `initialize` the broker answers itself: it says
# who answered, because the broker does not know the version of the server.
SERVED_SERVER_VERSION = "credential-proxy"

# Why a `tools/call` to an external entry failed after the table allowed it.
# `tool_failure` turns each into the text the model reads: the code word, the
# cause, and what to do. No text holds a value of the caller, of the server or
# of the key.
FAILURE_NO_CREDENTIAL = "EXTERNAL_MCP_NO_CREDENTIAL"
FAILURE_CREDENTIAL_NOT_SENDABLE = "EXTERNAL_MCP_CREDENTIAL_NOT_SENDABLE"
FAILURE_CREDENTIAL_REFUSED = "EXTERNAL_MCP_CREDENTIAL_REFUSED"
FAILURE_RATE_LIMITED = "EXTERNAL_MCP_RATE_LIMITED"
FAILURE_BUSY = "EXTERNAL_MCP_BUSY"
FAILURE_UNREACHABLE = "EXTERNAL_MCP_UNREACHABLE"
FAILURE_TEXTS = {
    FAILURE_NO_CREDENTIAL: (
        "The credential proxy has no credential for this MCP server. An admin of the install "
        "must put the key into the Secret that the PlatformAgent names for this server."
    ),
    FAILURE_CREDENTIAL_NOT_SENDABLE: (
        "The key for this MCP server holds a character that cannot go into a request header. "
        "An admin of the install must write the Secret again with the key value only."
    ),
    FAILURE_CREDENTIAL_REFUSED: (
        "The MCP server refused the credential of the install. An admin of the install must "
        "check that the key is valid, is not expired, and may use this server."
    ),
    FAILURE_RATE_LIMITED: (
        "The MCP server answered that its rate limit is reached. Wait before the next call, "
        "and make fewer calls."
    ),
    FAILURE_BUSY: (
        "The credential proxy already has as many calls to this MCP server in flight as it "
        "permits. Try this call again when they have ended."
    ),
    FAILURE_UNREACHABLE: (
        "The credential proxy could not reach the MCP server. Try again later. If it stays "
        "so, an admin of the install must check the network path from the install to the server."
    ),
}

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
class McpTool:
    """One tool of an external entry, with the text the broker serves for it.

    The description and the input schema are ours: reviewed in a pull request
    against a dated read of the live server, not passed on from it.
    """

    name: str
    description: str
    input_schema: dict[str, Any]  # plain JSON


@dataclass(frozen=True)
class McpServer:
    """One remote MCP server the broker relays to.

    The first four fields are the whole of a `google` entry. The others are
    fields of an external entry (`static-header`); `_validate_servers` holds
    each mode to its own fields.
    """

    name: str  # the path segment after MCP_RELAY_PREFIX
    host: str  # the upstream host, over HTTPS; "" in the table for an external entry (see `at_site`)
    path: str  # the upstream path, with its leading slash
    tools: frozenset[str]  # every tools/call name permitted
    credential_mode: str = CREDENTIAL_GOOGLE
    port: int = UPSTREAM_PORT
    # An external entry's closed list of (site, host) pairs. The admin picks a site; the host is ours.
    site_hosts: tuple[tuple[str, str], ...] = ()
    query: str = ""  # the fixed query, without its `?`; the caller adds nothing to it
    header: str = ""  # the one header the key goes in
    header_value_prefix: str = ""  # fixed text in front of the key, such as "Bearer "
    protocol_version: str = ""  # the MCP version `served_initialize` answers with
    tool_specs: tuple[McpTool, ...] = ()  # what `served_tools_list` serves; its names are `tools`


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
        if not server.tools or not all(isinstance(tool, str) and tool for tool in server.tools):
            raise ValueError(f"{where}: tools must be a non-empty set of names")
        if not isinstance(server.port, int) or server.port != UPSTREAM_PORT:
            raise ValueError(f"{where}: port {server.port!r} is not {UPSTREAM_PORT}")
        if server.credential_mode == CREDENTIAL_GOOGLE:
            if not server.host.endswith(GOOGLE_API_HOST_SUFFIX):
                raise ValueError(f"{where}: host {server.host!r} is not a Google API host")
            if not server.path.startswith("/"):
                raise ValueError(f"{where}: path {server.path!r} must start with /")
            if server.site_hosts or server.query or server.header or server.header_value_prefix or server.protocol_version or server.tool_specs:
                raise ValueError(f"{where}: a {CREDENTIAL_GOOGLE} entry sets no field of an external entry")
        elif server.credential_mode == CREDENTIAL_STATIC_HEADER:
            _validate_external(where, server)
        else:
            raise ValueError(f"{where}: credential mode {server.credential_mode!r} is not one this module knows")


def _is_google_api_host(host: str) -> bool:
    return host.endswith(GOOGLE_API_HOST_SUFFIX) or host == GOOGLE_API_HOST_SUFFIX[1:]


def _validate_external(where: str, server: McpServer) -> None:
    """The checks of an external entry: every field the broker would send or serve."""
    if server.host:
        raise ValueError(f"{where}: an external entry names its hosts in site_hosts, not in host")
    if not server.site_hosts:
        raise ValueError(f"{where}: an external entry needs a site")
    sites: set[str] = set()
    for pair in server.site_hosts:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError(f"{where}: site_hosts holds (site, host) pairs")
        site, host = pair
        for value in pair:
            if not isinstance(value, str) or not EXTERNAL_HOST_SHAPE.match(value):
                raise ValueError(f"{where}: site or host {value!r} is not a lower-case DNS name")
        if site in sites:
            raise ValueError(f"{where}: site {site!r} is already used")
        sites.add(site)
        # The key of an external entry must never go to a host under
        # googleapis.com: such a host belongs to a google entry.
        if _is_google_api_host(host):
            raise ValueError(f"{where}: host {host!r} is a Google API host, which only a {CREDENTIAL_GOOGLE} entry may name")
        if any(host == domain or host.endswith("." + domain) for domain in EXTERNAL_HOST_REFUSED_DOMAINS):
            raise ValueError(f"{where}: host {host!r} is a name of Google or an internal name")
    if not EXTERNAL_PATH_SHAPE.match(server.path):
        raise ValueError(f"{where}: path {server.path!r} must start with / and hold no query")
    segments = server.path.split("/")[1:]
    if "" in segments[:-1] or PATH_DOT_SEGMENTS & set(segments):
        raise ValueError(f"{where}: path {server.path!r} holds an empty or a dot segment")
    if not EXTERNAL_QUERY_SHAPE.match(server.query):
        raise ValueError(f"{where}: query {server.query!r} holds a character a fixed query may not")
    if not EXTERNAL_HEADER_SHAPE.match(server.header):
        raise ValueError(f"{where}: header {server.header!r} is not one header name")
    if server.header.lower() in EXTERNAL_HEADER_REFUSED:
        raise ValueError(f"{where}: header {server.header!r} is one the relay writes itself or a hop reads")
    if not EXTERNAL_HEADER_VALUE_PREFIX_SHAPE.match(server.header_value_prefix):
        raise ValueError(f"{where}: header value prefix {server.header_value_prefix!r} is not one word and a space")
    if not PROTOCOL_VERSION_SHAPE.match(server.protocol_version):
        raise ValueError(f"{where}: protocol version {server.protocol_version!r} is not a date")
    names = [tool.name for tool in server.tool_specs]
    if len(set(names)) != len(names) or frozenset(names) != server.tools:
        raise ValueError(f"{where}: tool_specs must describe each name in tools one time, and no other")
    for tool in server.tool_specs:
        if not EXTERNAL_TOOL_NAME_SHAPE.match(tool.name):
            raise ValueError(f"{where}: tool name {tool.name!r} holds a character a tool name may not")
        if not isinstance(tool.description, str) or not tool.description.strip():
            raise ValueError(f"{where}: tool {tool.name!r} needs a description")
        if not isinstance(tool.input_schema, dict) or tool.input_schema.get("type") != TOOL_INPUT_SCHEMA_TYPE:
            raise ValueError(f"{where}: tool {tool.name!r} needs an input schema of type {TOOL_INPUT_SCHEMA_TYPE}")
        try:
            plain = json.loads(json.dumps(tool.input_schema, allow_nan=False))
        except (TypeError, ValueError):
            plain = None
        if plain != tool.input_schema:
            raise ValueError(f"{where}: the input schema of tool {tool.name!r} is not plain JSON")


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
    # An external entry names no Google host here, so no universe domain
    # rewrites it: under a custom one it is the same entry. A universe domain
    # that is not valid gives no entry, external or not.
    try:
        host = credential_proxy_client.rewrite_google_api_host(entry.host, universe_domain)
    except ValueError:
        return None
    if host == entry.host:
        return entry
    return replace(entry, host=host)


def is_external(entry: McpServer) -> bool:
    """True for an entry outside Google: one that must never get the Google token."""
    return entry.credential_mode != CREDENTIAL_GOOGLE


def at_site(entry: McpServer, site: Any) -> McpServer | None:
    """An external entry with the host of `site`, or None for a site outside its closed list.

    The site is the one value of the install's configuration that picks a
    host, and it only picks: the host comes from the entry.
    """
    if not is_external(entry) or not isinstance(site, str):
        return None
    host = dict(entry.site_hosts).get(site)
    if host is None:
        return None
    return replace(entry, host=host)


def request_target(entry: McpServer) -> str:
    """The upstream request target: the entry's path and, if it has one, its fixed query.

    Built from the entry alone, so no caller text can add to the query or
    change it.
    """
    return f"{entry.path}?{entry.query}" if entry.query else entry.path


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


def not_relayed() -> Decision:
    """The refusal for a server the relay does not relay: ``gcp.mcp.server``.

    `evaluate` answers it for a name outside the table. The relay's handler
    answers it too for a request that the policy allows for an external entry,
    while no handler serves one.
    """
    return Decision(
        allowed=False,
        rule_id=RULE_SERVER,
        message=(
            "This MCP server is not one the credential proxy relays. Servers are "
            "added to mcp_policy.MCP_SERVERS by pull request."
        ),
    )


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

    For an external entry, steps 2 to 4 answer ``external.mcp.unreadable-request``,
    ``external.mcp.method`` and ``external.mcp.read-only``, and step 4 has a
    text of its own. An external entry lists read tools only, and a write tool
    has no other path.

    Never raises.
    """
    entry = server(server_name)
    if entry is None:
        return not_relayed()
    external = is_external(entry)
    if message is None or not isinstance(message.get("method"), str):
        return Decision(
            allowed=False,
            rule_id=RULE_EXTERNAL_UNREADABLE if external else RULE_UNREADABLE,
            message=(
                "The credential proxy relays one JSON-RPC message per request: a single "
                "object with no repeated keys and a string method. Batches are refused."
            ),
        )
    method = message["method"]
    if method not in RELAYED_METHODS:
        return Decision(
            allowed=False,
            rule_id=RULE_EXTERNAL_METHOD if external else RULE_METHOD,
            message=(
                "The credential proxy relays only initialize, ping, tools/list and "
                "tools/call to remote MCP servers."
            ),
        )
    if method == METHOD_TOOLS_CALL:
        params = message.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        refused = not isinstance(name, str) or name not in entry.tools
        if refused and external:
            return Decision(
                allowed=False,
                rule_id=RULE_EXTERNAL_READ_ONLY,
                message=(
                    f"The credential proxy allows only the read-only tools that it lists for "
                    f"the {entry.name} MCP server; this tool is not one of them. No tool that "
                    f"writes to that service is available."
                ),
            )
        if refused:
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
    profile worker's, PROFILE_SERVER_TOOLS). None also for an external entry,
    whose list comes from `served_tools_list`.
    """
    entry = server(server_name)
    if entry is None or is_external(entry):
        # An external entry's list is served from the entry (`served_tools_list`);
        # the server's own list, with its own text, is never passed on.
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


def served_initialize(entry: McpServer, message: dict[str, Any] | None) -> dict[str, Any] | None:
    """The `initialize` reply the broker gives for an external entry, itself.

    It holds the entry's protocol version, the tools capability and the
    entry's name, and no `instructions`: free text of the server is not passed
    to the model. None when the entry is not external or the message is not an
    `initialize` request with an id.
    """
    if not is_external(entry) or not _is_request(message, METHOD_INITIALIZE):
        return None
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": message["id"],
        "result": {
            "protocolVersion": entry.protocol_version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": entry.name, "version": SERVED_SERVER_VERSION},
        },
    }


def served_tools_list(
    entry: McpServer, message: dict[str, Any] | None, allowed: frozenset[str] | None = None
) -> dict[str, Any] | None:
    """The `tools/list` reply the broker gives for an external entry, from the entry.

    Each tool has the reviewed description and input schema of the entry, in
    the entry's order. `allowed`, when given, narrows the list; an empty set
    serves no tool. None when the entry is not external or the message is not
    a `tools/list` request with an id.
    """
    if not is_external(entry) or not _is_request(message, METHOD_TOOLS_LIST):
        return None
    tools = [
        {"name": tool.name, "description": tool.description, "inputSchema": copy.deepcopy(tool.input_schema)}
        for tool in entry.tool_specs
        if allowed is None or tool.name in allowed
    ]
    return {"jsonrpc": JSONRPC_VERSION, "id": message["id"], "result": {"tools": tools}}


def tool_failure(message: dict[str, Any] | None, failure: str) -> dict[str, Any] | None:
    """The reply for a `tools/call` to an external entry that the table allowed and that then failed.

    A tool result with ``isError: true``, for the handler to send on HTTP 200,
    so the model reads the cause and the action where it reads every other
    tool failure. `failure` is one of the FAILURE_ codes; another value raises
    KeyError. None when the message is not a `tools/call` request with an id.
    """
    text = f"{failure}: {FAILURE_TEXTS[failure]}"
    if not _is_request(message, METHOD_TOOLS_CALL):
        return None
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": message["id"],
        "result": {"isError": True, "content": [{"type": "text", "text": text}]},
    }


def _is_request(message: dict[str, Any] | None, method: str) -> bool:
    """True for a JSON-RPC request (it has an id) of `method`."""
    return isinstance(message, dict) and message.get("method") == method and message.get("id") is not None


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
