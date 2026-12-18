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
as the route table is registered. After the handler answers below 400, the
wrapper records the turn on chat_metrics' registry under ``api_server``, which
the plugin labels ``api``. The registry comes from
``gateway/chat_turn_metrics.py``'s loader, installed earlier in the image, which
puts the plugins directory on ``sys.path``, imports once and logs once at INFO
when the plugin is missing; any other failure is logged at WARNING. A turn carrying any
non-empty value of one of three headers is no person's and is not counted:
``X-Kube-Agents-Relay`` (the hermes-bridge's relayed turns, a chat message the
A2A gateway already counted or an inject-door turn the docs keep out, and the
deploy's connectivity ping), ``X-Kube-Agents-Wake-Turn`` (a Hermes wake
self-post) and ``X-Kube-Agents-Eval-Run`` (an eval harness turn).

The session chat routes (``/api/sessions/{session_id}/chat`` and its
``/chat/stream``) are counted the other way round, only on an opt-in marker:
the web console sends a person's turns there, and so do machine posters (the
session-KV triage daemon, the pubsub adapter). A turn answered below 400 that
carries a non-empty ``X-Kube-Agents-Person-Turn`` (the web console sets
``web-console``) is recorded under ``api_server`` like an agent-API turn, since
it reaches the same port; one without it is not counted, so a machine poster
that forgets a marker can never read as a person. A script that sends a turn
through the console (the CI deploy's probe) sends ``X-Kube-Agents-Relay``, which
the console passes on beside its person mark, and a turn carrying both is not
counted. The header is self-asserted, like the others: anyone holding the API
key could set it, and the most it does is keep an install's model-run cron jobs running. The helper is appended to the module; the marker
is the trailing comment on the inserted line.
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

# Headers whose presence, with any non-empty value, marks a turn no person sent:
# the relay mark (the hermes-bridge sends `hermes-bridge`, hack/ci-deploy.sh's
# connectivity ping and hack/web-console-probe.sh's console turns `ci-deploy`), a Hermes wake self-post (kanban_wake_guard.py's
# WAKE_HEADER) and an eval harness turn (eval_run_tag.py's header).
RELAY_HEADER = "X-Kube-Agents-Relay"
WAKE_HEADER = "X-Kube-Agents-Wake-Turn"
EVAL_RUN_HEADER = "X-Kube-Agents-Eval-Run"
UNCOUNTED_HEADERS = (RELAY_HEADER, WAKE_HEADER, EVAL_RUN_HEADER)
COUNTED_ROUTES = (
    ("POST", "/v1/chat/completions"),
    ("POST", "/v1/responses"),
    ("POST", "/v1/runs"),
)
# The opt-in mark a person's session chat turn carries (the web console's
# personTurnHeader in a2a/cmd/web-console/main.go), and the routes it counts on.
PERSON_TURN_HEADER = "X-Kube-Agents-Person-Turn"
PERSON_TURN_ROUTES = (
    ("POST", "/api/sessions/{session_id}/chat"),
    ("POST", "/api/sessions/{session_id}/chat/stream"),
)
# The first status that is not an answered turn.
STATUS_CEILING = 400
# The Hermes platform name chat_metrics labels `api`.
PLATFORM = "api_server"
# A person's session turn reaches the same API port, so it shares that label.
PERSON_TURN_PLATFORM = PLATFORM
# The helper's own logger; it binds every name it reads, so an upstream rename
# in api_server.py cannot leave it reading a global that is gone.
LOGGER_NAME = "kube-agents.api-inbound-count"

HELPER = f'''

# {MARKER}: an agent-API turn a person sent is an inbound chat message
# (deploy/docker/patches/apply_api_inbound_count.py).
_KUBE_API_UNCOUNTED_HEADERS = {UNCOUNTED_HEADERS!r}
_KUBE_API_INBOUND_ROUTES = frozenset({COUNTED_ROUTES!r})
_KUBE_API_INBOUND_STATUS_CEILING = {STATUS_CEILING}
_KUBE_API_INBOUND_PLATFORM = "{PLATFORM}"
_KUBE_PERSON_TURN_HEADER = "{PERSON_TURN_HEADER}"
_KUBE_PERSON_TURN_ROUTES = frozenset({PERSON_TURN_ROUTES!r})
_KUBE_PERSON_TURN_PLATFORM = "{PERSON_TURN_PLATFORM}"
import functools as _kube_functools  # noqa: E402
import logging as _kube_logging  # noqa: E402
_KUBE_API_INBOUND_LOGGER = _kube_logging.getLogger("{LOGGER_NAME}")


def _kube_count_api_inbound(method, path, handler):
    """Wrap a counted route's handler; return any other handler unchanged.

    An agent-API route counts every turn no kube-agents header marks; a session
    chat route counts only a turn that carries the person-turn header."""
    if (method, path) in _KUBE_API_INBOUND_ROUTES:
        platform, opt_in = _KUBE_API_INBOUND_PLATFORM, False
    elif (method, path) in _KUBE_PERSON_TURN_ROUTES:
        platform, opt_in = _KUBE_PERSON_TURN_PLATFORM, True
    else:
        return handler

    @_kube_functools.wraps(handler)
    async def _kube_counted(request):
        response = await handler(request)
        try:
            status = getattr(response, "status", _KUBE_API_INBOUND_STATUS_CEILING)
            marked = any(str(request.headers.get(name, "")).strip() for name in _KUBE_API_UNCOUNTED_HEADERS)
            person = bool(str(request.headers.get(_KUBE_PERSON_TURN_HEADER, "")).strip())
            if status < _KUBE_API_INBOUND_STATUS_CEILING and not marked and (person or not opt_in):
                from gateway.chat_turn_metrics import load_registry as _kube_load_chat_registry
                registry = _kube_load_chat_registry()  # None, logged once, without the plugin
                if registry is not None:
                    registry.record_inbound(platform)
        except Exception as exc:  # the count never costs a turn
            _KUBE_API_INBOUND_LOGGER.warning("api inbound count failed: %s", exc)
        return response

    return _kube_counted
'''


def apply(root: Path) -> None:
    patch = patchlib.Patch(root, API_SERVER_RELATIVE, prefix="api-inbound-count")
    patch.refuse_if_patched(MARKER)
    patch.substitute(ROUTES_ANCHOR, ROUTES_REPLACEMENT, label="connect() route registration")
    patch.append(HELPER)
    patch.commit("an agent-API turn a person sent counts on the chat_metrics inbound registry")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
