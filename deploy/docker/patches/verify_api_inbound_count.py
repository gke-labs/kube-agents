#!/usr/bin/env python3
"""Build gate for the API-server inbound-count patch.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_api_inbound_count.py``. The applier proves its anchor matched once;
this proves the result behaves. The inserted line sits inside the
``for method, path, handler in self._http_route_table():`` loop, and the
appended helper, executed with a stand-in for ``gateway/chat_turn_metrics.py``'s
registry loader (which must define it),
records an answered person's turn on each counted route under ``api_server``,
and not a turn carrying any non-empty value of a marker header (the relay mark,
a wake self-post, an eval run), an answer at or above 400, or any other route
(whose handler it returns unchanged). On the session chat routes, which the
route table must still declare, it records a turn under ``api_server`` only
when the person-turn header is present and non-empty.

Usage::

    cd /opt/hermes && python3 verify_api_inbound_count.py
"""

from __future__ import annotations

import ast
import asyncio
import os
import sys
import types
from pathlib import Path

import patchlib

HERMES = Path(os.environ.get("HERMES_ROOT", "/opt/hermes"))
API_SERVER_RELATIVE = "gateway/platforms/api_server.py"
LOADER_RELATIVE = "gateway/chat_turn_metrics.py"
LOADER_PACKAGE = "gateway"
LOADER_MODULE = "gateway.chat_turn_metrics"
LOADER_DEF = "def load_registry("
HELPER_FUNCTION = "_kube_count_api_inbound"
MARKER = "kube-agents patch: api_inbound_count"
LOOP_LINE = "for method, path, handler in self._http_route_table():"
WRAP_LINE = "handler = _kube_count_api_inbound(method, path, handler)"
HELPER_START = f"# {MARKER}: "
PLATFORM = "api_server"
MARKER_HEADERS = ("X-Kube-Agents-Relay", "X-Kube-Agents-Wake-Turn", "X-Kube-Agents-Eval-Run")
MARKER_VALUES = ("hermes-bridge", "ci-deploy", "1", "run/case/0")
COUNTED = (("POST", "/v1/chat/completions"), ("POST", "/v1/responses"), ("POST", "/v1/runs"))
UNCOUNTED = (
    ("GET", "/v1/responses/{response_id}"),
    ("POST", "/api/jobs"),
    ("GET", "/health"),
    ("POST", "/api/sessions"),
    ("GET", "/api/sessions/{session_id}/messages"),
)
PERSON_TURN_HEADER = "X-Kube-Agents-Person-Turn"
PERSON_TURN_VALUE = "web-console"
PERSON_TURN_PLATFORM = PLATFORM
PERSON_TURN_ROUTES = (("POST", "/api/sessions/{session_id}/chat"), ("POST", "/api/sessions/{session_id}/chat/stream"))
OK_STATUS = 200
ACCEPTED_STATUS = 202
CLIENT_ERROR_STATUS = 400
SERVER_ERROR_STATUS = 502
FAILURES: list[str] = []


def check(ok: bool, what: str) -> None:
    if not ok:
        FAILURES.append(what)


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status


class _Request:
    def __init__(self, headers: dict) -> None:
        self.headers = headers


def _helper_namespace(source: str) -> dict:
    start = source.find(HELPER_START)
    if start < 0:
        raise SystemExit(f"the {MARKER} helper is missing from {API_SERVER_RELATIVE}")
    namespace: dict = {}  # nothing supplied: the helper binds every name it reads
    exec(compile(source[start:], API_SERVER_RELATIVE, "exec"), namespace)  # noqa: S102 -- the patched file
    return namespace


def _broken_registry():
    raise RuntimeError("registry unavailable")


def _fired(namespace: dict, method: str, path: str, status: int, headers: dict, broken: bool = False) -> list:
    calls: list = []
    loader = types.ModuleType(LOADER_MODULE)
    loader.load_registry = _broken_registry if broken else (lambda: types.SimpleNamespace(record_inbound=calls.append))
    package = types.ModuleType(LOADER_PACKAGE)
    package.chat_turn_metrics = loader
    saved = {k: sys.modules.get(k) for k in (LOADER_PACKAGE, LOADER_MODULE)}
    sys.modules[LOADER_PACKAGE], sys.modules[LOADER_MODULE] = package, loader
    try:
        async def handler(request):
            return _Response(status)

        try:
            wrapped = namespace[HELPER_FUNCTION](method, path, handler)
            response = asyncio.run(wrapped(_Request(headers)))
            check(response.status == status, f"{method} {path}: the wrapper changed the response")
        except Exception as exc:  # noqa: BLE001 -- any escape is a turn the count cost
            check(False, f"{method} {path}: the wrapper raised {exc!r}{' with a broken registry' if broken else ''}")
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    return calls


def main() -> int:
    source = (HERMES / API_SERVER_RELATIVE).read_text()
    lines = source.splitlines()
    loop = [i for i, line in enumerate(lines) if line.strip() == LOOP_LINE]
    check(len(loop) == 1, f"expected one route-table loop, found {len(loop)}")
    if len(loop) == 1:
        nxt = lines[loop[0] + 1]
        check(WRAP_LINE in nxt and MARKER in nxt, "the wrap line does not follow the route-table loop")
        check(len(nxt) - len(nxt.lstrip()) > len(lines[loop[0]]) - len(lines[loop[0]].lstrip()),
              "the wrap line is not inside the loop body")
    loader_path = HERMES / LOADER_RELATIVE
    check(loader_path.is_file() and LOADER_DEF in loader_path.read_text(),
          f"{LOADER_RELATIVE} with {LOADER_DEF}...) is not installed; the count would never record")
    tree = ast.parse(source)
    # The wrap line runs in connect(); the helper runs below in a namespace that
    # supplies nothing, its failure path included, so it too reads only names it binds.
    inserted = [node for node in ast.walk(tree) if isinstance(node, ast.stmt) and MARKER in lines[node.lineno - 1]]
    check(len(inserted) == 1, f"expected one inserted wrap line, found {len(inserted)}")
    for node in inserted:
        free = patchlib.unbound(tree, node)
        check(not free, f"{API_SERVER_RELATIVE}:{node.lineno} reads {', '.join(free)}, which nothing binds there")
    namespace = _helper_namespace(source)
    for method, path in COUNTED:
        for status in (OK_STATUS, ACCEPTED_STATUS):
            calls = _fired(namespace, method, path, status, {})
            check(calls == [PLATFORM], f"{method} {path} {status}: recorded {calls}, want one {PLATFORM}")
        for header in MARKER_HEADERS:
            for value in MARKER_VALUES:
                check(not _fired(namespace, method, path, OK_STATUS, {header: value}),
                      f"{method} {path}: a turn marked {header}: {value} was counted")
            check(_fired(namespace, method, path, OK_STATUS, {header: "  "}) == [PLATFORM],
                  f"{method} {path}: a blank {header} was taken as a mark")
        check(not _fired(namespace, method, path, OK_STATUS, {}, broken=True),
              f"{method} {path}: a broken registry recorded a count")
        for status in (CLIENT_ERROR_STATUS, SERVER_ERROR_STATUS):
            check(not _fired(namespace, method, path, status, {}), f"{method} {path} {status}: an unanswered turn was counted")
    for method, path in PERSON_TURN_ROUTES:
        check(f'("{method}", "{path}",' in source,
              f"the route table no longer declares {method} {path}; the web console's turns would not count")
        person = {PERSON_TURN_HEADER: PERSON_TURN_VALUE}
        for status in (OK_STATUS, ACCEPTED_STATUS):
            calls = _fired(namespace, method, path, status, person)
            check(calls == [PERSON_TURN_PLATFORM], f"{method} {path} {status}: recorded {calls}, want one {PERSON_TURN_PLATFORM}")
        check(not _fired(namespace, method, path, OK_STATUS, {}), f"{method} {path}: an unmarked turn was counted")
        check(not _fired(namespace, method, path, OK_STATUS, {PERSON_TURN_HEADER: "  "}),
              f"{method} {path}: a blank {PERSON_TURN_HEADER} was taken as a person")
        for header in MARKER_HEADERS:
            check(not _fired(namespace, method, path, OK_STATUS, {**person, header: MARKER_VALUES[0]}),
                  f"{method} {path}: a person turn also marked {header} was counted")
        for status in (CLIENT_ERROR_STATUS, SERVER_ERROR_STATUS):
            check(not _fired(namespace, method, path, status, person), f"{method} {path} {status}: an unanswered turn was counted")
    for method, path in UNCOUNTED:
        async def handler(request):
            return _Response(OK_STATUS)
        check(namespace[HELPER_FUNCTION](method, path, handler) is handler,
              f"{method} {path}: an uncounted route was wrapped")
    for failure in FAILURES:
        print(f"verify_api_inbound_count: {failure}", file=sys.stderr)
    if not FAILURES:
        print("verify_api_inbound_count: ok")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
