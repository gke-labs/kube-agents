"""Try a model call once more when the provider's content filter gave no reply.

A provider can answer a call with HTTP 200, finish reason ``content_filter``
and no reply text. Hermes v2026.9.14 treats that finish as final
(``agent/turn_truncation.py``, ``handle_content_policy_refusal``): with no
fallback provider it ends the turn failed with ``content_policy_blocked``.
Upstream calls the finish deterministic for an unchanged prompt. On the
installs here it is not: the same call, sent again, has been answered.

What the failed turn costs depends on who ran it. The kanban dispatcher
starts a task card's worker again, so a card gets a second attempt. A cron
run gets none: the scheduler records the run as failed, and a first-run
audit that hit one such call files no report.

``retry_due`` gives every path that second attempt at the call itself. It
says yes once per model call, and only when:

- the answer has no reply text. A refusal with text is the model's own
  answer and stays final;
- no fallback provider is waiting. Upstream's fallback keeps its turn;
- this call has not been tried again already. The mark sits on the call's
  ``TurnRetryState``, which Hermes makes new for each model call.

A second ``content_filter`` on the same call takes upstream's path: the turn
fails with the same error and text as before. The cost of a block that is
deterministic is therefore one more model call, with no wait.

The rule does not read the provider's block category: the gateway does not
always have one (LiteLLM drops it from a streamed answer). So it covers every
answer that reaches Hermes as ``content_filter`` with no text: a provider's
own filter, a guardrail the deployer configured (Hermes maps Bedrock's
``guardrail_intervened`` to the same finish), and a model refusal that carries
no text. Each gets the same one retry. The retry goes through the same filter
or guardrail again, so an answer that comes back has passed it; it is not a
way around a block. The cost is one extra call, and a second block shows the
same failure as before.

Installed by ``apply_content_filter_retry.py``.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Set on the call's TurnRetryState once the call was tried again.
RETRIED_ATTRIBUTE = "_kube_content_filter_retried"
RETRY_LOG = (
    "%sModel call ended with finish_reason=content_filter and no reply text; "
    "trying the call once more. model=%s provider=%s"
)


def _has_reply_text(refusal_result: Any) -> bool:
    content = getattr(refusal_result, "content", None)
    if isinstance(content, str):
        return bool(content.strip())
    return bool(content)


def retry_due(agent: Any, refusal_result: Any, retry_state: Any) -> bool:
    """Whether this ``content_filter`` answer gets its one retry; marks the call when it does."""
    if retry_state is None or getattr(retry_state, RETRIED_ATTRIBUTE, False):
        return False
    if _has_reply_text(refusal_result):
        return False
    if agent._has_pending_fallback():
        return False
    setattr(retry_state, RETRIED_ATTRIBUTE, True)
    logger.warning(
        RETRY_LOG,
        getattr(agent, "log_prefix", ""),
        getattr(agent, "model", None),
        getattr(agent, "provider", None),
    )
    return True
