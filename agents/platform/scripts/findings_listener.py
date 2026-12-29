"""The findings listener: the broker's door to the findings routes of Session KV, its events read and its record insert.

The state homes design (docs/designs/platform-as-profile-state-homes.md,
question 2) gives the findings routes a second listener in ``agent-api-auth``
of the same form as the audit-report store's (audit_report_store.py): an app
with no routes, one middleware that answers each request, and a caller check
on the broker's projected ServiceAccount token. It serves nothing itself. A
request that passes is forwarded to Session KV on the pod's loopback.

It admits three families of routes (``FAMILIES``), each forwarded with a key
of its own: the ten findings routes, with the findings key; the read of the
events ledger that the weekday recap makes (``GET /v1/events``), with the
events key; and the insert of one post-merge record
(``POST /v1/post-merge/records``), with the record insert key. Two limits
hold a forward, each without the other:

- The allowlist here: the ten pairs of method and path under
  ``/v1/findings`` (``ROUTES``); ``GET /v1/events`` with the query
  parameters ``since``, ``since_id`` and ``limit`` and no other
  (``EVENTS_ROUTES``); and ``POST /v1/post-merge/records`` with a body and no
  query (``RECORD_INSERT_ROUTES``). Each other request is refused before any
  forward: each other method on that path, and each other path under
  ``/v1/post-merge``.
- The key. A forward carries its family's key and no other (findings_key.py):
  Session KV takes the findings key on the findings routes alone, the events
  key on ``GET /v1/events`` alone, and the record insert key on
  ``POST /v1/post-merge/records`` alone. The listener's start
  (``findings_key.py`` as a program, from start-services.sh) gives this
  process the three keys and takes the Session KV key out of its environment,
  and no code here reads the Session KV key.

That start does not separate this process from the others of the container:
each runs as one user. What it gives is that this code cannot send the
Session KV key, and its environment does not hold it.

Nothing of the caller's request goes to Session KV but the method, the path
and query that the allowlist admits, and the body. A 401 of Session KV means
the keys do not fit (the two containers can be of two releases): the
listener answers 502 and does not try another key. A Session KV of a release
without the events read answers it 404, which goes back as it is. Each other
answer of Session KV goes back as it is. That includes a 503, which Session KV
gives when its key is unset, when the findings queue is busy, and when the
events ledger cannot be read.

The operator does not set the listener's switch (FINDINGS_LISTENER_ENABLED)
and reserves its name. No pod has a token of the listener's audience, so a
listener that ran would refuse each request.
"""

from __future__ import annotations

import dataclasses
import errno
import http.client
import logging
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

import audit_report_store as store

LOGGER = logging.getLogger("findings_listener")

# The one audience the listener accepts: its own, so a token for the
# audit-report store does not pass here, and a token for here passes nowhere
# else.
AUDIENCE = "kubeagents-findings-listener"
# The two caller checks: the broker's ServiceAccount as a subject, and the
# name prefix of the broker Deployment's pods. The operator reserves both
# names (findingsListenerEnvNames): it drops them from spec.deployment.env.
ALLOWED_SUBJECT_ENV = "FINDINGS_LISTENER_ALLOWED_SUBJECT"
ALLOWED_POD_PREFIX_ENV = "FINDINGS_LISTENER_ALLOWED_POD_PREFIX"
# The findings key, set by the listener's start (findings_key.LISTENER_KEY_ENV).
LISTENER_KEY_ENV = "FINDINGS_LISTENER_API_KEY"
# The events key, set by the same start (findings_key.LISTENER_EVENTS_KEY_ENV).
LISTENER_EVENTS_KEY_ENV = "FINDINGS_LISTENER_EVENTS_API_KEY"
# The record insert key, set by the same start (findings_key.LISTENER_RECORD_INSERT_KEY_ENV).
LISTENER_RECORD_INSERT_KEY_ENV = "FINDINGS_LISTENER_RECORD_INSERT_API_KEY"
# The port. start-services.sh runs this module as a script, which binds it.
LISTEN_PORT = 8701
LISTEN_HOST = "0.0.0.0"
LISTEN_BACKLOG = 128
# Session KV, on the pod's loopback. Fixed, never from the environment: a CR
# that could move it would be sent the three keys.
SESSION_KV_URL = "http://127.0.0.1:8699"
FINDINGS_PREFIX = "/v1/findings"
# The events read: one path, no segments below it.
EVENTS_PREFIX = "/v1/events"
# The record insert: one path, no segments below it. The read beside it in
# Session KV (/v1/post-merge/clean-merges) is not below this prefix.
RECORD_INSERT_PREFIX = "/v1/post-merge/records"
# A finding id or a publisher name: the form of findings_queue.FINDING_ID_RE.
# It has no "%" and no "/", so a segment that passes has one reading.
SEGMENT_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,98}[a-z0-9])?\Z")
BODY_MAX_BYTES = 1 << 20
# One list answer is at most findings_queue.MAX_LIST_LIMIT rows, and one
# events answer at most session_kv_server.EVENTS_READ_MAX_LIMIT (500) ledger
# rows, whose longest fields are cut at write (the message at
# LEDGER_MESSAGE_MAX_CHARS, 512 by default; a delivery error at 500), about
# 5 KiB a row at worst in UTF-8, so under 3 MiB. A page over the cap (a
# raised message limit) is a 502, and a smaller `limit` reads it.
ANSWER_MAX_BYTES = 8 << 20
QUERY_MAX_BYTES = 2048
FORWARD_TIMEOUT_SECONDS = 15.0
JSON_MEDIA_TYPE = "application/json"
AUTHORIZATION_HEADER = "Authorization"
ACCEPT_HEADER = "Accept"
CONTENT_TYPE_HEADER = "Content-Type"
CONTENT_LENGTH_HEADER = "Content-Length"
# A path and a query are ASCII, or they are refused.
ASCII = "ascii"
# The subject of a log line for a request whose token did not pass.
NO_SUBJECT = "-"
UVICORN_LOG_LEVEL = "info"
LOG_ROUTE_MAX_CHARS = 200
# The printable ASCII range that a log line shows; each other character shows as "?".
PRINTABLE_MIN = 0x20
PRINTABLE_END = 0x7F
# What Session KV answers when the key of the forward does not pass. Not 503:
# Session KV also answers 503 for a busy findings queue, which a caller can
# try again, so a 503 goes back as it is.
SESSION_KV_KEY_REFUSED = 401
REDIRECT_STATUS_MIN = 300
REDIRECT_STATUS_MAX = 399


@dataclasses.dataclass(frozen=True)
class Route:
    """One admitted pair of method and path below its family's prefix.

    A segment of `segments` is a literal, or None for one finding id or
    publisher name. `query` names the parameters the route takes.
    """

    method: str
    segments: tuple[str | None, ...]
    query: tuple[str, ...] = ()
    body: bool = False


# The ten findings routes of session_kv_server.py, and nothing else.
ROUTES = (
    Route("POST", (), body=True),
    Route("GET", (), query=("cluster", "state", "severity", "limit", "project", "check_prefix")),
    Route("GET", ("ranked",)),
    Route("GET", ("additions",), query=("day",)),
    Route("POST", ("expire-snoozes",)),
    Route("POST", (None, "surfaced"), body=True),
    Route("POST", (None, "verified"), body=True),
    Route("PATCH", (None,), body=True),
    Route("GET", ("publication", None)),
    Route("PUT", ("publication", None), body=True),
)
# The events read of session_kv_server.py (list_events), and nothing else.
EVENTS_ROUTES = (Route("GET", (), query=("since", "since_id", "limit")),)
# The record insert of session_kv_server.py (post_post_merge_record), and nothing else.
RECORD_INSERT_ROUTES = (Route("POST", (), body=True),)


@dataclasses.dataclass(frozen=True)
class Family:
    """A prefix of Session KV and the routes admitted below it. Each family has a key of its own (_family_key)."""

    name: str
    prefix: str
    routes: tuple[Route, ...]


FINDINGS = Family("findings", FINDINGS_PREFIX, ROUTES)
EVENTS = Family("events", EVENTS_PREFIX, EVENTS_ROUTES)
RECORD_INSERT = Family("record insert", RECORD_INSERT_PREFIX, RECORD_INSERT_ROUTES)
FAMILIES = (FINDINGS, EVENTS, RECORD_INSERT)


def _raw_segments(raw_path: bytes, prefix: str) -> list[str] | None:
    """The raw path below `prefix` as segments, or None off it."""
    try:
        path = raw_path.decode(ASCII)
    except UnicodeDecodeError:
        return None
    path = path.split("?", 1)[0]
    if path == prefix:
        return []
    if not path.startswith(prefix + "/"):
        return None
    segments = path[len(prefix) + 1 :].split("/")
    if not all(SEGMENT_RE.match(segment) for segment in segments):
        return None
    return segments


def _fits(route: Route, segments: list[str]) -> bool:
    return len(route.segments) == len(segments) and all(
        want is None or want == have for want, have in zip(route.segments, segments)
    )


def match_route(method: str, raw_path: bytes) -> tuple[Route, str, Family]:
    """The admitted route for a request, the path to forward and its family, or Refused (404, 405)."""
    # The prefixes do not overlap, so a path is below one family's at most.
    for family in FAMILIES:
        segments = _raw_segments(raw_path, family.prefix)
        if segments is not None:
            break
    fitting = [] if segments is None else [route for route in family.routes if _fits(route, segments)]
    if not fitting:
        raise store.Refused(404, "no such route")
    for route in fitting:
        if route.method == method:
            return route, family.prefix + "".join("/" + segment for segment in segments), family
    raise store.Refused(405, "method not allowed")


def _family_key(family: Family) -> str:
    """The key a forward of `family` carries: its own, never another family's."""
    if family is FINDINGS:
        return os.environ.get(LISTENER_KEY_ENV, "").strip()
    if family is EVENTS:
        return os.environ.get(LISTENER_EVENTS_KEY_ENV, "").strip()
    if family is RECORD_INSERT:
        return os.environ.get(LISTENER_RECORD_INSERT_KEY_ENV, "").strip()
    raise store.Refused(404, "no such route")


def admitted_query(route: Route, raw_query: bytes) -> str:
    """The query to forward, rebuilt from the parameters the route takes, or Refused (400)."""
    if not raw_query:
        return ""
    if len(raw_query) > QUERY_MAX_BYTES:
        raise store.Refused(400, f"the query is over {QUERY_MAX_BYTES} bytes")
    try:
        pairs = urllib.parse.parse_qsl(raw_query.decode(ASCII), keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise store.Refused(400, "bad query") from None
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names) or not set(names) <= set(route.query):
        raise store.Refused(400, "a query parameter that this route does not take, or one twice")
    return "?" + urllib.parse.urlencode(pairs)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is not followed: the forward goes to Session KV and nowhere else."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def forward_to_session_kv(method: str, target: str, body: bytes, family_api_key: str) -> tuple[int, bytes]:
    """Session KV's status and body for one forward. The headers are the listener's own."""
    headers = {AUTHORIZATION_HEADER: f"Bearer {family_api_key}", ACCEPT_HEADER: JSON_MEDIA_TYPE}
    if body:
        headers[CONTENT_TYPE_HEADER] = JSON_MEDIA_TYPE
    request = urllib.request.Request(SESSION_KV_URL + target, data=body or None, method=method, headers=headers)
    # Session KV is on loopback: a proxy from the environment must not be in the path.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=FORWARD_TIMEOUT_SECONDS) as response:
            return response.status, response.read(ANSWER_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read(ANSWER_MAX_BYTES + 1)
    except (urllib.error.URLError, http.client.HTTPException, OSError):
        raise store.Refused(503, "Session KV did not answer") from None


def _sanitize(text: str) -> str:
    return "".join(ch if PRINTABLE_MIN <= ord(ch) < PRINTABLE_END else "?" for ch in text)[:LOG_ROUTE_MAX_CHARS]


async def _read_body(request: Request) -> bytes:
    length = request.headers.get(CONTENT_LENGTH_HEADER)
    if length is not None:
        try:
            if int(length) > BODY_MAX_BYTES:
                raise store.Refused(413, f"the body is over {BODY_MAX_BYTES} bytes")
        except ValueError:
            raise store.Refused(400, "bad Content-Length") from None
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > BODY_MAX_BYTES:
            raise store.Refused(413, f"the body is over {BODY_MAX_BYTES} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def create_app(
    verifier: store.TokenVerifier | None = None,
    forward: Callable[[str, str, bytes, str], tuple[int, bytes]] = forward_to_session_kv,
) -> FastAPI:
    """The listener.

    No routes: one middleware answers every request, as in the audit-report
    store, so nothing reaches a default handler ahead of the caller check.
    The verifier's fetch and `forward` are parameters for the tests.
    """
    application = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    application.state.verifier = verifier or store.TokenVerifier()
    application.state.forward = forward

    @application.middleware("http")
    async def relay(request: Request, _call_next) -> Response:
        raw_path = request.scope.get("raw_path") or request.url.path.encode(ASCII, "replace")
        shown = _sanitize(raw_path.decode(ASCII, "replace"))
        subject = NO_SUBJECT
        try:
            subject = await run_in_threadpool(
                request.app.state.verifier.verify_for,
                request.headers.get(AUTHORIZATION_HEADER),
                AUDIENCE,
                os.environ.get(ALLOWED_SUBJECT_ENV, "").strip(),
                os.environ.get(ALLOWED_POD_PREFIX_ENV, "").strip(),
            )
            route, path, family = match_route(request.method, raw_path)
            target = path + admitted_query(route, request.scope.get("query_string") or b"")
            body = await _read_body(request) if route.body else b""
            family_api_key = _family_key(family)
            if not family_api_key:
                raise store.Refused(503, f"the listener has no {family.name} key")
            status, answer = await run_in_threadpool(
                request.app.state.forward, request.method, target, body, family_api_key
            )
            if status == SESSION_KV_KEY_REFUSED:
                raise store.Refused(502, f"Session KV refused the {family.name} key ({status})")
            if REDIRECT_STATUS_MIN <= status <= REDIRECT_STATUS_MAX:
                raise store.Refused(502, f"Session KV answered a redirect ({status})")
            if len(answer) > ANSWER_MAX_BYTES:
                raise store.Refused(502, f"the answer of Session KV is over {ANSWER_MAX_BYTES} bytes")
        except (store.AuthRefused, store.Refused) as exc:
            LOGGER.info("%s %s -> %d (%s) subject=%s", request.method, shown, exc.status, exc.reason, subject)
            return JSONResponse({"error": exc.reason}, status_code=exc.status)
        LOGGER.info("%s %s -> %d subject=%s", request.method, shown, status, subject)
        return Response(content=answer, status_code=status, media_type=JSON_MEDIA_TYPE)

    return application


app = create_app()


def bind_listener(port: int = LISTEN_PORT) -> socket.socket:
    """The listening socket, or a loud ERROR and SystemExit when the port is taken.

    The platform-agent container shares this pod's network namespace, so a
    process there could bind the port first; whatever answered the broker
    there would not be this listener.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((LISTEN_HOST, port))
    except OSError as exc:
        sock.close()
        if exc.errno == errno.EADDRINUSE:
            LOGGER.error(
                "ALERT the findings listener cannot bind port %d: another process in this pod already holds it, "
                "so whatever answers the broker there is not this listener",
                port,
            )
            raise SystemExit(1) from None
        raise
    sock.listen(LISTEN_BACKLOG)
    return sock


def main() -> None:
    import uvicorn

    sock = bind_listener()
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level=UVICORN_LOG_LEVEL))
    server.run(sockets=[sock])


if __name__ == "__main__":
    main()
