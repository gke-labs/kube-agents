"""Count an agent-API turn a person sent as an inbound chat message.

The idle policy (``agents/chat/scripts/cron_idle_policy.py``) holds the
model-run cron jobs once ``status.usage.lastHumanActiveTime`` is old, and that
field moves only when ``chatMessagesInboundTotal`` does. The chat_metrics
plugin counts that total on ``pre_gateway_dispatch``, which Hermes runs for a
platform adapter's events alone: the API server (``/v1/chat/completions``,
``/v1/responses``, ``/v1/runs``) runs its own turn lifecycle and never fires
it. So an install driven only through the agent API read as idle from its
creation, and its scheduled audits hibernated while people used it (#10207).

One anchored insertion in ``gateway/platforms/api_server.py``'s ``connect()``
wraps each handler of those three routes, and their ``/p/<profile>/`` mirrors,
as the route table is registered. The wrapper fires the plugin hook
``kube_api_inbound`` after the handler answers below 400, unless the request
carries the hermes-bridge's relay mark (``X-Kube-Agents-Relay: hermes-bridge``,
``a2a/hermes-bridge/api.go``): a relayed turn is a chat message the A2A
gateway already counted, or an inject-door turn the docs keep out of the
count. The wrapper's helper is appended to the module; the marker is the
trailing comment on the inserted line.
"""

from __future__ import annotations

import sys
from pathlib import Path

import patchlib

API_SERVER_RELATIVE = "gateway/platforms/api_server.py"

MARKER = "kube-agents patch: api_inbound_count"

ROUTES_ANCHOR = "            for method, path, handler in self._http_route_table():\n"

ROUTES_REPLACEMENT = ROUTES_ANCHOR + (
    f"                handler = _kube_count_api_inbound(method, path, handler)  # {MARKER}\n"
)

HOOK_NAME = "kube_api_inbound"
RELAY_HEADER = "X-Kube-Agents-Relay"
RELAY_VALUE = "hermes-bridge"
COUNTED_ROUTES = (
    ("POST", "/v1/chat/completions"),
    ("POST", "/v1/responses"),
    ("POST", "/v1/runs"),
)
# The first status that is not an answered turn.
STATUS_CEILING = 400

HELPER = f'''

# {MARKER}: an agent-API turn a person sent is an inbound chat message
# (deploy/docker/patches/apply_api_inbound_count.py).
_KUBE_API_INBOUND_HOOK = "{HOOK_NAME}"
_KUBE_API_RELAY_HEADER = "{RELAY_HEADER}"
_KUBE_API_RELAY_VALUE = "{RELAY_VALUE}"
_KUBE_API_INBOUND_ROUTES = frozenset({COUNTED_ROUTES!r})
_KUBE_API_INBOUND_STATUS_CEILING = {STATUS_CEILING}


def _kube_count_api_inbound(method, path, handler):
    """Wrap a counted route's handler; return any other handler unchanged."""
    if (method, path) not in _KUBE_API_INBOUND_ROUTES:
        return handler

    @wraps(handler)
    async def _kube_counted(request):
        response = await handler(request)
        try:
            status = getattr(response, "status", _KUBE_API_INBOUND_STATUS_CEILING)
            relayed = request.headers.get(_KUBE_API_RELAY_HEADER, "") == _KUBE_API_RELAY_VALUE
            if status < _KUBE_API_INBOUND_STATUS_CEILING and not relayed:
                from hermes_cli.lifecycle import invoke_hook as _kube_invoke_hook
                _kube_invoke_hook(_KUBE_API_INBOUND_HOOK, platform="api_server", path=path)
        except Exception as exc:  # the count never costs a turn
            logger.debug("api inbound count failed: %s", exc)
        return response

    return _kube_counted
'''


def apply(root: Path) -> None:
    patch = patchlib.Patch(root, API_SERVER_RELATIVE, prefix="api-inbound-count")
    patch.refuse_if_patched(MARKER)
    patch.substitute(ROUTES_ANCHOR, ROUTES_REPLACEMENT, label="connect() route registration")
    patch.append(HELPER)
    patch.commit("an agent-API turn a person sent fires kube_api_inbound for the inbound chat count")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
