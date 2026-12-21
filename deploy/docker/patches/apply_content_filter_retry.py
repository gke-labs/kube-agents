"""Install the one retry of a ``content_filter`` answer that has no reply text.

Two anchored edits, against Hermes v2026.9.14:

1. ``agent/turn_truncation.py``, ``handle_content_policy_refusal``: after the
   stock error hook has recorded the block and before the fallback attempt,
   ask ``hermes_cli.content_filter_retry.retry_due``. On yes, return a
   ``RefusalVerdict`` with the new action ``"retry"``.
2. ``agent/turn_response_check.py``, ``check_api_response``: a ``"retry"``
   verdict becomes ``"continue"``, which ``_run_api_retry_loop`` answers by
   sending the call again. The loop's ``retry_count`` and the turn's
   ``api_call_count`` do not move, so the retry spends none of the turn's
   iteration budget; the one-shot mark in ``retry_due`` is the bound.

``apply_reasoning_not_reply.py`` edits other lines of the same function. The
rule reads the answer's content, not ``_refusal_text``, so the two appliers
run in either order.

See the module docstring in content_filter_retry.py for the defect.
"""

from __future__ import annotations

import sys
from pathlib import Path

import patchlib

PREFIX = "content-filter-retry"
MARKER = "kube-agents patch: content_filter_retry"
DEFAULT_ROOT = "/opt/hermes"

TRUNCATION_RELATIVE = "agent/turn_truncation.py"
RESPONSE_CHECK_RELATIVE = "agent/turn_response_check.py"

# The fallback announcement in handle_content_policy_refusal, unique in the file.
REFUSAL_ANCHOR = (
    "    if agent._has_pending_fallback():\n"
    '        agent._buffer_status("⚠️ Model declined to respond (safety refusal) — trying fallback...")\n'
)
REFUSAL_REPLACEMENT = (
    f"    # {MARKER}: one more try of a call the filter ended with no reply text\n"
    "    from hermes_cli.content_filter_retry import retry_due as _kube_content_filter_retry_due\n"
    "\n"
    "    if _kube_content_filter_retry_due(agent, _refusal_result, _retry):\n"
    '        return RefusalVerdict("retry", None, active_system_prompt)\n'
    "\n"
) + REFUSAL_ANCHOR

# The caller's read of the verdict, unique in the file.
VERDICT_ANCHOR = (
    '        if _rv.action == "return":\n'
    '            return _verdict("return", _rv.result)\n'
)
VERDICT_REPLACEMENT = (
    f'        if _rv.action == "retry":  # {MARKER}: send the call again\n'
    '            return _verdict("continue")\n'
) + VERDICT_ANCHOR


def apply(root: Path) -> None:
    refusal = patchlib.Patch(root, TRUNCATION_RELATIVE, prefix=PREFIX)
    verdict = patchlib.Patch(root, RESPONSE_CHECK_RELATIVE, prefix=PREFIX)
    for patch in (refusal, verdict):
        patch.refuse_if_patched(MARKER)
    refusal.substitute(REFUSAL_ANCHOR, REFUSAL_REPLACEMENT, label="refusal fallback")
    verdict.substitute(VERDICT_ANCHOR, VERDICT_REPLACEMENT, label="refusal verdict")
    # Both anchors matched before anything is written, so a moved anchor in one
    # file leaves both untouched.
    refusal.commit("a content_filter answer with no reply text is retried once")
    verdict.commit("a retry verdict sends the call again")


if __name__ == "__main__":
    apply(Path(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_ROOT))
