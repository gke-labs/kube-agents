"""The console-ask directive (#10581): ``[bench:console]`` on a prompt's first
line, the ask after it, sent through the web console's gateway door
(:mod:`kube_agents_bench.console_transport`) whatever ``AGENT_TRANSPORT`` says.

A case that grades the console's own path (the hermes-bridge's in-turn card
wait and synthesis turn for a console turn) names its door this way, as a
door ask names the A2A door, so it runs on the lane the rest of the matrix
runs on. The directive is the harness's alone: :func:`parse` strips it, and
only the ask after it is sent.

No imports beyond the standard library, so ``scripts/validate_bench_cases.py``
loads this file by path and lints a case's directive with the very parser the
harness runs, as it does ``door_directive.py``.
"""

from __future__ import annotations

#: The directive's opening token and its close. It takes no fields.
DIRECTIVE = "[bench:console"
DIRECTIVE_END = "]"


def is_console_ask(prompt: str) -> bool:
    """Whether the prompt's first line opens with :data:`DIRECTIVE` as a whole
    token: followed by its close or by a space, so a longer directive name
    (``[bench:console-x]``) is not read as this one."""
    text = prompt.lstrip()
    return text.startswith(DIRECTIVE) and text[len(DIRECTIVE):][:1] in (DIRECTIVE_END, " ", "\t")


def parse(prompt: str) -> str | None:
    """The ask after the prompt's console directive, or ``None`` when it has none.

    Raises:
        ValueError: The directive is there but malformed: anything between it
            and its close (it takes no fields), unclosed on its line, nothing
            to ask, or another bench directive after it.
    """
    text = prompt.lstrip()
    if not text.startswith(DIRECTIVE):
        return None
    rest = text[len(DIRECTIVE):]
    if not rest.startswith(DIRECTIVE_END):
        line = rest.split("\n", 1)[0]
        if DIRECTIVE_END not in line:
            raise ValueError(f"{DIRECTIVE} ... has no closing {DIRECTIVE_END} on its line")
        raise ValueError(f"{DIRECTIVE}{DIRECTIVE_END} takes no fields")
    ask = rest[len(DIRECTIVE_END):].strip()
    if not ask:
        raise ValueError(f"{DIRECTIVE}{DIRECTIVE_END} has nothing to ask after it")
    if ask.startswith("[bench:"):
        raise ValueError(f"{DIRECTIVE}{DIRECTIVE_END} can't be followed by another bench directive")
    return ask
