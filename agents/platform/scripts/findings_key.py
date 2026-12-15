"""The findings key: a second Session KV key that opens only the routes under ``/v1/findings``.

The state homes design (docs/designs/platform-as-profile-state-homes.md,
question 2) plans a findings listener in ``agent-api-auth`` that forwards the
broker's findings requests to Session KV, on the condition that the listener's
path check is not the only limit of the key it forwards with. This key is that
limit: Session KV takes it on the findings routes alone
(``session_kv_server.verify_findings_key``). Nothing sends it yet.

The key is derived from the Session KV key (``SESSION_KV_API_KEY``) and stored
nowhere. Session KV derives it for a request on a findings route that does not
present the Session KV key; the listener's start is to derive it the same way.
Three rules follow from that form:

- An empty Session KV key gives no findings key. A key derived from an empty
  value is a fixed value anyone can compute, so :func:`derive` returns ``""``
  for it and :func:`matches` is false for every presented key.
- The two keys change together: the findings key is a function of the Session
  KV key alone.
- Nothing is stored, so a release without this module leaves nothing behind.

The label carries a version. Session KV and the listener can be of two
releases (the sidecar's image can be pinned apart from the agent's), so a
changed label needs a step of its own: a listener whose key Session KV does
not derive gets 401 for each forward.
"""

from __future__ import annotations

import hashlib
import hmac

#: The derivation's label. Changing it changes every findings key.
LABEL = b"kube-agents-findings-key-v1"
#: How a key becomes the bytes that are hashed and compared.
TEXT_ENCODING = "utf-8"


def derive(session_kv_key: str) -> str:
    """The findings key for ``session_kv_key``, or ``""`` when that key is empty."""
    key = (session_kv_key or "").strip()
    if not key:
        return ""
    return hmac.new(key.encode(TEXT_ENCODING), LABEL, hashlib.sha256).hexdigest()


def matches(presented: str, session_kv_key: str) -> bool:
    """Whether ``presented`` is the findings key of ``session_kv_key``. Never true for an empty key."""
    findings_api_key = derive(session_kv_key)
    if not presented or not findings_api_key:
        return False
    # Compared as bytes: a non-ASCII ``str`` makes compare_digest raise.
    return hmac.compare_digest(presented.encode(TEXT_ENCODING), findings_api_key.encode(TEXT_ENCODING))
