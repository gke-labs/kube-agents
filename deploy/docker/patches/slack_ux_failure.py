"""Lead a failure reply with its fact in bold, and offer its closing question as a Try again button.

Installed into the image at ``/opt/hermes/gateway/slack_ux_failure.py``.
``apply_slack_ux_failure.py`` wires four calls: the kanban notifier's
``build_wake_text`` calls :func:`note_wake`, ``_process_message_background``
calls :func:`start`, ``send_final_ledgered`` brackets its send with
:func:`begin` and :func:`end`, and ``_run_agent_queued_followup`` calls
:func:`drop`. No patch wires this module into Hermes' own Slack adapter, which an
operator install does not run, so nothing in the image calls
:func:`maybe_blocks`; the chat.notify stand-in asks :func:`chat_for`. With
``KAGE_SLACK_UX`` off :func:`note_wake` records nothing, so
no reply is marked and every call returns what upstream would have.

Upstream, and why it changes
----------------------------
A card that blocked or failed wakes the Planning Agent, whose reply is the
thread's only word on it. Mock 06's reply opens on what did not happen ("I
couldn't find seeded-z.") and ends on the retry as a question ("Check it
there?"). Upstream renders that reply like any other, so the failure reads as a
paragraph and answering it means typing. Nothing here depends on the reply
taking that shape: any reply to such a wake gets the bold lead, and the button
only when it ends on a yes/no question.

With the flag on, the Slack reply to such a wake is drawn with its first
sentence in bold and, when it ends on one short yes/no question, a choice button
reading :data:`OFFER_LABEL` ("Try again"), whatever the question's words; the
question stays in the reply above it, and a declared step's line never posts. An open question ("Which namespace
should it use?"), a request ("Could you share the namespace?") or an either/or
stays text, since it needs a word, not a click. A reply that declares its next step on a
last line of its own (``slack_moments.next_step``: ``[next: check seeded-a]``) gets that
step as the button instead, whatever its question says, and the line is left out of the
blocks. The line itself is plumbing and is never posted as text, on any chat platform
(:func:`visible`, in the final's send); outside a thread nothing takes its place. A click is the clicker answering in the thread with the button's text
(``gateway/slack_ux_clicks.py``), so the Planning Agent reads it as the user
saying yes. The words are the agent's; only how they are drawn changes. The
``text`` Slack keeps for notifications and for a later read of the thread keeps
the question, and, like every chat final, has no step line.

Which reply is the wake's: :func:`note_wake` marks the subscription's thread
when a Slack wake carries ``blocked``, ``crashed``, ``timed_out`` or
``gave_up``, unless ``gateway/slack_ux_moments.py`` noted the question already
posted (that wake is answered with ``[SILENT]``, so it clears the mark its own
card left instead). The wake's turn claims the mark when it starts (:func:`start`, or
:func:`drop` for a follow-up drained from behind a running turn), and the next
final reply sent for that turn takes the claim within :data:`MARK_TTL_SECONDS`.
Hermes sends that reply under the wake's internal event, under the empty event
it builds for a reply with a follow-up queued behind it, or, when the wake ran
as a follow-up, under the outer turn's event, which may be the user's. A turn
that does not claim never looks: a user's turn starting after the mark was
noted clears it, a turn that was already running or queued when the mark was
noted leaves it for the wake's own turn, and a reply the user's own message
prompted never takes a claim. A claim the turn never sent (a ``[SILENT]`` or
streamed reply) is dropped at the thread's next turn start or by its next final
rather than drawing a later message of the user's. Outside a thread the reply
keeps its question as text, since a click answers in the thread it was clicked
in. Kanban pings and moments are not finals and never look. The marks are this
process's, so a restart between a wake and its reply drops the look, not the
reply.

A reply that arrives as edits to a streamed message, rather than through
``send_final_ledgered``, is drawn as upstream draws it, and its claim is
dropped as an unsent one is.

Where the gateway holds the platform, a wake's reply in an alert's thread is sent by the
kanban notifier's chat.notify stand-in (``kanban_chat_notify``), which has no
blocks to hand :func:`maybe_blocks`. It asks :func:`chat_for` instead, under
the same mark: the reply's first sentence as the headline, the rest as the
detail, and the declared step, else Try again when :func:`present` finds the
offer, as a choice (:func:`layout`, ``agents/platform/scripts/chat_message.py``).

Fail-soft: anything that raises is logged and the reply goes out as upstream
renders it.
"""

from __future__ import annotations

import contextvars
import logging
import re
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

try:
    import slack_presenter as _presenter
except ImportError:  # the scripts directory is not on PYTHONPATH
    _presenter = None
try:
    import chat_message as _chat
except ImportError:  # the scripts directory is not on PYTHONPATH, or predates it
    _chat = None
try:
    import slack_moments as _moments
except ImportError:  # the scripts directory is not on PYTHONPATH
    _moments = None

SLACK_PLATFORM = "slack"

#: The wake kinds whose reply is a failure's announcement. ``completed`` posts
#: the worker's own report, and the review kinds announce nothing.
FAILURE_KINDS = frozenset({"blocked", "crashed", "timed_out", "gave_up"})

#: How long a marked thread waits for its reply, and how many threads are held.
MARK_TTL_SECONDS = 15 * 60
MARKS_MAX = 256

#: The action id prefix of the offer button; ``slack_ux_clicks`` answers any
#: ``<prefix>.choice.<n>``.
ACTION_ID_PREFIX = "kage_failure"
#: What the offer button reads, and so what a click answers in the thread. The
#: reply above it keeps the agent's question, which this says yes to.
OFFER_LABEL = "Try again"

#: What the button is cut from: the reply's last sentence, when it is one
#: question with no markup, after a sentence end or on a line of its own.
#: ``[^.!?]`` keeps it one sentence.
TRAILING_QUESTION = re.compile(r"(?:^|(?<=[.!?])\s+|\n\s*)([^.!?\n]+)\?\s*$")
MARKUP = re.compile(r"[*_~`<>\[\]|]")
#: A question that asks for a word rather than a yes: an open one, by its first
#: word or a question word anywhere in it ("Can you tell me which cluster?"), a
#: request for something ("Could you share the namespace?"), or an either/or. Its
#: click would post the question back as the answer.
OPEN_OPENERS = frozenset(
    {"what", "whats", "which", "who", "whom", "whose", "when", "where", "why", "how", "anything"}
)
OPEN_WORD = re.compile(r"\b(?:what|which|who|whom|whose|when|where|why|how)\b", re.IGNORECASE)
REQUEST = re.compile(
    r"^(?:(?:could|can|would|will) you (?:please )?(?:share|tell|give|send|provide|paste|"
    r"point|list|name|let me know)|do you (?:know|have))\b",
    re.IGNORECASE,
)
#: Words skipped before the opener ("So, which one?"), and what is stripped off it.
OPENER_FILLERS = frozenset({"so", "and", "then", "ok", "okay"})
OPENER_PUNCTUATION = ",;:"
OPENER_CONTRACTION = "'s"
CURLY_APOSTROPHE = "\u2019"
EITHER_OR = re.compile(r"\bor\b", re.IGNORECASE)
#: How a sentence ends, so a soft-wrapped lead is not joined past its end.
SENTENCE_ENDS = (".", "!", "?")
#: A first word capitalised only for starting the sentence, so not "I", "I'll",
#: or an acronym: the button may lower it, and a line opening on one is not a
#: wrapped lead's continuation.
LOWERABLE = re.compile(r"^(?!I(?:'|$))[A-Z](?:[a-z]|$)")

#: Slack's cap on a message's blocks; a reply already at it keeps its question as text.
MESSAGE_BLOCKS_MAX = 50

#: Marked threads, ``(platform, chat_id, thread_id) -> (monotonic time, wall time, card id)``.
_marks: "OrderedDict[tuple[str, str, str], tuple[float, datetime, str]]" = OrderedDict()
#: Marks a queued wake carried to its follow-up's reply, ``(platform, chat_id, thread_id)
#: -> (mark time, when carried)``: taken under any event that arrived before the carry.
_carried: "OrderedDict[tuple[str, str, str], tuple[float, datetime]]" = OrderedDict()

#: The step the final being sent declared, held while its line is kept off the posted text.
_held: contextvars.ContextVar[str] = contextvars.ContextVar("kage_declared_step", default="")
#: Platforms whose finals are no chat post: the API server's reader is a program (the eval
#: among them), which gets the agent's text as written, and the local CLI.
NOT_CHAT_PLATFORMS = frozenset({"api_server", "local"})

#: The marked thread's id ("" outside a thread) for the length of one marked final's send.
_marked: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("kage_failure_reply", default=None)


def enabled() -> bool:
    """Whether ``KAGE_SLACK_UX`` is on and the presenter is importable."""
    return _presenter is not None and _presenter.enabled()


def _key(platform: Any, chat_id: Any, thread_id: Any) -> tuple[str, str, str]:
    """A thread's mark key: its platform too, since a Slack channel and a Chat space
    could share an id, and a mark on one must not draw the other's reply."""
    return str(platform or "").strip().lower(), str(chat_id or ""), str(thread_id or "")


def _wake_note() -> str:
    """``slack_ux_moments.WAKE_NOTE``, the note on a wake whose question is already posted."""
    try:
        from gateway import slack_ux_moments
    except ImportError:  # loaded by path, beside it
        import slack_ux_moments
    return slack_ux_moments.WAKE_NOTE


def note_wake(sub: dict, wake_kinds: Iterable[str], text: str) -> None:
    """Mark ``sub``'s thread when this wake announces a failure on a platform whose
    replies are laid out: Slack, or Google Chat where the gateway serves it
    (``kanban_notifier.chat_ux_on``)."""
    try:
        if not _chat_ux_on(sub.get("platform")):
            return
        if not FAILURE_KINDS & set(wake_kinds or ()):
            return
        key = _key(sub.get("platform"), sub.get("chat_id"), sub.get("thread_id"))
        card = str(sub.get("task_id") or "")
        if _wake_note() in (text or ""):
            # Only this card's own mark: a sibling's failure wake may still be queued.
            if key in _marks and _marks[key][2] == card:
                del _marks[key]
            return
        _marks.pop(key, None)
        _marks[key] = (time.monotonic(), datetime.now(), card)
        while len(_marks) > MARKS_MAX:
            _marks.popitem(last=False)
    except Exception:
        logger.warning("slack_ux_failure: marking the failure wake failed", exc_info=True)


def begin(event: Any) -> Optional[contextvars.Token]:
    """Mark this send when its turn claimed a mark (:func:`start`); see :func:`end`.

    The claim is taken by the wake turn's own reply: under its internal event, under
    the fresh event Hermes sends it under when a follow-up is queued behind it, or,
    for a wake queued behind a user's turn, under that turn's event.
    """
    try:
        source = getattr(event, "source", None)
        if not _carried or source is None:
            return None
        key = _slack_key(source)
        if key is None:
            return None
        carried = _carried.pop(key, None)
        if carried is None:
            return None
        if not (getattr(event, "internal", False) or _queued_reply(event) or _arrived_by(event, carried[1])):
            return None
        if time.monotonic() - carried[0] > MARK_TTL_SECONDS:
            return None
        return _marked.set(key[2])
    except Exception:
        logger.warning("slack_ux_failure: reading the final's thread failed", exc_info=True)
        return None


def start(event: Any) -> None:
    """A turn for ``event`` is starting: a wake claims its thread's mark for its reply,
    and a user's message clears a mark noted before it arrived.

    Any earlier claim is dropped, since the turn that held it is over. A mark noted
    after ``event`` arrived belongs to a wake still to come, and stays.
    """
    try:
        source = getattr(event, "source", None)
        if not (_marks or _carried) or source is None:
            return
        key = _slack_key(source)
        if key is None:
            return
        _carried.pop(key, None)
        mark = _marks.get(key)
        if mark is None:
            return
        if not getattr(event, "internal", False):
            if not _arrived_by(event, mark[1]):
                del _marks[key]
            return
        if not _noted_by(event, mark[1]):
            return
        del _marks[key]
        _carried[key] = (mark[0], datetime.now())
        while len(_carried) > MARKS_MAX:
            _carried.popitem(last=False)
    except Exception:
        logger.warning("slack_ux_failure: claiming or clearing the turn's mark failed", exc_info=True)


def drop(source: Any, pending_event: Any) -> None:
    """:func:`start` for a follow-up drained from behind the turn on ``source``.

    A follow-up with no queued event (a ``/steer``) still ends the turn before it,
    so it drops that turn's claim.
    """
    if pending_event is not None:
        start(pending_event)
        return
    try:
        key = _slack_key(source) if _carried and source is not None else None
        if key is not None:
            _carried.pop(key, None)
    except Exception:
        logger.warning("slack_ux_failure: dropping the turn's claim failed", exc_info=True)


def _slack_key(source: Any) -> Optional[tuple[str, str, str]]:
    platform = getattr(getattr(source, "platform", None), "value", getattr(source, "platform", ""))
    if str(platform or "").lower() not in _chat_ux_platforms():
        return None
    return _key(platform, source.chat_id, getattr(source, "thread_id", None))


def _chat_ux_on(platform: Any) -> bool:
    """Whether ``platform``'s failure replies are laid out: Slack with the flag on, or Google
    Chat with the flag on where the gateway serves it (the A2A gateway lays the reply
    out; Hermes's own Google Chat adapter takes text). Anything wrong
    reads as off."""
    name = str(platform or "").strip().lower()
    if not enabled():
        return False
    if name == SLACK_PLATFORM:
        return True
    notifier = _notifier()
    if notifier is None or name not in notifier.CHAT_UX_PLATFORMS:
        return False
    try:
        return bool(notifier.gateway_serves(name))
    except Exception:  # noqa: BLE001 - presentation must not fail a delivery
        logger.debug("slack_ux_failure: reading the gateway's served platforms failed", exc_info=True)
        return False


def _notifier() -> Any:
    """``gateway.kanban_notifier``, read when a send runs; None on an image without it."""
    try:
        try:
            from gateway import kanban_notifier
        except ImportError:  # Unit tests import the patch modules flat.
            import kanban_notifier
        return kanban_notifier
    except Exception:  # noqa: BLE001 - presentation must not fail a delivery
        return None


def _chat_ux_platforms() -> tuple:
    """The platforms whose failure replies are laid out (kanban_notifier.CHAT_UX_PLATFORMS); Slack alone without the module."""
    notifier = _notifier()
    return tuple(notifier.CHAT_UX_PLATFORMS) if notifier is not None else (SLACK_PLATFORM,)


def _queued_reply(event: Any) -> bool:
    """Whether ``event`` is the empty one Hermes sends a finished turn's reply under when
    a follow-up is queued behind it, for a turn with no inbound message."""
    return not (
        getattr(event, "internal", False)
        or getattr(event, "message_id", None)
        or getattr(event, "ledger_message_id", None)
        or getattr(event, "text", "")
    )


def _arrived_by(event: Any, moment: datetime) -> bool:
    """Whether ``event`` arrived by ``moment``, as ``MessageEvent.timestamp`` records it."""
    arrived = getattr(event, "timestamp", None)
    return isinstance(arrived, datetime) and arrived.tzinfo is None and arrived <= moment


def _noted_by(event: Any, moment: datetime) -> bool:
    """Whether ``moment`` is no later than ``event``'s arrival; true when it has none."""
    arrived = getattr(event, "timestamp", None)
    if not isinstance(arrived, datetime) or arrived.tzinfo is not None:
        return True
    return moment <= arrived


def end(token: Optional[contextvars.Token]) -> None:
    """Undo :func:`begin`, and drop any step :func:`visible` held."""
    _held.set("")
    if token is not None:
        _marked.reset(token)


def visible(event: Any, text: Any) -> Any:
    """The final ``text`` as a chat platform posts it: without a declared step's line.

    The ``[next: ...]`` line is plumbing, so no chat surface shows it, on any
    platform and with the flag on or off. The step it declares is held for
    :func:`maybe_blocks`, which draws it as the reply's button in a thread. A
    program's platform (:data:`NOT_CHAT_PLATFORMS`) gets the text as written.
    """
    try:
        source = getattr(event, "source", None)
        platform = getattr(getattr(source, "platform", None), "value", getattr(source, "platform", ""))
        if not isinstance(text, str) or _moments is None or str(platform or "").lower() in NOT_CHAT_PLATFORMS:
            return text
        _held.set(_moments.next_step(text)[1])
        return _moments.visible_text(text) or text
    except Exception:
        logger.warning("slack_ux_failure: taking the step line off the final failed", exc_info=True)
        return text


def present(content: str) -> tuple[str, str]:
    """``(content with its first sentence in bold, offer label or "")``.

    A first sentence soft-wrapped onto the next lines is bolded line by line,
    since Slack shows each line as written; a line opening on a word that is
    capitalised only to start a sentence ("Pod:", not "API"), a list item,
    heading or fence does not continue it. A code span in it, found
    as ``slack_presenter`` finds one, stays code, with the words on either side
    bolded and the span not (``**Couldn't find** `seeded-z`.``). The bold is
    left off when the first line opens with other markup, a heading or a list
    marker, or the first sentence holds markup outside its code spans, since a
    ``*`` inside would unpair. The offer is the last sentence when it is one
    yes/no question with no markup, not on a list item or heading line nor
    indented or carrying on the line above, nor cut short on its line at an
    abbreviation's period ("vs.", "e.g."), that fits a button, with the ``?`` dropped and
    its first letter lowered unless that would change a word that is
    capitalised anyway ("I", "OK", "API").
    """
    # The presenter's code-span placeholders are NULs; a NUL of the reply's own would be read as one.
    text = (content or "").replace("\x00", "")
    lead = text.lstrip()
    indent = text[: len(text) - len(lead)]
    lines = lead.split("\n")
    taken = 1
    while (
        taken < len(lines)
        and not _presenter._first_sentence(_presenter._hold_code(lines[taken - 1])[0])[1]
        and _wraps(lines[taken - 1], lines[taken])
    ):
        taken += 1
    # A period inside a code span does not end the sentence.
    held, spans = _presenter._hold_code(lines[taken - 1])
    sentence, rest = (_presenter._restore_code(part, spans) for part in _presenter._first_sentence(held))
    strong = [_bold(line) for line in lines[: taken - 1]] + [_bold(sentence) if sentence else None]
    if all(strong) and not (_presenter.LIST_MARKER.match(lines[0]) or _presenter.HEADING.match(lines[0])):
        strong[-1] += f" {rest}" if rest else ""
        bolded = indent + "\n".join(strong + lines[taken:])
    else:
        bolded = text
    match = TRAILING_QUESTION.search(text.rstrip())
    question = match.group(1).strip() if match else ""
    if not question or MARKUP.search(question) or len(question) > _presenter.BUTTON_TEXT_MAX:
        return bolded, ""
    # A line break ends the sentence, whatever the line above ends on.
    before = text[: match.start(1)]
    if before.rstrip(" \t") == before.rstrip() and _after_abbreviation(before.rstrip(), question):
        return bolded, ""
    *above, last = text.rstrip().rsplit("\n", 2)[-2:]
    if _presenter.LIST_MARKER.match(last) or _presenter.HEADING.match(last):
        return bolded, ""
    own_line = text[: match.start(1)].rstrip(" \t").endswith("\n")
    if own_line and (last[:1].isspace() or _wraps(above[0], last)):
        return bolded, ""
    word = question.split()[0]
    if (
        _opener(question) in OPEN_OPENERS
        or OPEN_WORD.search(question)
        or REQUEST.match(question)
        or EITHER_OR.search(question)
    ):
        return bolded, ""
    if LOWERABLE.match(word):
        question = question[0].lower() + question[1:]
    return bolded, question


def _after_abbreviation(before: str, question: str) -> bool:
    """Whether ``before`` ends on a period ``slack_presenter`` does not read as a sentence end
    ("vs.", "e.g.", "No." before a number), so ``question`` is only the tail of its sentence."""
    tail = max(0, len(before) - _presenter.ABBREVIATION_TAIL)
    numbered = _presenter.NUMBER_ABBREVIATION_END.search(before, tail) and _presenter.NUMBER_NEXT.match(question)
    return bool(numbered or _presenter.ABBREVIATION_END.search(before, tail))


def _opener(question: str) -> str:
    """The word ``question`` opens on, lowered, past a filler ("So, which") and without a trailing 's."""
    for word in question.replace(CURLY_APOSTROPHE, "'").lower().split():
        word = word.strip(OPENER_PUNCTUATION)
        if word not in OPENER_FILLERS:
            return word.removesuffix(OPENER_CONTRACTION)
    return ""


def _bold(sentence: str) -> Optional[str]:
    """``sentence`` with each run of words outside its code spans in bold, or None
    when markup sits outside a code span, a bolded run touches a span without a
    space between (Slack would show the ``*`` as typed), or no run holds a word."""
    held, spans = _presenter._hold_code(sentence)
    parts = _presenter.CODE_PLACEHOLDER.split(held)
    runs, spans = parts[0::2], [spans[int(i)][0] for i in parts[1::2]]
    if any(MARKUP.search(run) for run in runs):
        return None
    out = []
    for i, run in enumerate(runs):
        core = run.strip()
        if any(c.isalnum() for c in core):
            if (i > 0 and not run[:1].isspace()) or (i < len(spans) and not run[-1:].isspace()):
                return None
            start = run.index(core)
            run = f"{run[:start]}**{core}**{run[start + len(core):]}"
        out.append(run + (spans[i] if i < len(spans) else ""))
    strong = "".join(out)
    return strong if "**" in strong else None


def _wraps(above: str, line: str) -> bool:
    """Whether ``line`` carries on a sentence ``above`` left open at its end, rather
    than starting one of its own or a block; a blank line leaves nothing open."""
    return (
        bool(above.strip())
        and not above.rstrip().endswith(SENTENCE_ENDS)
        and _continues(line)
        and not LOWERABLE.match(line.lstrip())
    )


def _continues(line: str) -> bool:
    """Whether ``line`` carries on the sentence above it rather than starting a block."""
    return bool(line.strip()) and not (
        _presenter.LIST_MARKER.match(line) or _presenter.HEADING.match(line) or _presenter._opens_fence(line)
    )


def _next_step(content: str) -> tuple[str, str]:
    """``slack_moments.next_step``: the reply without its declared step's line, and the step's label."""
    return _moments.next_step(content) if _moments is not None else (content, "")


def layout(content: str, in_thread: bool) -> Optional[dict]:
    """A failure reply as a ``kube-agents.chat/v1`` message: :func:`present`'s offer, or the
    declared next step in its place, as its button, only ``in_thread``. The step's line is
    never part of the layout, in a thread or out of one."""
    # The send's visible() has usually taken the line off already and held the step.
    content, step = _next_step(content)
    step = (step or _held.get()) if in_thread else ""
    content = _moments.visible_text(content) or content if _moments is not None else content
    _bolded, offer = present(content)
    if step and _chat.command_word(_chat._button_text(step)):
        # A step the gateway would act on as a command is no choice; the question's Try again stands.
        # Read as its button reads it, format characters gone, so a command hidden by a zero-width
        # character falls back to Try again here rather than leaving the reply with no button.
        step = ""
    return _chat.failure_message(content, bool((step or offer) and in_thread), step)


def chat_for(content: str) -> Optional[dict]:
    """The ``kube-agents.chat/v1`` layout of a marked failure reply, or None for any other.

    :func:`maybe_blocks` for the chat.notify stand-in: the offer only in a thread,
    since a click answers in the thread it was clicked in.
    """
    thread = _marked.get()
    if thread is None or _chat is None:
        return None
    try:
        return layout(content, bool(thread))
    except Exception:
        logger.warning("slack_ux_failure: laying out the failure reply failed", exc_info=True)
        return None


def maybe_blocks(content: str, render: Callable[[str], Optional[list]]) -> Optional[list]:
    """``render(content)``, or for a marked reply its :func:`present` form plus its offer: the
    declared next step, else Try again."""
    thread = _marked.get()
    if thread is None:
        return render(content)
    try:
        # visible() has usually taken the step's line off already and held the step.
        shown, step = _next_step(content)
        step = step or _held.get()
        shown = _moments.visible_text(shown) or shown if _moments is not None else shown
        bolded, offer = present(shown)
        blocks = render(bolded)
        if blocks is None:
            return render(shown)
        label = step or (OFFER_LABEL if offer else "")
        if label and thread and len(blocks) < MESSAGE_BLOCKS_MAX:
            return list(blocks) + _presenter.blocks_answer(
                "", choices=[label], action_id_prefix=ACTION_ID_PREFIX,
            )
        # No button can carry the step (outside a thread, or no room): nothing takes its place.
        return blocks
    except Exception:
        logger.warning("slack_ux_failure: drawing the failure reply failed", exc_info=True)
        return render(content)
