"""Fold control characters out of the API server's ``X-Hermes-Error`` header.

One anchored substitution in ``gateway/platforms/api_server_openai_routes.py``'s
non-streaming chat-completions handler. A turn that failed but still produced
text (the soft-partial path) answers 200 with Hermes's failure extras and puts
the error text in ``X-Hermes-Error``. ``_redact_api_error_text`` redacts and
truncates that text but keeps its newlines, and a provider error carries them:
LiteLLM's 500 for a Vertex ``INTERNAL`` error is a multi-line JSON body plus a
"model group failed" line. aiohttp refuses a header value with a control
character ("Forbidden control character detected in headers"), so writing the
response raised, the connection closed, and the Hermes bridge saw EOF on
127.0.0.1:8642 and ended the task ``hermes-api-unreachable`` (#9785, seen on
#9784) instead of
reading the failed turn as ``hermes-api-failed``.

The substitution folds every run of C0 or DEL characters in the header value to
one space and trims it, the fix upstream NousResearch/hermes-agent#133872
proposes (open, unmerged at v2026.9.14). The JSON body and the 502 envelope keep
the text as it was. This patch goes when a Hermes bump carries that fix: the
applier then fails on its anchor, and ``PIN_NOTE`` says to check for it. The
marker is the trailing comment.
"""

from __future__ import annotations

import sys
from pathlib import Path

import patchlib

ROUTES_RELATIVE = "gateway/platforms/api_server_openai_routes.py"

MARKER = "kube-agents patch: api_error_header_ctrl"

PIN_NOTE = (
    "If the pinned Hermes now carries NousResearch/hermes-agent#133872 (X-Hermes-Error "
    "with control characters folded), delete this patch, its verifier and its tests, "
    "and their lines in deploy/docker/Dockerfile. Otherwise re-derive the anchor from "
    "the chat-completions handler's soft-partial branch."
)

ERROR_HEADER_ANCHOR = (
    '                response_headers["X-Hermes-Error"] = _redact_api_error_text(err_msg, limit=200)\n'
)

# ``re`` is imported at the top of the routes module.
ERROR_HEADER_REPLACEMENT = (
    '                response_headers["X-Hermes-Error"] = re.sub(  # ' + MARKER + '\n'
    '                    r"[\\x00-\\x1f\\x7f]+", " ", _redact_api_error_text(err_msg, limit=200)).strip()\n'
)


def apply(root: Path) -> None:
    patch = patchlib.Patch(root, ROUTES_RELATIVE, prefix="api-error-header-ctrl", note=PIN_NOTE)
    patch.refuse_if_patched(MARKER)
    patch.substitute(ERROR_HEADER_ANCHOR, ERROR_HEADER_REPLACEMENT, label="X-Hermes-Error header write")
    patch.commit("X-Hermes-Error carries no control characters, so a multi-line provider error answers instead of dropping the connection")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/hermes"))
