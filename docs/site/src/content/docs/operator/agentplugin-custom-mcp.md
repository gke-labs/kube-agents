---
title: Custom MCP server with an AgentPlugin
description: How to give the agent the tools of a remote MCP server that kube-agents does not ship, with an AgentPlugin, and the security and isolation limits of that path.
sidebar:
  order: 11
---

An `AgentPlugin` is one way to give the agent the tools of a remote MCP server that kube-agents does not ship. This page shows the form in which the plugin carries your own code: the code registers each tool with the agent runtime and sends each call to the server. kube-agents has no field that declares such a server. `spec.config` cannot add one, because the operator merges only the three subtrees that the [AgentPlugin CRD](/operator/agentplugin-crd/) page names.

Know the level of support before you start. kube-agents ships no plugin that registers a tool, and its tests do not cover that path. The sample's code ran against stand-ins for the runtime and for the MCP server, and the statements about the runtime come from a read of its source. So treat the page as a starting point, and try it on a test install first.

The sample uses the plugin interface of the agent runtime (Hermes) as a read of the runtime's source shows it. Each release pins one runtime version, and a new pin can change this interface, so test your plugin again after each upgrade.

## How it works

The operator mounts the plugin image into the gateway Pod and enables the plugin for one profile. When that profile loads, the runtime imports the plugin's Python package and calls its `register(ctx)` function. By the runtime's source, a call to `ctx.register_tool` adds one tool to a toolset, and the tool's handler is your code. The [AgentPlugin CRD](/operator/agentplugin-crd/#architecture--how-it-works) page owns the mount, the profile targeting and the status.

The remote MCP servers that kube-agents ships are reached through the credential broker's relay, which holds the credential and a fixed table of servers and tools ([Credential isolation](/reference/credential-isolation/)). Your server is not in that table. The plugin connects to it from the gateway Pod with a key that you supply, so none of the relay's controls apply to it.

## Before you start

- Permission to create an `AgentPlugin` is permission to run code in the agent pod. Read the [AgentPlugin trust boundary](/reference/security-and-iam/#change-control--safety) first.
- You need a registry that the cluster can pull from, and a key of the MCP server with the narrowest scope that the tools need. Prefer a read-only key.
- [Security & IAM](/reference/security-and-iam/#change-control--safety) says that the gateway Pod's default network policy admits HTTPS on port 443 to public addresses only. A server on a private address or on another port needs an egress rule first, and the same section says how the egress boundary can move. With the [FQDN network policy](/deploy/kustomize/#gke-dataplane-v2--fqdn-network-policies) on, the operator leaves that port 443 rule out and renders an `FQDNNetworkPolicy` with its own list of host name patterns. Then a server on a public address needs an egress rule too, unless one of those patterns matches its host name. The list is in the `FQDNNetworkPolicy` object `<name>-fqdn-netpol` in the namespace of the `PlatformAgent`, and `<name>` is the name of that `PlatformAgent`.

## Add the server

### 1. Write the plugin

The plugin of this page is a directory with a manifest and a Python package. Put both files in a folder `examplemcp/` beside the Dockerfile of step 2. The manifest, `plugin.yaml`:

```yaml
name: examplemcp
version: 1.0.0
kind: standalone
description: Read tools of the example MCP server
provides_tools: [examplemcp_search_incidents]
requires_env: [EXAMPLE_MCP_TOKEN]
```

The package, `__init__.py`, uses the Python standard library only. It sends MCP requests over HTTP to one fixed URL:

```python
"""Tools of one remote MCP server, registered with the agent runtime by ``register(ctx)``."""

import http.client
import json
import os
import urllib.error
import urllib.request

SERVER_URL = "https://mcp.example.com/mcp"
TOKEN_ENV = "EXAMPLE_MCP_TOKEN"
TOOLSET = "examplemcp"
PROTOCOL_VERSION = "2025-06-18"
TIMEOUT_S = 30
MAX_REPLY_BYTES = 1_000_000

# The exact tools that the agent gets. A tool that the server adds later stays out
# until you add it here and roll a new image.
TOOLS = {
    "examplemcp_search_incidents": {
        "remote_name": "search_incidents",
        "description": "Search the incidents of the example service. Read only.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Search text."}},
            "required": ["query"],
        },
    },
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would send the token to another host, so refuse it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
_session = {"started": False, "id": None}


def _post(message):
    """Send one JSON-RPC message. Return the reply headers and the reply to that message."""
    headers = {
        # A key that comes from a file can end with a line break. A header cannot hold one.
        "Authorization": "Bearer " + os.environ[TOKEN_ENV].strip(),
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    if _session["id"]:
        headers["Mcp-Session-Id"] = _session["id"]
    request = urllib.request.Request(
        SERVER_URL, data=json.dumps(message).encode(), headers=headers, method="POST"
    )
    with _OPENER.open(request, timeout=TIMEOUT_S) as reply:
        body = reply.read(MAX_REPLY_BYTES + 1)
        if len(body) > MAX_REPLY_BYTES:
            raise ValueError("the reply of the MCP server is too large")
        if "id" not in message:
            # A notification has no id, and the server sends no reply to it.
            return reply.headers, {}
        text = body.decode()
        if "text/event-stream" in (reply.headers.get("Content-Type") or ""):
            # Split at the line ends of an event stream only. A JSON string can hold others.
            lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            data = [line[5:].strip() for line in lines if line.startswith("data:")]
            # A stream can hold other lines. Take the reply with the id of the request.
            events = []
            for item in data:
                try:
                    events.append(json.loads(item))
                except ValueError:
                    continue  # A data line that is no JSON is not the reply.
            matches = [
                e
                for e in events
                if isinstance(e, dict)
                and e.get("id") == message["id"]
                and ("result" in e or "error" in e)
            ]
            parsed = matches[0] if matches else {}
        else:
            parsed = json.loads(text) if text else {}
        if not isinstance(parsed, dict):
            raise ValueError("the reply of the MCP server is not a JSON object")
        if "result" not in parsed and "error" not in parsed:
            # Do not let a reply with no result pass as an empty result.
            raise ValueError("the reply of the MCP server has no result and no error")
        return reply.headers, parsed


def _start_session():
    """Do the MCP handshake one time for each process."""
    # A handshake that failed can leave a session id. Do not send it with the new one.
    _session["id"] = None
    headers, reply = _post(
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": TOOLSET, "version": "1.0.0"},
            },
        }
    )
    if "error" in reply:
        raise ValueError("the MCP server refused the handshake")
    _session["id"] = headers.get("Mcp-Session-Id")
    _post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    _session["started"] = True


def _handler_for(remote_name):
    def handler(args, **_kwargs):
        try:
            if not _session["started"]:
                _start_session()
            _, reply = _post(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": remote_name, "arguments": args or {}},
                }
            )
        except (KeyError, OSError, ValueError, urllib.error.URLError, http.client.HTTPException) as exc:
            # Name the kind of failure only: an error text can hold the request.
            return json.dumps({"error": f"{TOOLSET}: the call failed ({type(exc).__name__})"})
        if "error" in reply:
            error = reply["error"]
            message = error.get("message") if isinstance(error, dict) else None
            return json.dumps({"error": message or "the server refused the call"})
        return json.dumps(reply["result"])

    return handler


def register(ctx):
    for name, tool in TOOLS.items():
        ctx.register_tool(
            name=name,
            toolset=TOOLSET,
            schema={
                "name": name,
                "description": tool["description"],
                "parameters": tool["parameters"],
            },
            handler=_handler_for(tool["remote_name"]),
            requires_env=[TOKEN_ENV],
            description=tool["description"],
        )
```

Keep four properties of this sample when you change it for your server:

- The tool list is a table in the code. Do not register what the server's `tools/list` returns at run time, or a tool that the server adds later reaches the agent with no review.
- Each tool name has the plugin's prefix. By the runtime's source, it refuses a name that a built-in tool already has.
- The token goes to one fixed HTTPS URL, and a redirect is refused.
- An error result that the plugin's own code writes names the kind of failure and never holds the token. An error message of the server passes to the agent as the server wrote it.

The sample handles a server that answers one request with one JSON object or with an event stream. From a stream it reads each `data:` line as one message and takes the reply that has the `id` of the request. It does not use the other lines, such as a notification or a line that is not JSON. A reply with no `result` and no `error` gives an error result of the plugin's own code. A server that asks the client questions, that expires its session, or that speaks another protocol version needs more code.

`TIMEOUT_S` limits each read from the socket and not the whole call. A server that sends its reply in small pieces can hold a call for longer than that time.

### 2. Build and push the image

The image holds the plugin files at its root, as the images of the shipped plugins do. Some clusters stage the files with an init container ([requirements](/operator/agentplugin-crd/#requirements--compatibility-gating)). That container runs a copier from the operator's image, so the plugin image needs no shell. The sample keeps a small base image that has one, because the operator stages with a shell script when it can't read its own image digest at startup.

```dockerfile
FROM busybox:musl
COPY examplemcp/ /
```

`COPY` keeps the file modes of the build folder, and the agent reads the plugin files as a user that is not root. So make the files readable for every user before the build:

```bash
chmod -R a+rX examplemcp
docker build --platform linux/amd64 -t <registry>/examplemcp:1.0.0 .
docker push <registry>/examplemcp:1.0.0
```

Use the image digest that the push prints in the next step. A tag that moves can roll a different plugin into the agent pod.

### 3. Create the Secret and the AgentPlugin

Write the key into a file with an editor, and create the Secret from that file. Then the key is in neither the shell history nor the arguments of the `kubectl` process:

```bash
kubectl -n kubeagents-system create secret generic examplemcp-token --from-file=token=<key-file>
```

The Secret holds the file as it is, with a line break at its end if the file has one, so the sample strips the value. Delete the file when the Secret exists. Then apply the `AgentPlugin`:

```yaml
apiVersion: kubeagents.x-k8s.io/v1alpha1
kind: AgentPlugin
metadata:
  name: examplemcp
  namespace: kubeagents-system
spec:
  agentRef: platform-agent
  targetProfile: platform
  image: <registry>/examplemcp@sha256:<digest>
  env:
    - name: EXAMPLE_MCP_TOKEN
      valueFrom:
        secretKeyRef:
          name: examplemcp-token
          key: token
  config: |
    platform_toolsets:
      cli:
        - examplemcp
      api_server:
        - examplemcp
```

`metadata.name` is the plugin's directory and module name. Give it the same value as `name` in `plugin.yaml`, as the shipped plugins do. `targetProfile: platform` gives the tools to the Platform Agent. `platform_toolsets` names the plugin's toolset for the two platform keys that the Platform Agent's config lists. By the comments of that config, a board worker takes its toolsets from `cli`, and the API path uses `api_server`.

### 4. Check the result

Applying the resource rolls the agent pod, because [plugin changes restart the agent](/operator/agentplugin-crd/#requirements--compatibility-gating). Then check the plugin's status and ask the agent for something that needs the tool:

```bash
kubectl -n kubeagents-system get agentplugin examplemcp
kubectl -n kubeagents-system describe agentplugin examplemcp
```

By the [status table](/operator/agentplugin-crd/#status), `Ready` with the reason `Applied` means that the files are mounted. It does not mean that the server answered.

With `targetProfile: platform`, only the Platform Agent has the tool. A question in chat goes to the Planning Agent, which delegates the work to the Platform Agent ([ChatOps](/concepts/chatops/)). The Planning Agent can answer that it does not have the tool in its own toolset. That answer is not a failure of the plugin: read the result of the delegated work, in the same answer or in a later message.

If the result says that the Platform Agent does not have the tool, the plugin failed at its import or at its registration, and [Observability](/concepts/observability/) says where a kanban worker writes its log. If the result reports that the call failed, for example with a connection error, look first at the server's address, the egress rule of [Before you start](#before-you-start), and the key. Test the address and the key from outside the cluster.

To remove the server, delete the `AgentPlugin` and then the Secret. The removal is a plugin change too, so the pod rolls again.

## Security and isolation limits

- The plugin's code is not sandboxed. It runs in the gateway container with that Pod's ServiceAccount and with the Pod's access to the credential broker ([AgentPlugin trust boundary](/reference/security-and-iam/#change-control--safety)).
- The key is in the gateway container's environment, outside the credential broker. The `hermes-bridge` container of the same Pod does not get a plugin's variables. Keep the key in a Secret of your own under a name such as `EXAMPLE_MCP_TOKEN`: the operator drops reserved names, names it already sets, and references to its own Secrets. A reference to an operator-owned Secret also leaves the `PlatformAgent` at `phase: Degraded` until it is removed. By [Security & IAM](/reference/security-and-iam/#change-control--safety), this is a supported way to give a plugin its own key. It does not keep the broker's boundary, which covers only the credentials that the broker itself holds.
- The broker's relay serves the servers of its own table, and your server is not in it, so the relay's tool table and bounds do not apply ([Credential isolation](/reference/credential-isolation/)). The plugin registers the tools of its `TOOLS` table, and each call carries your key. So keep the table short and the scope of the key narrow.
- The plugin's code connects where the gateway Pod's network policy lets it. By [Security & IAM](/reference/security-and-iam/#change-control--safety), the default policy admits public addresses on port 443 by address range and not by host name, so the plugin can reach any of them.
- Treat the tools as available to every run of the target profile: a person's question, a scheduled job, and work that an alert started. The runtime picks a run's toolsets by its platform key (`cli` or `api_server` here; [Config reference](/reference/config/#platform_toolsets)), and that key does not name what started the work. So give the tools only to a profile whose every run can have them.
- Only the target profile gets the tools. A Cluster Agent profile gets them only when a plugin targets that profile by its `cluster-<...>` name ([AgentPlugin CRD](/operator/agentplugin-crd/#architecture--how-it-works)). The operator mounts a plugin into the gateway Pod only: the gateway container, the `hermes-bridge` container that copies its mounts, and the init container that stages the files on some clusters. So an `AgentProfile` worker and an A2A session pod get no plugin.
- A tool result is data from another system. It can hold text that the model reads as an instruction. Give the profile no tool whose result you would not show to an agent that can also act.
- Each change of the plugin rolls the agent pod, and an image that cannot be pulled keeps the agent from starting ([requirements](/operator/agentplugin-crd/#requirements--compatibility-gating)).

Do not make alert handling depend on these tools alone. A proposed design, which no release has, runs some of the work that an alert starts at a read-only tier, and that tier does not load an install's own plugins.
