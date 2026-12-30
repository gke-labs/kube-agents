"""A bench case's ask addressed to an AgentProfile as a new top task (#5945).

A prompt that starts with the directive

    [bench:profile name=<profile> <key>=<value> ...]

is sent through the inject door to that profile, with the other fields (all
but ``intent`` and ``then``, below) as the task's parameters (a target's
``project``, ``location`` and ``cluster``, and any parameter the profile
declares), rather than to the platform agent. The
gateway routes it down the one path every door takes for a profile turn: the
profile is resolved (a generic profile yields to the one pinned to the
target), and its card, tier, parameters and target scope are checked. A
refusal is posted to the conversation like any other.

One field is not a parameter: ``intent=confirm`` submits the ask as a
structured confirm, the inject door's ``"intent":"confirm"``, so the task
runs as a change a person confirmed (the gateway sets ``changeRequested``),
which a profile's write path needs. ``confirm`` is the only value; a case that
does not name the field sends a typed message, as before. The door takes it
only where the gateway has ``A2A_INJECT_CONFIRM=true`` (an eval install) and
answers 400 otherwise.

Another field is not a parameter either: ``then=confirm-offer`` grades an offer
and its confirm (#4429). The ask goes as a typed message, never confirmed; once
its turn has completed, the harness reads the conversation's live offer id off
the inject door's read route (the probe's ``offerId``, which the gateway sets
when the reply's last line is ``[confirm: <summary>]``) and sends a confirm
naming it (``"intent":"confirm"`` with ``"offerId"``) on the same conversation,
to the same profile with the same parameters. The confirm's turn is the
deliverable, and :data:`OFFER_ENTRY` between the two turns says whether an offer
was there to confirm. It can't be given with ``intent=confirm``: the ask the
offer answers must be unconfirmed.

The directive ends at its first ``]``, so the ask may follow on the same line
(a folded YAML block joins the lines) or on the next. Values take the
harness's ``{{AGENT_CLUSTER_*}}`` and ``{{FLEET_CLUSTER_*}}`` placeholders,
expanded before this runs. Values hold no spaces: a field is ``key=value``,
split on whitespace.

Only the inject transport, which every CI lane uses, reads it. Any other
transport refuses a prompt that opens with it (it has no way to address a profile).
It must open the prompt, and no other ``[bench:...]`` directive may follow it:
the readers that schedule a stopped ask or a replay (stop_hook, hack/ci-eval-pr.sh,
lane.runs_alone) read only a prompt's first line, so a combined case would run in
the wrong phase. Combining one is a later change, made when a case needs it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: The directive's opening, and where it ends.
PROFILE_DIRECTIVE = "[bench:profile"
DIRECTIVE_END = "]"
#: The field naming the profile, and the one submitting the ask as a
#: structured confirm; every other field is a parameter.
NAME_FIELD = "name"
INTENT_FIELD = "intent"
#: The values ``intent=`` takes: the inject door's (inject_transport.INTENTS,
#: restated because scripts/validate_bench_cases.py loads this file alone).
INTENTS = frozenset({"confirm"})
#: The field naming what follows the ask's turn, and the one value it takes:
#: confirm the offer the reply made (see the module's docstring).
THEN_FIELD = "then"
THEN_CONFIRM_OFFER = "confirm-offer"
#: The trajectory entry between an offer's turn and its confirm's: ``completed``
#: with the offer id when the read route showed a live offer after the ask's
#: turn completed, ``error`` when it showed none (or that turn did not
#: complete) and no confirm went. A case grades the offer with a
#: ``tool_called`` check on it with ``require_success: true``.
OFFER_ENTRY = "harness_offer_recorded"
OFFER_RECORDED = "the conversation's live offer, confirmed by the next turn"
FIELD_SEPARATOR = "="
#: A profile name the gateway accepts: a DNS-1123 label, which is what its
#: ValidSubjectToken holds a profile name to (a2a/lib/envelope.go). The
#: gateway checks it again; this catches a typo in a case before a run.
PROFILE_NAME = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
#: The opening every bench directive shares; none may follow this one.
BENCH_DIRECTIVE = "[bench:"
#: A parameter name the gateway accepts: TaskParameterNameRE in
#: a2a/lib/payload.go (lower-case, at most 63 characters).
PARAMETER_KEY = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


@dataclass(frozen=True)
class ProfileAsk:
    """A prompt's profile directive: the profile, its parameters, and the ask
    with the directive removed."""

    name: str
    prompt: str
    parameters: dict[str, str] = field(default_factory=dict)
    #: ``confirm`` when the directive carries ``intent=confirm``, else empty.
    intent: str = ""
    #: Whether the directive carries ``then=confirm-offer``: after the ask's
    #: turn, confirm the offer its reply made.
    confirm_offer: bool = False


def is_profile_ask(prompt: str) -> bool:
    """Whether ``prompt`` opens with the directive: the test the harness's api
    path refuses on, and the roster test reads, so they can't disagree."""
    return prompt.lstrip().startswith(PROFILE_DIRECTIVE)


def parse(prompt: str) -> ProfileAsk | None:
    """The prompt's profile directive, or None when it has none.

    Raises:
        ValueError: The directive is there but malformed: unclosed, no name, a
            field that isn't ``key=value``, a repeated key, a name that can't be
            a profile's, an ``intent`` other than ``confirm``, a ``then`` other
            than ``confirm-offer`` or beside ``intent=confirm``, or no ask after it.
    """
    text = prompt.lstrip()
    if not text.startswith(PROFILE_DIRECTIVE):
        return None
    end = text.find(DIRECTIVE_END)
    if end < 0:
        raise ValueError(f"{PROFILE_DIRECTIVE} ... has no closing {DIRECTIVE_END}")
    body, ask = text[len(PROFILE_DIRECTIVE):end], text[end + len(DIRECTIVE_END):].strip()
    fields: dict[str, str] = {}
    for item in body.split():
        key, sep, value = item.partition(FIELD_SEPARATOR)
        if not sep or not key or not value:
            raise ValueError(f"{PROFILE_DIRECTIVE}: {item!r} is not key=value")
        if key in fields:
            raise ValueError(f"{PROFILE_DIRECTIVE}: {key} is given twice")
        fields[key] = value
    name = fields.pop(NAME_FIELD, "")
    if not name:
        raise ValueError(f"{PROFILE_DIRECTIVE}: {NAME_FIELD}= is required")
    if not PROFILE_NAME.match(name):
        raise ValueError(f"{PROFILE_DIRECTIVE}: {name!r} is not a profile's name")
    intent = fields.pop(INTENT_FIELD, "")
    if intent and intent not in INTENTS:
        raise ValueError(
            f"{PROFILE_DIRECTIVE}: {INTENT_FIELD}={intent} is not one the inject door takes "
            f"(only {', '.join(sorted(INTENTS))})"
        )
    then = fields.pop(THEN_FIELD, "")
    if then and then != THEN_CONFIRM_OFFER:
        raise ValueError(f"{PROFILE_DIRECTIVE}: {THEN_FIELD}={then} is not {THEN_CONFIRM_OFFER}")
    if then and intent:
        raise ValueError(
            f"{PROFILE_DIRECTIVE}: {THEN_FIELD}={THEN_CONFIRM_OFFER} confirms the offer the reply makes, "
            f"so the ask itself can't carry {INTENT_FIELD}={intent}"
        )
    for key in fields:
        if not PARAMETER_KEY.match(key):
            raise ValueError(f"{PROFILE_DIRECTIVE}: {key!r} is not a parameter's name")
    if not ask:
        raise ValueError(f"{PROFILE_DIRECTIVE}: nothing to ask after the directive")
    if ask.startswith(BENCH_DIRECTIVE):
        raise ValueError(f"no other {BENCH_DIRECTIVE}...] directive may follow {PROFILE_DIRECTIVE}: "
                         "its scheduling readers see only a prompt's first line")
    return ProfileAsk(name=name, prompt=ask, parameters=fields, intent=intent, confirm_offer=bool(then))


def offer_entry(conversation: str, after_task: str | None, offer_id: str = "", not_found: str = "") -> dict:
    """:data:`OFFER_ENTRY` for the offer read after the turn of ``after_task``.

    ``not_found`` is why no confirm went (no live offer, or that turn did not
    complete); the entry is then in ``error``.
    """
    args: dict[str, str | None] = {"conversation": conversation, "after_task": after_task or None}
    if not_found:
        return {"name": OFFER_ENTRY, "args": args, "status": "error", "result": not_found}
    args["offer_id"] = offer_id
    return {"name": OFFER_ENTRY, "args": args, "status": "completed", "result": OFFER_RECORDED}
