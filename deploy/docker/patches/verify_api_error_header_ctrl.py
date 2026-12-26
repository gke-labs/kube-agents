#!/usr/bin/env python3
"""Build gate for the X-Hermes-Error control-character patch.

Run by ``deploy/docker/Dockerfile`` from ``/opt/hermes`` after
``apply_api_error_header_ctrl.py``. The applier proves its anchor matched once;
this proves the result behaves, in two steps:

1. The patched statement, located with ``ast`` as the assignment to
   ``response_headers["X-Hermes-Error"]`` that carries the marker, executed with
   a stand-in redactor on LiteLLM's multi-line 500 text, leaves no control
   character in the header and keeps the text's words.
2. The real chat-completions handler, served by aiohttp's ``TestServer`` (a real
   socket and aiohttp's own header writer), answers a turn that failed on that
   500 but produced text with the 200 Hermes owes: ``hermes.failed`` in the body,
   ``X-Hermes-Completed: false`` and a clean ``X-Hermes-Error``. Before the patch
   aiohttp raised writing that header and the client saw the connection close,
   which the Hermes bridge reads as EOF (#9785).

Usage::

    cd /opt/hermes && python3 verify_api_error_header_ctrl.py
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

HERMES = Path(os.environ.get("HERMES_ROOT", "/opt/hermes"))
ROUTES_RELATIVE = "gateway/platforms/api_server_openai_routes.py"
MARKER = "kube-agents patch: api_error_header_ctrl"
HEADER = "X-Hermes-Error"
FAILURES: list[str] = []

# The shape of the error a Vertex INTERNAL failure reaches Hermes with through
# LiteLLM (the #9784 run's gateway log), with a leading newline (for the trim),
# and an ESC, a DEL, a CR and a NUL added: aiohttp refuses every C0 character but
# tab, and DEL, so the fold must cover the whole range, not only line breaks. All
# of them sit inside the 200 characters the header keeps.
LITELLM_500 = (
    "\nAPI call failed after 3 retries.\x1b[0m\x7f HTTP 500: b'{\n  \"error\": {\n    \"code\": 500,\n"
    "    \"message\": \"Internal error encountered.\",\n    \"status\": \"INTERNAL\"\n  }\n}\n'\r\n\x00\n"
    "LiteLLM: model group 'model-default' failed with the error above. No fallback was attempted."
)
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def fail(msg: str) -> None:
    FAILURES.append(msg)


def _is_error_header_assign(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Assign) and len(node.targets) == 1):
        return False
    target = node.targets[0]
    return (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
            and target.value.id == "response_headers"
            and isinstance(target.slice, ast.Constant) and target.slice.value == HEADER)


def check_statement(source: str) -> None:
    """Step 1: the marked assignment folds control characters out."""
    if MARKER not in source:
        fail(f"{ROUTES_RELATIVE}: the marker {MARKER!r} is missing")
        return
    sites = [n for n in ast.walk(ast.parse(source)) if _is_error_header_assign(n)]
    if len(sites) != 1:
        fail(f"{ROUTES_RELATIVE}: want one assignment to response_headers[{HEADER!r}], found {len(sites)}")
        return
    line = source.splitlines()[sites[0].lineno - 1]
    if MARKER not in line:
        fail(f"{ROUTES_RELATIVE}: the {HEADER} assignment does not carry the marker; another write was patched")
        return
    statement = ast.Module(body=[sites[0]], type_ignores=[])
    scope = {
        "re": re,
        "err_msg": LITELLM_500,
        "response_headers": {},
        "_redact_api_error_text": lambda value, limit=None: str(value)[:limit] if limit else str(value),
    }
    exec(compile(statement, ROUTES_RELATIVE, "exec"), scope)  # noqa: S102 - a statement of the tree under test
    value = scope["response_headers"].get(HEADER)
    if not isinstance(value, str):
        fail(f"the patched statement set {HEADER} to {value!r}, not a string")
        return
    if CONTROL.search(value):
        fail(f"the patched statement left a control character in {HEADER}: {value!r}")
    if "Internal error encountered." not in value:
        fail(f"the patched statement lost the error text: {value!r}")
    if value != value.strip():
        fail(f"the patched statement did not trim {HEADER}: {value!r}")


async def _serve_failed_turn() -> tuple[int, dict, dict]:
    # The adapter opens its response and idempotency stores under HERMES_HOME.
    # The build's HERMES_HOME is /opt/data, a VOLUME this step runs as root over,
    # so a scratch home keeps root-owned databases out of the image.
    os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="verify-api-error-header-")
    sys.path.insert(0, str(HERMES))
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter

    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={}))
    app = web.Application()
    app["api_server_adapter"] = adapter
    app.router.add_post("/v1/chat/completions", adapter._handle_chat_completions)
    result = {
        "final_response": "The model provider failed; no answer was produced.",
        "completed": False,
        "partial": False,
        "failed": True,
        "error": LITELLM_500,
        "messages": [],
        "api_calls": 3,
    }
    usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    async with TestClient(TestServer(app)) as client:
        with mock.patch.object(adapter, "_run_agent", new=mock.AsyncMock(return_value=(result, usage))):
            resp = await client.post(
                "/v1/chat/completions",
                json={"model": "hermes-agent", "messages": [{"role": "user", "content": "hello"}]},
            )
            body = await resp.json()
            return resp.status, dict(resp.headers), body


def note_premise() -> None:
    """Print whether this image's aiohttp still refuses the unfolded text.

    That refusal is the bug the patch works around, so a "refuses" line in the
    build log shows step 2 would fail without the patch. A "sends" line means an
    aiohttp change made the patch moot; the patch stays harmless, so it is a note
    rather than a failure.
    """
    try:
        from aiohttp import http_writer
        from multidict import CIMultiDict
        http_writer._serialize_headers("HTTP/1.1 200 OK", CIMultiDict({HEADER: LITELLM_500[:200]}))
    except ValueError as exc:
        print(f"verify_api_error_header_ctrl: aiohttp refuses the unfolded header ({exc}); the patch is load-bearing")
    except Exception as exc:  # a private helper moved: the note is best effort
        print(f"verify_api_error_header_ctrl: could not probe aiohttp's header writer: {type(exc).__name__}: {exc}")
    else:
        print("verify_api_error_header_ctrl: note: aiohttp sends the unfolded header; the patch may be moot")


def check_handler() -> None:
    """Step 2: the real handler answers the failed turn instead of dropping it."""
    note_premise()
    previous_home = os.environ.get("HERMES_HOME")
    try:
        status, headers, body = asyncio.run(_serve_failed_turn())
    except Exception as exc:  # a dropped connection surfaces here as a client error
        fail(f"the chat-completions handler did not answer a turn that failed on a multi-line 500: "
             f"{type(exc).__name__}: {exc}")
        return
    finally:
        scratch = os.environ.get("HERMES_HOME", "")
        if previous_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = previous_home
        if scratch.startswith(tempfile.gettempdir()) and scratch != previous_home:
            shutil.rmtree(scratch, ignore_errors=True)
    if status != 200:
        fail(f"the failed turn with text answered HTTP {status}, want 200 with failure extras")
    if headers.get("X-Hermes-Completed") != "false":
        fail(f"X-Hermes-Completed is {headers.get('X-Hermes-Completed')!r}, want 'false'")
    value = headers.get(HEADER, "")
    if not value or CONTROL.search(value) or "Internal error encountered." not in value:
        fail(f"{HEADER} is {value!r}, want the error text with no control character")
    if not (isinstance(body.get("hermes"), dict) and body["hermes"].get("failed") is True):
        fail(f"the body does not mark the turn failed: {json.dumps(body)[:300]}")


def main(*, handler: bool = True) -> int:
    path = HERMES / ROUTES_RELATIVE
    try:
        source = path.read_text()
    except OSError as exc:
        fail(f"cannot read {path}: {exc}")
    else:
        check_statement(source)
        if handler and not FAILURES:
            check_handler()
    for msg in FAILURES:
        print(f"verify_api_error_header_ctrl: FAIL: {msg}", file=sys.stderr)
    if FAILURES:
        return 1
    print("verify_api_error_header_ctrl: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
