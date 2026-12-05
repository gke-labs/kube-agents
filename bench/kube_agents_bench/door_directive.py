"""The door-ask directive (#2478): ``[bench:a2a-door caller=<name>]`` on a
prompt's first line, the ask after it, sent through the gateway's A2A door as
that caller (:mod:`kube_agents_bench.a2a_door`, which re-exports all of this).

No imports beyond the standard library, so ``scripts/validate_bench_cases.py``
loads this file by path and lints a case's directive with the very parser the
harness runs, as it does ``profile_hook.py``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The directive's opening token and its close.
DIRECTIVE = "[bench:a2a-door"
DIRECTIVE_END = "]"
#: Its one field.
CALLER_FIELD = "caller"
#: A caller name as the door takes one from the header (callerOf in
#: a2a/gateway/a2adoor.go): no colon, which only a token-signed caller's
#: prefix carries, and nothing the header can't hold.
CALLER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class DoorAsk:
    """A door ask: ``prompt`` sent through the A2A door as ``caller``."""

    caller: str
    prompt: str


def is_door_ask(prompt: str) -> bool:
    """Whether the prompt's first line opens with :data:`DIRECTIVE`."""
    return prompt.lstrip().startswith(DIRECTIVE)


def parse(prompt: str) -> DoorAsk | None:
    """The prompt's door-ask directive, or ``None`` when it has none.

    Raises:
        ValueError: The directive is there but malformed: unclosed, a field
            that isn't ``key=value``, a key other than ``caller``, a repeated
            key, no caller or one the door wouldn't take as a name, nothing to
            ask, or another bench directive after it.
    """
    text = prompt.lstrip()
    if not text.startswith(DIRECTIVE):
        return None
    rest = text[len(DIRECTIVE):]
    if rest[:1] not in (" ", DIRECTIVE_END):
        raise ValueError(f"{DIRECTIVE} must be followed by a space or {DIRECTIVE_END}")
    end = rest.find(DIRECTIVE_END)
    if end < 0 or "\n" in rest[:end]:
        raise ValueError(f"{DIRECTIVE} ... has no closing {DIRECTIVE_END} on its line")
    body, ask = rest[:end], rest[end + len(DIRECTIVE_END):].strip()
    fields: dict[str, str] = {}
    for item in body.split():
        key, sep, value = item.partition("=")
        if not sep or not key or not value:
            raise ValueError(f"{DIRECTIVE}: {item!r} is not key=value")
        if key != CALLER_FIELD:
            raise ValueError(f"{DIRECTIVE}: {key!r} is not a field it takes (only {CALLER_FIELD}=)")
        if key in fields:
            raise ValueError(f"{DIRECTIVE}: {key} is given twice")
        fields[key] = value
    caller = fields.get(CALLER_FIELD, "")
    if not caller:
        raise ValueError(f"{DIRECTIVE}: {CALLER_FIELD}= is required")
    if not CALLER_NAME.match(caller):
        raise ValueError(f"{DIRECTIVE}: {caller!r} is not a caller name the door takes")
    if not ask:
        raise ValueError(f"{DIRECTIVE}: nothing to ask after the directive")
    if ask.startswith("[bench:"):
        raise ValueError(f"no other [bench:...] directive may follow {DIRECTIVE}")
    return DoorAsk(caller=caller, prompt=ask)
