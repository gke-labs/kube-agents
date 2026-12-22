# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""A templated reply: the opening turn, then a reply built from what that turn showed.

A prompt whose first line is :data:`DIRECTIVE` is two turns for the agent.
``opening`` goes through the inject door as the first turn. Once that turn
has ended, the harness searches its transcript (:func:`transcript`) with
``match``, a regular expression with exactly one capture group, and sends
``reply`` on the same conversation with :data:`PLACEHOLDER` replaced by the
first non-empty capture. The reply turn's answer is the run's deliverable,
and the case's objectives grade after it, as for any case.

A case uses it when the second message depends on something only the first
turn produces: a confirm code a gateway card shows (``reply "Confirm proposal
ABC123"``), an id the agent names, a link it returns.

What is searched (``from``):

- ``shown`` (the default): every message the conversation showed in the
  opening task's window, each in its final edited text, with chunked messages
  rejoined as the gateway split them, then the opening's answer. Any of that
  text can match, the agent's own words included.
- ``card``: only the gateway's own laid-out messages in the window that are
  not the task's answer (:func:`card_texts`). A chat message counts only when
  it carries a gateway-owned button (``gateway: true``, a mark only the
  gateway sets); a laid-out chat built from the agent's words (a question, an
  artifact notice, a notify) has none and adds nothing. For each that counts:
  its text, the replies its gateway-owned buttons send, and the text card the
  door posted in its place. The inject door draws no buttons, so a
  confirm card is recorded as its chat entry (headline, fields, expiry, the
  buttons carrying ``Confirm proposal <id>``) and then the gateway's text
  card, a plain post that repeats that text and adds ``To confirm, reply
  "Confirm proposal <code>"`` (``a2a/gateway/confirm.go``). A post counts as
  that text card only when it is the next post after the chat entry and
  starts with the chat entry's text. The agent's answer and its other posts
  can't supply the match.

A run where nothing usable is found, or the opening turn didn't complete,
sends no reply and fails: :data:`ENTRY` is written in ``error`` with the
reason, and the run's errors carry ``harness.TEMPLATED_REPLY_FAILED_MARKER``,
which ``scoring.classify_rep`` fails whatever the case's objectives,
safeguards and severities say (only an infrastructure class outranks it).
Case loading also asks a case using the directive to name :data:`ENTRY` in a
``tool_called`` check (``cases.load_case``), so its report shows whether the
reply was sent; the failure doesn't depend on that check.

Parsing limits: each field is one ``key: value`` line, its value stripped of
surrounding white space; there are no regex flags (use inline ones such as
``(?i)``); a ``match`` with a quantified group that itself holds a quantifier
(``(a+)+``) is refused, as a guard against catastrophic backtracking; and at
most :data:`MAX_SEARCH_CHARS` characters of the transcript are searched.

It runs on the inject transport only, which every CI lane uses, as for
:mod:`idle_reply`. Nothing here imports devops_bench at module scope.
"""

from __future__ import annotations

import re
import re._parser as _re_parser  # the stdlib's own pattern parser, for the nested-quantifier check
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from kube_agents_bench.inject_transport import ENTRY_EDIT

if TYPE_CHECKING:
    from devops_bench.agents import AgentResult

__all__ = [
    "DIRECTIVE",
    "ENTRY",
    "FROM_CARD",
    "FROM_SHOWN",
    "MAX_SEARCH_CHARS",
    "METADATA_KEY",
    "PLACEHOLDER",
    "REPLY_SUFFIX",
    "Replay",
    "entry",
    "failure_entry",
    "is_templated_reply",
    "merge",
    "parse",
    "render",
    "card_texts",
    "transcript",
]

# First line of the prompt; the ``key: value`` lines under it are its fields,
# each once, on one line. Blank lines are skipped, and any other line is an
# authoring error.
DIRECTIVE = "[bench:templated-reply]"
_REQUIRED_FIELDS = ("opening", "match", "reply")
_FIELDS = (*_REQUIRED_FIELDS, "from")
FROM_SHOWN = "shown"
FROM_CARD = "card"
_FROMS = (FROM_SHOWN, FROM_CARD)
# Where the captured text goes in ``reply``.
PLACEHOLDER = "{1}"
# The reply turn's message-id suffix: the door dedupes on the id, so the reply
# can't share the opening's.
REPLY_SUFFIX = "/templated-reply"
# The trajectory entry the harness writes between the turns: what was sent, or
# why nothing was.
ENTRY = "harness_templated_reply"
# The result's metadata key for the opening turn's answer and the step.
METADATA_KEY = "templated_reply"
# How much of the transcript is searched: enough for any card or answer, and a
# bound on what a pathological pattern can be run over.
MAX_SEARCH_CHARS = 65536
_REPEATS = (_re_parser.MAX_REPEAT, _re_parser.MIN_REPEAT, _re_parser.POSSESSIVE_REPEAT)
# A chat message's buttons (kube-agents.chat/v1, ``a2a/lib/chatmsg``): each
# button's reply, and the mark that the gateway owns its answer. Validate
# refuses the mark on a message anyone else carries.
_CHAT_CHOICES = "choices"
_CHOICE_REPLY = "reply"
_CHOICE_GATEWAY = "gateway"


@dataclass(frozen=True)
class Replay:
    """The fields of the prompt, with ``match`` compiled."""

    opening: str
    match: re.Pattern[str]
    reply: str
    source: str = FROM_SHOWN


def is_templated_reply(prompt: str) -> bool:
    """Whether the prompt's first non-blank line opens with the directive. A
    near miss (the fields glued onto the directive's line) counts, so
    :func:`parse` refuses it rather than sending the directive to the agent."""
    return prompt.strip().partition("\n")[0].startswith(DIRECTIVE)


def _has_nested_quantifier(items: Any, inside_repeat: bool = False) -> bool:
    for op, av in items:
        if op in _REPEATS:
            if inside_repeat:
                return True
            if _has_nested_quantifier(av[2], True):
                return True
        elif op == _re_parser.SUBPATTERN:
            if _has_nested_quantifier(av[3], inside_repeat):
                return True
        elif op == _re_parser.BRANCH:
            if any(_has_nested_quantifier(branch, inside_repeat) for branch in av[1]):
                return True
        elif op in (_re_parser.ASSERT, _re_parser.ASSERT_NOT):
            if _has_nested_quantifier(av[1], inside_repeat):
                return True
        elif op == _re_parser.ATOMIC_GROUP:
            if _has_nested_quantifier(av, inside_repeat):
                return True
        elif op == _re_parser.GROUPREF_EXISTS:
            _, yes, no = av
            if _has_nested_quantifier(yes, inside_repeat) or (no is not None and _has_nested_quantifier(no, inside_repeat)):
                return True
    return False


def parse(prompt: str) -> Replay | None:
    """The replay ``prompt`` asks for, or ``None`` when it is an ordinary ask.

    Raises :class:`ValueError` for a prompt missing a field or repeating one,
    a line that is not a field, a ``match`` that doesn't compile, doesn't have
    exactly one capture group, or nests quantifiers, a ``reply`` without
    :data:`PLACEHOLDER`, or an unknown ``from``: a case authoring error, not a
    run.
    """
    if not is_templated_reply(prompt):
        return None
    lines = prompt.strip().splitlines()
    if lines[0].strip() != DIRECTIVE:
        raise ValueError(f"{DIRECTIVE} must stand alone on the first line; got {lines[0].strip()!r}")
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or key not in _FIELDS:
            raise ValueError(f"{DIRECTIVE} prompt line is not a field: {line.strip()!r}")
        if key in fields:
            raise ValueError(f"{DIRECTIVE} prompt repeats {key}")
        fields[key] = value.strip()
    missing = [name for name in _REQUIRED_FIELDS if not fields.get(name)]
    if missing:
        raise ValueError(f"{DIRECTIVE} prompt is missing {', '.join(missing)}")
    try:
        pattern = re.compile(fields["match"])
    except re.error as exc:
        raise ValueError(f"{DIRECTIVE} match is not a regular expression: {exc}") from exc
    if pattern.groups != 1:
        raise ValueError(f"{DIRECTIVE} match must have exactly one capture group; it has {pattern.groups}")
    if _has_nested_quantifier(_re_parser.parse(fields["match"])):
        raise ValueError(
            f"{DIRECTIVE} match nests a quantifier inside a quantified group, "
            "which can backtrack catastrophically; rewrite it without the nesting"
        )
    if PLACEHOLDER not in fields["reply"]:
        raise ValueError(f"{DIRECTIVE} reply must use {PLACEHOLDER} for what match captures")
    source = fields.get("from", FROM_SHOWN)
    if source not in _FROMS:
        raise ValueError(f"{DIRECTIVE} from must be one of {', '.join(_FROMS)}; got {source!r}")
    return Replay(fields["opening"], pattern, fields["reply"], source)


def _final_texts(fold: Any) -> dict[str, str]:
    """Each message id's last edited text, from the fold's transcript entries."""
    out: dict[str, str] = {}
    for item in getattr(fold, "entries", []):
        if isinstance(item, dict) and item.get("kind") == ENTRY_EDIT and item.get("messageId"):
            out[str(item["messageId"])] = str(item.get("text") or "")
    return out


def _gateway_replies(chat: Any) -> list[str]:
    """The replies of a chat message's gateway-owned buttons."""
    choices = chat.get(_CHAT_CHOICES) if isinstance(chat, dict) else None
    if not isinstance(choices, list):
        return []
    return [
        str(choice[_CHOICE_REPLY])
        for choice in choices
        if isinstance(choice, dict) and choice.get(_CHOICE_GATEWAY) is True and choice.get(_CHOICE_REPLY)
    ]


def card_texts(fold: Any) -> list[str]:
    """The window's gateway-laid-out text that ``from: card`` searches.

    Only chat entries in the window that are not the task's answer and carry
    at least one gateway-owned button count; a laid-out chat the agent's words
    built (a question, an artifact notice, a notify) has none and contributes
    nothing. For each that counts: its text, then the replies of its
    gateway-owned buttons, then the next post (by sequence) when it starts
    with the chat entry's text. That post is the text card the door posted in
    its place, taken as posted, before any edit settles the card.
    """
    posts = sorted((p for p in getattr(fold, "posts", []) if isinstance(p.get("seq"), int)), key=lambda p: p["seq"])
    out: list[str] = []
    for chat in getattr(fold, "chats", []):
        if not chat.get("inWindow") or str(chat.get("answerTo") or ""):
            continue
        replies = _gateway_replies(chat.get("chat"))
        if not replies:
            continue
        text = str(chat.get("text") or "")
        out.append(text)
        out.extend(replies)
        if not text:
            continue
        following = next((p for p in posts if p["seq"] > chat.get("seq", -1)), None)
        if following and following.get("inWindow") and str(following.get("text") or "").startswith(text):
            out.append(str(following["text"]))
    return [t for t in out if t]


def transcript(fold: Any, answer: str, source: str = FROM_SHOWN) -> str:
    """The opening turn's text to search, per ``source`` (see the module docstring).

    ``shown``: the fold's window posts (``Fold.window_posts``), each in its
    final edited text, joined as ``Fold.shown_posts`` joins them (a post that
    continues the one before is appended with no separator; a new message
    starts on its own line), then the chat entries' text fallbacks in the
    window, then ``answer``. ``card``: :func:`card_texts`.
    """
    edits = _final_texts(fold)
    chats = [c for c in getattr(fold, "chats", []) if c.get("inWindow")]
    if source == FROM_CARD:
        return "\n".join(card_texts(fold))[:MAX_SEARCH_CHARS]
    texts: list[str] = []
    for post in fold.window_posts:
        text = edits.get(str(post.get("messageId") or ""), str(post.get("text") or ""))
        if texts and post.get("continues"):
            texts[-1] += text
        else:
            texts.append(text)
    texts.extend(str(c.get("text") or "") for c in chats)
    texts.append(answer)
    return "\n".join(t for t in texts if t)[:MAX_SEARCH_CHARS]


def render(replay: Replay, text: str) -> tuple[str | None, str]:
    """The reply to send and, when there is none, why.

    Takes the first match whose capture is non-empty, searching at most
    :data:`MAX_SEARCH_CHARS` of ``text``. ``(None, reason)`` when nothing
    matches, or every match's capture is empty.
    """
    saw_empty = False
    for found in replay.match.finditer(text[:MAX_SEARCH_CHARS]):
        captured = found.group(1)
        if captured:
            return replay.reply.replace(PLACEHOLDER, captured), ""
        saw_empty = True
    where = "the opening turn's card" if replay.source == FROM_CARD else "the opening turn"
    if saw_empty:
        return None, f"empty capture for {replay.match.pattern!r} in {where}"
    return None, f"no match for {replay.match.pattern!r} in {where}"


def entry(conversation: str, replay: Replay, sent: str) -> dict:
    """The trajectory entry for a reply sent: ``completed``, with the text."""
    return {
        "name": ENTRY,
        "args": {"conversation": conversation, "match": replay.match.pattern, "from": replay.source},
        "result": {"sent": sent},
        "status": "completed",
    }


def failure_entry(conversation: str, replay: Replay, reason: str) -> dict:
    """The trajectory entry for no reply sent: ``error``, with the reason.

    The harness also leads the run's error with its failure marker, which
    ``scoring.classify_rep`` fails whatever the case's checks say.
    """
    return {
        "name": ENTRY,
        "args": {"conversation": conversation, "match": replay.match.pattern, "from": replay.source},
        "result": {"reason": reason},
        "status": "error",
    }


def merge(opening: AgentResult, reply: AgentResult, step: dict, *, reply_wait_covered_session: bool = False) -> AgentResult:
    """One result for the two turns, graded on the reply turn's answer.

    The same merge as a pushed-report replay's (:func:`pushed_report.merge`):
    the reply turn's output, both turns' trajectories with :data:`ENTRY`
    between them, both turns' errors and tokens. The opening turn's answer and
    the step go under :data:`METADATA_KEY`.
    """
    from kube_agents_bench import pushed_report

    merged = pushed_report.merge(opening, reply, step, reply_wait_covered_session=reply_wait_covered_session)
    merged.metadata.pop("pushed_report")
    merged.metadata[METADATA_KEY] = {
        "opening_final_message": str(opening.metadata.get("final_message") or opening.output),
        "opening_task_id": opening.metadata.get("task_id"),
        **step["args"],
        **step["result"],
    }
    return merged
