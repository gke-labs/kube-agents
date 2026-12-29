"""The findings key, which opens only the routes under ``/v1/findings``, the events key and the record insert key.

The state homes design (docs/designs/platform-as-profile-state-homes.md,
question 2) has a findings listener in ``agent-api-auth`` (findings_listener.py)
that forwards the broker's findings requests to Session KV, on the condition
that the listener's path check is not the only limit of the key it forwards
with. This key is that limit: Session KV takes it on the findings routes alone
(``session_kv_server.verify_findings_key``), and the listener sends it on
those routes and no other (the events read and the record insert each get a
key of their own, below).

The key is derived from the Session KV key (``SESSION_KV_API_KEY``) and stored
nowhere. Session KV derives it for a request on a findings route that does not
present the Session KV key; the listener's start derives it the same way.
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

The events key is a second derived key of the same form, under a label of
its own (:data:`EVENTS_LABEL`). Session KV takes it on ``GET /v1/events``
alone (``session_kv_server.verify_events_key``), the read of the events
ledger that the weekday recap makes through the listener, and takes neither
key on the other's routes. The three rules above hold for it as they do for
the findings key.

The record insert key is a third derived key of the same form, under a label
of its own (:data:`RECORD_INSERT_LABEL`). Session KV takes it on
``POST /v1/post-merge/records`` alone
(``session_kv_server.verify_record_insert_key``), the insert of one post-merge
record, beside the Session KV key, which the ``pr_opened`` hook presents
there. No other route takes it, and that route takes neither the findings key
nor the events key. The three rules above hold for it too.

Run as a program, this module is the listener's start
(``python3 findings_key.py <command>``, from start-services.sh): it replaces
itself with ``<command>`` in an environment that has the findings key, the
events key and the record insert key and does not have the Session KV key
(:func:`listener_environment`).
With an empty Session KV key it starts nothing.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import sys
from collections.abc import Mapping

#: The derivation's label. Changing it changes every findings key.
LABEL = b"kube-agents-findings-key-v1"
#: The events key's label. Changing it changes every events key, and no findings key.
EVENTS_LABEL = b"kube-agents-events-key-v1"
#: The record insert key's label. Changing it changes every record insert key, and no other key.
RECORD_INSERT_LABEL = b"kube-agents-record-insert-key-v1"
#: How a key becomes the bytes that are hashed and compared.
TEXT_ENCODING = "utf-8"
#: The variable that holds the Session KV key (session_kv_server.SESSION_KV_AUTH_ENV).
SESSION_KV_AUTH_ENV = "SESSION_KV_API_KEY"
#: The variable the listener reads the findings key from (findings_listener.py).
LISTENER_KEY_ENV = "FINDINGS_LISTENER_API_KEY"
#: The variable the listener reads the events key from (findings_listener.py).
LISTENER_EVENTS_KEY_ENV = "FINDINGS_LISTENER_EVENTS_API_KEY"
#: The variable the listener reads the record insert key from (findings_listener.py).
LISTENER_RECORD_INSERT_KEY_ENV = "FINDINGS_LISTENER_RECORD_INSERT_API_KEY"
#: The start's exit codes: no command to run, and no Session KV key to derive from
#: (FINDINGS_KEY_EXIT_NO_KEY in start-services.sh, which then starts nothing again).
EXIT_USAGE = 2
EXIT_NO_KEY = 78


def _derive(session_kv_key: str, label: bytes) -> str:
    key = (session_kv_key or "").strip()
    if not key:
        return ""
    return hmac.new(key.encode(TEXT_ENCODING), label, hashlib.sha256).hexdigest()


def _matches(presented: str, derived_api_key: str) -> bool:
    if not presented or not derived_api_key:
        return False
    # Compared as bytes: a non-ASCII ``str`` makes compare_digest raise.
    return hmac.compare_digest(presented.encode(TEXT_ENCODING), derived_api_key.encode(TEXT_ENCODING))


def derive(session_kv_key: str) -> str:
    """The findings key for ``session_kv_key``, or ``""`` when that key is empty."""
    return _derive(session_kv_key, LABEL)


def matches(presented: str, session_kv_key: str) -> bool:
    """Whether ``presented`` is the findings key of ``session_kv_key``. Never true for an empty key."""
    return _matches(presented, derive(session_kv_key))


def derive_events(session_kv_key: str) -> str:
    """The events key for ``session_kv_key``, or ``""`` when that key is empty."""
    return _derive(session_kv_key, EVENTS_LABEL)


def matches_events(presented: str, session_kv_key: str) -> bool:
    """Whether ``presented`` is the events key of ``session_kv_key``. Never true for an empty key."""
    return _matches(presented, derive_events(session_kv_key))


def derive_record_insert(session_kv_key: str) -> str:
    """The record insert key for ``session_kv_key``, or ``""`` when that key is empty."""
    return _derive(session_kv_key, RECORD_INSERT_LABEL)


def matches_record_insert(presented: str, session_kv_key: str) -> bool:
    """Whether ``presented`` is the record insert key of ``session_kv_key``. Never true for an empty key."""
    return _matches(presented, derive_record_insert(session_kv_key))


def listener_environment(environ: Mapping[str, str]) -> dict[str, str] | None:
    """`environ` without the Session KV key and with the three derived keys, or None when that key is empty."""
    session_kv_key = environ.get(SESSION_KV_AUTH_ENV, "")
    findings_api_key = derive(session_kv_key)
    if not findings_api_key:
        return None
    child = {name: value for name, value in environ.items() if name != SESSION_KV_AUTH_ENV}
    child[LISTENER_KEY_ENV] = findings_api_key
    child[LISTENER_EVENTS_KEY_ENV] = derive_events(session_kv_key)
    child[LISTENER_RECORD_INSERT_KEY_ENV] = derive_record_insert(session_kv_key)
    return child


def main(argv: list[str]) -> int:
    command = argv[1:]
    if not command:
        print("findings_key: usage: findings_key.py <command> [argument ...]", file=sys.stderr)
        return EXIT_USAGE
    child = listener_environment(os.environ)
    if child is None:
        print(f"findings_key: {SESSION_KV_AUTH_ENV} is empty, so there is no findings key; nothing is started", file=sys.stderr)
        return EXIT_NO_KEY
    # In place, so the supervisor in start-services.sh signals the listener itself.
    os.execvpe(command[0], command, child)
    raise AssertionError("execvpe returned")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
