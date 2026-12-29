"""The Slack presentation as ``kube-agents.chat/v1`` messages, for the A2A gateway.

Pure functions only, like the presenters they port: nothing here imports the
Hermes gateway, the Slack SDK or the network. The chat gateway
renders a chat message and composes nothing (``docs/designs/spec-a2a-payloads.md``,
"Chat messages"), so the composing that ``slack_status``, ``slack_presenter`` and
``slack_moments`` do for Block Kit happens here instead, with the same rules and
caps, and the result is a dict the notify route carries beside its text
fallback. The Block Kit functions are untouched: the Hermes Slack UX the image
still carries keeps them, byte for byte, and every function here is new.

Each builder returns the chat message, or None where Block Kit posts the plain text
(an answer that opens on a code fence, a rest past the fold's cap). ``*_text``
builds the fallback where the caller has no text of its own; it is plain, since
the gateway escapes the fallback itself. Every field carries the raw text: the
renderer escapes, so none can mention anyone.

Where the spec refuses what today clips, the emitter clips: the newest
:data:`slack_status.ROWS_MAX` plan items, the last :data:`slack_status.STEPS_MAX`
steps of each, and the first :data:`AFTER_MAX` ``after`` lines, which today
leaves uncapped. A choice whose label or reply the gateway would act on as a
command (:func:`command_word`) is left in ``detail`` instead of becoming a
button, and so is an answer's step or option that reads as a fixed option reply
(:data:`FIXED_OPTION_REPLY`). The shared cases in ``tests/conformance/chat/`` are the contract;
``deploy/docker/patches/test_chat_conformance.py`` runs them.
"""

from __future__ import annotations

import bisect
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

import chat_notify as _notify
import slack_moments as _moments
import slack_presenter as _presenter
import slack_status as _status

#: The schema every message carries.
SCHEMA = "kube-agents.chat/v1"
#: ``tone`` values: green for done and yours to act on, yellow for waiting on you, red for critical.
TONE_SUCCESS = "success"
TONE_ATTENTION = "attention"
TONE_CRITICAL = "critical"
#: ``mark.settle`` values, spelled as ``slack_presenter`` names the settles.
SETTLE_DONE = _presenter.SETTLE_DONE
SETTLE_BLOCKED = _presenter.SETTLE_BLOCKED
SETTLE_FAILED = _presenter.SETTLE_FAILED

#: The spec's caps that today does not already apply.
NOTE_MAX = 300
DETAIL_MAX = 2000
ROWS_MAX = 20
AFTER_MAX = 5
FOLD_TITLE_DEFAULT = "why"
FOLD_TITLE_MAX = 40
FOLD_TEXT_MAX = 12000
CHOICES_MAX = 10
LINKS_MAX = 10
REPLY_MAX = 400
PLAN_RESULT_MAX = 256
PLAN_ID_MAX = 64
#: A ``severity`` or ``mark`` token: 1-16 characters of ``[a-z0-9-]``.
TOKEN = re.compile(r"[a-z0-9-]{1,16}")
#: A URL a link's label carries, and the marks that do not render, as the
#: validator reads them (``a2a/lib/chattext/links.go``, RE2's ASCII ``\s``); a label whose URL
#: names another host is refused, and with it the whole message.
LABEL_URL = re.compile(r"https?://[^\t\n\f\r /?#&<>|'\")]*", re.IGNORECASE)
LABEL_MARKS = frozenset("*_`")
LABEL_HOST_TRAILING = ".,;!"
#: The category a button's text and reply may not hold (``chatmsg.ButtonText``).
FORMAT_CATEGORY = "Cf"
#: The characters the validator drops from a label before reading it for a URL
#: (``chattext.LabelIgnorable``): the format characters and the other
#: Default_Ignorable_Code_Points, less the Hangul fillers, as inclusive ranges.
#: Copied from ``a2a/lib/chattext/testdata/label-ignorable-ranges.json``, which a
#: Go test keeps current; ``test_chat_message.py`` checks this copy against it, so
#: the two can't drift with a Unicode upgrade (#9316). Python's own ``unicodedata``
#: has no Default_Ignorable property and may carry another Unicode version.
LABEL_IGNORABLE_RANGES: tuple[tuple[int, int], ...] = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x0600, 0x0605),
    (0x061C, 0x061C),
    (0x06DD, 0x06DD),
    (0x070F, 0x070F),
    (0x0890, 0x0891),
    (0x08E2, 0x08E2),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFF0, 0xFFFB),
    (0x110BD, 0x110BD),
    (0x110CD, 0x110CD),
    (0x13430, 0x1343F),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
LABEL_IGNORABLE_STARTS = tuple(start for start, _ in LABEL_IGNORABLE_RANGES)
#: The Hangul fillers, which browsers draw as a blank: a label holding one
#: beside "http" misnames its destination (``chattext.unsafeClaim``).
HANGUL_FILLERS = frozenset("\u115f\u1160\u3164\uffa0")
#: The bidirectional controls that reorder runs of text: a label holding one
#: misnames its destination whatever else it holds (``chattext.unsafeClaim``).
BIDI_REORDERS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
#: The implicit direction marks, honest in right-to-left prose: only beside a URL's marks.
BIDI_MARKS = frozenset("\u061c\u200e\u200f")

#: ``slack_presenter.arrival_reaction``'s emoji names, as ``mark.ask`` tokens.
ASK_BY_REACTION = {
    _presenter.REACTION_QUESTION: "question",
    _presenter.REACTION_INVESTIGATE: "investigate",
    _presenter.REACTION_FLEET: "fleet",
    _presenter.REACTION_UPGRADE: "upgrade",
    _presenter.REACTION_COST: "cost",
    _presenter.REACTION_SECURITY: "security",
    _presenter.REACTION_CHANGE: "change",
    _presenter.REACTION_BOARD: "board",
    _presenter.REACTION_INCIDENT: "incident",
}

#: A needs-you choice's reply: the label, then the card it answers, as a click
#: posts it today (``slack_ux_clicks.CARD_NOTE`` after a blank line).
NEEDS_YOU_REPLY = "{label}\n\n(Clicked on the question from card {card}.)"
#: The ``update`` keys a card's notifies carry, each with a serial no other
#: message repeats, before or after a restart: a plan's is the notifier
#: process's nonce and count, a question's the ``blocked`` event that asked it
#: (the nonce and count when unknown), and the alert the event watcher posted
#: is keyed by its event session (``chat_notify.alert_update_key``).
PLAN_UPDATE = "plan-{card}-{serial}"
QUESTION_UPDATE = "question-{card}-{serial}"
#: Plan item statuses whose title shows the note, so the note rides beside it.
NOTE_STATUSES = frozenset({_status.TASK_RUNNING, _status.TASK_ERROR})
#: Today's suffix on the recommended incident option's label; on next the
#: choice is primary instead.
RECOMMENDED_SUFFIX = " (recommended)"
#: The fixed option replies, ``slack_ux_incident.OPTION_REPLY`` and ``SINGLE_REPLY``: what the
#: report's call to action asks for, naming the option and nothing else. The one reply the spec
#: lets leave its label out (``a2a/lib/chattext`` ``IsOptionReply``); matched whole.
FIXED_OPTION_REPLY = re.compile(r"apply(?: Option [A-Z])?")
#: An incident option in the text fallback: its label, then the reply that asks for it.
TRIAGE_OFFER = "{label} — {reply}"
#: A triage link's label, ``slack_ux_incident.LINK_LABEL``.
TRIAGE_LINK_LABEL = "{label} ↗"
#: The failure reply's offer, ``slack_ux_failure.OFFER_LABEL``.
OFFER_LABEL = "Try again"
#: Opens the line that says, at the end of an answer's detail, a declared step too long for a
#: button or holding a bracket (``slack_moments.refused_step``), or reading as a fixed option reply.
REFUSED_STEP_LEAD = "Next step: "

# --- the gateway's command words (a2a/lib/chattext/commands.go) ----------

#: ``isStop``'s words, matched on the normalized text.
STOP_WORDS = frozenset({"stop", "cancel", "abort"})
#: ``isStatusQuery``'s exact phrases.
STATUS_QUERIES = frozenset({
    "what is it doing", "whats it doing", "what are you doing", "whats happening", "what is happening",
    "whats going on", "what is going on", "status", "progress", "any progress", "any update",
    "any updates", "where are we", "hows it going", "how is it going",
})
#: ``isStatusQuery``'s wide rule: a status word and an interrogative opening, in a short text.
WIDE_MATCH_LEN_CAP = 48
STATUS_WORDS = ("doing", "happening", "going on", "update")
STATUS_OPENERS = ("what", "how", "any", "is ", "are ")
#: ``isDelegate``: the word, a separator after it, then something to do.
DELEGATE_WORD = "delegate"
DELEGATE_SEPARATORS = frozenset(" \t\n:,-—")
#: ``isSessionCommand``: a leading slash and the word, then the end or whitespace.
SESSION_COMMAND = re.compile(r"/session(?:\s|$)", re.IGNORECASE)
NORMALIZE_SPACES = frozenset(" \t\n")


def normalize(text: str) -> str:
    """The gateway's ``normalize``: lower case, letters and digits, single spaces, apostrophes dropped."""
    out: list[str] = []
    last_space = True
    for char in str(text or "").strip().lower():
        if "a" <= char <= "z" or "0" <= char <= "9":
            out.append(char)
            last_space = False
        elif char == "'":
            last_space = False
        elif char in NORMALIZE_SPACES:
            if not last_space:
                out.append(" ")
            last_space = True
    return "".join(out).strip()


def _status_query(text: str) -> bool:
    words = normalize(text)
    if words in STATUS_QUERIES:
        return True
    if len(words) > WIDE_MATCH_LEN_CAP:
        return False
    return any(w in words for w in STATUS_WORDS) and words.startswith(STATUS_OPENERS)


def _delegate(text: str) -> bool:
    trimmed = str(text or "").strip()
    word = len(DELEGATE_WORD)
    if len(trimmed) <= word or trimmed[:word].lower() != DELEGATE_WORD or trimmed[word] not in DELEGATE_SEPARATORS:
        return False
    return bool(trimmed[word:].lstrip(":,-— \t\n").strip())


def command_word(text: str) -> bool:
    """Whether the gateway would act on ``text`` as a command, whatever the route or state.

    The superset the spec judges a choice against: a stop word, a status ask in
    its wide form, ``/session`` or the ``delegate`` prefix.
    """
    raw = str(text or "")
    return (
        normalize(raw) in STOP_WORDS
        or _status_query(raw)
        or bool(SESSION_COMMAND.match(raw.strip()))
        or _delegate(raw)
    )


# --- shared ----------------------------------------------------------------


def message(**fields: Any) -> dict:
    """A chat message: ``schema`` and every field that is not empty, in the spec's order."""
    out: dict = {"schema": SCHEMA}
    for name, value in fields.items():
        if value or (name == "mark" and value is not None):
            out[name] = value
    return out


def _line(text: Any) -> str:
    """``text`` on one line: its whitespace runs, newlines included, as single spaces."""
    return " ".join(str(text or "").split())


def _headline(text: Any) -> str:
    return _presenter._clip(_line(_presenter._plain(str(text or ""))), _presenter.HEADLINE_MAX)


def _button_text(text: Any) -> str:
    """``text`` without its Unicode format characters (category Cf: zero-width marks,
    bidirectional controls, the tag block), as ``chatmsg.ButtonText``. A button shows what
    a click sends, and the validator refuses a label or reply that holds one."""
    return "".join(c for c in str(text or "") if unicodedata.category(c) != FORMAT_CATEGORY)


#: A run of spaces or tabs, which a removed format character can leave doubled.
_HORIZONTAL_RUN = re.compile(r"[ \t]{2,}")


def _choice(label: str, reply: str = "", primary: bool = False, next_step: bool = False) -> dict | None:
    """One choice, or None when it cannot be one: empty, too long to reply, or a command word.

    ``next_step`` marks it ``next``: a finished answer's optional follow-up, which a typed
    reply never answers.
    """
    text = _presenter._clip(_line(_button_text(label)), _presenter.BUTTON_TEXT_MAX)
    if not text:
        return None
    # The label's whitespace is collapsed (_line), so the reply's is too, line by line:
    # a format character removed from between two spaces leaves them doubled in both,
    # and the reply must still contain the label.
    reply = _HORIZONTAL_RUN.sub(" ", _button_text(reply))
    if reply and ((text not in reply and not FIXED_OPTION_REPLY.fullmatch(reply)) or len(reply) > REPLY_MAX):
        return None
    if command_word(text) or (reply and command_word(reply)):
        return None
    choice: dict = {"text": text}
    if reply and reply != text:
        choice["reply"] = reply
    if primary:
        choice["primary"] = True
    if next_step:
        choice["next"] = True
    return choice


def _label_ignorable(c: str) -> bool:
    """Whether the validator drops ``c`` from a label before reading it (``LABEL_IGNORABLE_RANGES``)."""
    i = bisect.bisect_right(LABEL_IGNORABLE_STARTS, ord(c)) - 1
    return i >= 0 and ord(c) <= LABEL_IGNORABLE_RANGES[i][1]


def _label_misnames_host(label: str, url: str) -> bool:
    """Whether ``label`` carries a URL whose host is not ``url``'s, which the validator refuses.

    Reads no more loosely than the validator: a claim that does not parse, has no
    host or carries userinfo misnames, so a link kept here is never the one that
    drops the message.
    """
    rendered = "".join(c for c in label if c not in LABEL_MARKS and not _label_ignorable(c))
    if BIDI_REORDERS.intersection(label):
        return True
    lowered = rendered.lower()
    if (HANGUL_FILLERS | BIDI_MARKS).intersection(label) and ("http" in lowered or "ptth" in lowered or "//" in lowered):
        return True
    claims = LABEL_URL.findall(rendered)
    if not claims:
        return False
    try:
        dest = (urlsplit(url).hostname or "").lower()
        for claim in claims:
            parts = urlsplit(claim.rstrip(LABEL_HOST_TRAILING))
            if parts.username is not None or not parts.hostname or parts.hostname.lower() != dest:
                return True
    except ValueError:
        return True
    return not dest


def _links(pairs: Iterable[Any], primary_first: bool = False) -> list[dict]:
    """``(label, url)`` pairs as links, refused urls dropped as today drops them, the first maybe primary.

    A link whose label names another host is dropped too: the spec refuses the
    whole message for it, where today draws the button.
    """
    out = []
    # The check reads the label as sent, clipped, since that is what the validator reads.
    sent = ((_presenter._clip(_line(_button_text(label)), _presenter.BUTTON_TEXT_MAX), url) for label, url in _presenter._link_pairs(pairs))
    kept = [(text, url) for text, url in sent if not _label_misnames_host(text, url)]
    for text, url in kept[:LINKS_MAX]:
        link: dict = {"text": text, "url": url}
        if primary_first and not out:
            link["primary"] = True
        out.append(link)
    return out


def ask_kind(text: str | None) -> str:
    """The ``mark.ask`` token for an ask, by ``slack_presenter.arrival_reaction``'s rules."""
    return ASK_BY_REACTION[_presenter.arrival_reaction(text)]


def alert_update(session_id: str) -> str:
    """The ``update`` key of the alert an event session posted ("" for none), which its triage edits."""
    return _notify.alert_update_key(session_id)


def mark(ask: str = "", settle: str = "") -> dict:
    """A whole ``mark`` state: ``{}`` takes the ask's reaction off and settles nothing."""
    out: dict = {}
    if ask and TOKEN.fullmatch(ask):
        out["ask"] = ask
    if settle in (SETTLE_DONE, SETTLE_BLOCKED, SETTLE_FAILED):
        out["settle"] = settle
    return out


# --- the plan --------------------------------------------------------------


def _open_row(row: Any) -> bool:
    """Whether a row can still move: running, waiting, or failed and not archived (``slack_ux_status._open``)."""
    if row.status in (_status.TASK_RUNNING, _status.TASK_PENDING):
        return True
    return row.status == _status.TASK_ERROR and not getattr(row, "archived", False)


def _plan_rows(rows: Sequence[Any]) -> list[Any]:
    """The newest ``ROWS_MAX`` rows, the oldest settled ones dropped first, as ``slack_ux_status._prune``
    drops them, so the window cuts no card that can still move while a settled one stays."""
    rows = list(rows)
    extra = len(rows) - _status.ROWS_MAX
    if extra > 0:
        settled = {id(row) for row in [row for row in rows if not _open_row(row)][:extra]}
        rows = [row for row in rows if id(row) not in settled]
    return rows[-_status.ROWS_MAX:]


def _item(row: Any, several: bool) -> dict:
    status = row.status if row.status in _status.TASK_STATUSES else _status.TASK_RUNNING
    notes = _status._notes(getattr(row, "lines", ()) or ())
    count = getattr(row, "steps", None)
    item: dict = {
        "id": str(row.task_id)[:PLAN_ID_MAX],
        "title": _status.row_title(row, several),
        "status": status,
    }
    # Each step one line, as the spec holds it; today's rich text shows a note's newlines as breaks.
    steps = [_line(step) for step in notes[-_status.STEPS_MAX:]]
    if steps:
        item["steps"] = steps
    step_count = int(count) if count is not None else len(notes)
    if step_count > 0:
        item["stepCount"] = step_count
    # The note rides beside the title only where the title shows it: a running
    # or failed row's. A complete row shows its result, a pending one "waiting on you".
    note = _presenter._clip(_line(getattr(row, "note", "")), NOTE_MAX)
    if note and status in NOTE_STATUSES:
        item["note"] = note
    result = _presenter._clip(_line(getattr(row, "result", "")), PLAN_RESULT_MAX) if status == _status.TASK_COMPLETE else ""
    if result:
        item["result"] = result
    return item


def plan_message(title: str | None, rows: Sequence[Any]) -> dict:
    """The thread's plan: :func:`slack_status.plan_blocks`'s rows, each title composed by ``row_title``.

    ``rows`` are the objects ``plan_blocks`` takes; past ``ROWS_MAX`` the oldest
    are dropped, and each keeps its last ``STEPS_MAX`` notes as plain steps.
    """
    rows = _plan_rows(rows)
    several = len(rows) > 1
    return message(plan={"title": _status.plan_title(title, rows), "items": [_item(r, several) for r in rows]})


def plan_mark(ask: str, rows: Sequence[Any]) -> dict | None:
    """The ask's reaction state the plan's rows leave, by ``slack_ux_reactions``' settle rules.

    A row waiting on the user pauses the ask (⏸️ beside its kind); one running
    keeps the kind alone; once every row has settled the kind comes off, with
    ``failed`` if a card gave up (an archived one is not a failure) and ``done``
    otherwise. None for no rows. ``ask`` is the kind the conversation's route
    recorded, "" when none was; with none, a running plan sends no mark rather
    than one that would take a kind off that another sender set.
    """
    rows = list(rows)
    if not rows:
        return None
    statuses = {row.status for row in rows}
    if _status.TASK_PENDING in statuses:
        return mark(ask, SETTLE_BLOCKED)
    if _status.TASK_RUNNING in statuses:
        return mark(ask) if ask else None
    failed = any(row.status == _status.TASK_ERROR and not getattr(row, "archived", False) for row in rows)
    return mark(settle=SETTLE_FAILED if failed else SETTLE_DONE)


def plan_text(title: str | None, rows: Sequence[Any]) -> str:
    """:func:`slack_status.plan_text` unescaped: the gateway escapes a fallback itself.

    A plan of one card whose row has nothing to say yet is titled by that
    card, and its one row line would repeat the title under it; the row
    line, which carries the status marker, is drawn alone then.
    """
    rows = _plan_rows(rows)
    several = len(rows) > 1
    head = _status.plan_title(title, rows)
    lines = [f"{_status.ROW_MARKERS.get(r.status, _status.STEP_OPEN)} {_status.row_title(r, several)}" for r in rows]
    if not (len(rows) == 1 and _status.row_title(rows[0], several) == head):
        lines.insert(0, head)
    return "\n".join(lines)


# --- answers and reports ---------------------------------------------------


def _offer_choice(label: str, primary: bool) -> dict | None:
    """One option of an answer's offer as a choice, or None when it cannot be one: as
    :func:`_choice`, and also when its label reads as a fixed option reply."""
    choice = _choice(label, primary=primary)
    if choice and FIXED_OPTION_REPLY.fullmatch(choice["text"]):
        return None
    return choice


def answer_message(markdown: str) -> dict | None:
    """An answer laid out: its first sentence as the headline, the rest as the detail.

    ``slack_presenter.split_answer``'s rules. A rest longer than a detail holds
    goes under "why" instead. None when today posts it plain: no headline (an
    answer that opens on a code fence) or a rest past :data:`FOLD_TEXT_MAX`.

    An answer that ends by asking which of its options to take
    (``slack_moments.answer_choices``) offers them as choices instead: the
    detail is its opening paragraph, each option's shown line and the question,
    and the rest goes under "why". A choice the gateway would read as a command,
    or a detail past :data:`DETAIL_MAX`, keeps the layout above.

    An answer is laid out without any step-shaped line at its end
    (``slack_moments.visible_text``), since the line is plumbing no surface shows.
    The step it declares (``slack_moments.next_step``) is its one choice, unless
    the answer offers options, which win, or the gateway would read the step as a
    command, which makes it no choice. A step that can be no button for its
    length or a bracket (``slack_moments.refused_step``) is said in words at the
    end of the rest instead (:data:`REFUSED_STEP_LEAD`), so the offer is not lost
    with its line; a command word is not, since saying it would invite the typed
    command its button was refused to prevent.

    The confirm marker the gateway will take from the posted text, ``[confirm: <summary>]``,
    comes off first (``slack_moments.posted_offer``, the finder the gateway's rule shares):
    the gateway draws its Confirm control, so the layout shows no line and makes no choice
    of it, and a step line just above or below it is still the answer's step. A marker the
    gateway won't take stays, as prose.

    A step that reads as a fixed option reply (:data:`FIXED_OPTION_REPLY`) is no
    button either, as in the Go port (``a2a/lib/chatanswer``): a click on it would
    arrive as a click on an incident option, and an answer is no triage of an
    alert, so it has no such option. It is said in words, as a step too long for a
    button is. An offer with such a label keeps the plain layout, as for a command.
    """
    markdown = _moments.without_posted_offer(markdown)
    step = _moments.next_step(markdown)[1]
    refused = _moments.refused_step(markdown)
    markdown = _moments.visible_text(markdown)
    headline, body = _presenter.split_answer(markdown)
    if not headline:
        return None
    text = "\n\n".join(body).strip()
    if len(text) > FOLD_TEXT_MAX:
        return None
    offered = _moments.answer_choices(text)
    if offered is not None:
        shown, folded, question, options = offered
        choices = [_offer_choice(label, primary) for label, primary in options]
        detail = "\n\n".join(part for part in (shown, question) if part)
        if all(choices) and len(detail) <= DETAIL_MAX:
            fold = {"title": FOLD_TITLE_DEFAULT, "text": folded} if folded else None
            return message(headline=headline, detail=detail, fold=fold, choices=choices)
    choice = _choice(step, next_step=True) if step else None
    if choice and FIXED_OPTION_REPLY.fullmatch(choice["text"]):
        choice, refused = None, choice["text"]
    choices = [choice] if choice else None
    refused = _line(_button_text(refused))
    if refused and not command_word(refused):
        text = f"{text}\n\n{REFUSED_STEP_LEAD}{refused}".strip()
        if len(text) > FOLD_TEXT_MAX:
            return None
    if len(text) > DETAIL_MAX:
        return message(headline=headline, fold={"title": FOLD_TITLE_DEFAULT, "text": text}, choices=choices)
    return message(headline=headline, detail=text, choices=choices)


def _row(row: Any) -> dict:
    severity, text = _presenter._row_parts(row)
    text = _presenter._clip(_line(text), _presenter.ROW_TEXT_MAX)
    out: dict = {}
    if severity and not TOKEN.fullmatch(severity):
        # Not a token the spec takes: kept as the text's lead, as the fallback shows it.
        text, severity = _presenter._clip(_presenter.severity_row(severity, text), _presenter.ROW_TEXT_MAX), ""
    if not text:
        # A severity alone, which today shows as its tag: the spec needs a row's text.
        text, severity = _presenter._clip(f"{_presenter.BACKTICK}{severity}{_presenter.BACKTICK}", _presenter.ROW_TEXT_MAX), ""
    out["text"] = text
    if severity:
        out["severity"] = severity
    detail = _presenter._clip(_line(_presenter._row_detail(row)), _presenter.ROW_TEXT_MAX)
    if detail:
        out["detail"] = detail
    return out


def _fold_line(row: Any) -> str:
    """A row as a fold's markdown: its severity as inline code ahead of its text, its detail on the next line."""
    severity, text = _presenter._row_parts(row)
    line = _presenter.severity_row(severity, text.strip()) if severity else text.strip()
    detail = _presenter._row_detail(row).strip()
    return f"{line}\n{detail}" if detail else line


def _usable(choices: Iterable[Any]) -> tuple[list[str], list[str]]:
    """``(labels that can be buttons, labels left for the detail)``, each clipped to a label."""
    kept, left = [], []
    for label in _presenter._choice_labels(choices):
        (left if _choice(label) is None else kept).append(label)
    return kept, left


def report_message(
    headline: str,
    note: str = "",
    rows: Sequence[Any] = (),
    choices: Iterable[Any] = (),
    links: Iterable[Any] = (),
    detail: str = "",
    after_rows: str = "",
    fold_title: str = "",
    fold_rows: Sequence[Any] = (),
    replies: Mapping[str, str] | None = None,
) -> dict:
    """:func:`slack_presenter.blocks_report`'s report: the first choice primary, links after.

    ``after`` keeps its first :data:`AFTER_MAX` lines. A choice the
    gateway would read as a command is left out of the buttons and named in
    ``detail``, as a needs-you question keeps an option it cannot offer.
    ``fold_rows`` go under ``fold_title`` as the fold's text, a row each
    (its severity as inline code, its detail on the line under it).
    ``replies`` gives a choice, by its label, the longer turn its click posts;
    a reply :func:`_choice` refuses leaves the choice's label as its turn.
    """
    # Keyed as `kept` spells the labels, by the same function, so a lookup by a kept label finds its reply.
    replies = {spelled: reply for label, reply in (replies or {}).items() for spelled in _presenter._choice_labels([label])}
    shown = _presenter._shown(rows)[:ROWS_MAX]
    kept, left = _usable(choices)
    detail_line = _presenter._clip(_line(_presenter._plain(detail or "")), _presenter.ROW_TEXT_MAX)
    if left:
        detail_line = "\n".join(part for part in (detail_line, *left) if part)
    after = [_presenter._clip(_line(line), _presenter.ROW_TEXT_MAX) for line in _presenter._after_lines(after_rows)]
    folded = [_fold_line(row) for row in _presenter._shown(fold_rows)]
    fold = None
    if folded:
        fold = {
            "title": _presenter._clip(_line(fold_title), FOLD_TITLE_MAX) or FOLD_TITLE_DEFAULT,
            "text": _presenter._clip("\n".join(folded), FOLD_TEXT_MAX),
        }
    return message(
        headline=_headline(headline),
        note=_presenter._clip(_line(_presenter._plain(note or "")), NOTE_MAX),
        detail=detail_line,
        rows=[_row(row) for row in shown],
        after=after[:AFTER_MAX],
        fold=fold,
        choices=[
            _choice(label, reply=replies.get(label, ""), primary=not i) or _choice(label, primary=not i)
            for i, label in enumerate(kept[:CHOICES_MAX])
        ],
        links=_links(links),
    )


# --- the moments -----------------------------------------------------------


def _pr_layout(url: str) -> tuple[str, str, str, str, str]:
    """The layout :func:`slack_moments.pr_opened` picks for ``url`` (:func:`slack_moments.pr_layout`)."""
    return _moments.pr_layout(url)


def _evidence(url: str, number: str, line: str) -> str:
    """The worker's line with the url shortened to "PR #n" ("MR !n"), as :func:`slack_moments.pr_opened` shows it."""
    _, ref_format, lead, _, _ = _pr_layout(url)
    ref = _moments.PR_REF_URL.format(url=re.escape(url), tail=_moments.PR_URL_TAIL)
    span = re.compile(_moments.PR_REF_SPAN.format(lead=lead.format(number=number), ref=ref), re.IGNORECASE)
    shortened = span.sub(lambda m: ref_format.format(number=number) + _moments._ref_markup(m), line)
    if _moments.MR_URL.match(url):
        shortened = _moments.A_BEFORE_MR.sub(r"\1n", shortened)
    return _presenter._clip(_line(shortened), _moments.EVIDENCE_MAX)


def pr_message(url: str, repo: str, number: str, line: str, state: str = "", draft: bool = False) -> dict:
    """:func:`slack_moments.pr_opened`'s card: the headline, the worker's line, Open PR (Open MR) primary."""
    _, _, _, open_label, files_path = _pr_layout(url)
    return message(
        headline=_moments.pr_headline(url, repo, number, state=state, draft=draft),
        note=_evidence(url, number, line),
        tone=TONE_SUCCESS,
        links=_links([(open_label, url), (_moments.FILES_CHANGED, url + files_path)], primary_first=True),
    )


def pr_text(url: str, repo: str, number: str, line: str, state: str = "", draft: bool = False) -> str:
    """The PR card's fallback: the headline, the worker's line, the url."""
    headline = _moments.pr_headline(url, repo, number, state=state, draft=draft)
    return "\n".join(part for part in (headline, line.strip(), url) if part)


def needs_you_message(reason: str, card: str = "", buttons: bool = True) -> dict | None:
    """:func:`slack_moments.needs_you`'s question, or None for an empty reason.

    The options become choices whose reply names ``card``; one the gateway
    would read as a command keeps every option in ``detail``, as today keeps
    them there when they cannot all be buttons.
    """
    headline, rest, options = _moments._question(reason, buttons)
    choices = [_needs_you_choice(option, card) for option in options]
    if any(choice is None for choice in choices):
        headline, rest, options = _moments._question(reason, False)
        choices = []
    if not headline:
        return None
    title = _presenter._clip(_line(_moments._headline_text(headline)), _presenter.HEADLINE_MAX)
    return message(headline=title, detail=_moments._detail(rest), tone=TONE_ATTENTION, choices=choices)


def _needs_you_choice(option: str, card: str) -> dict | None:
    """An option as a choice: its label as the button shows it, the reply built from that label."""
    label = _presenter._clip(_line(option), _presenter.BUTTON_TEXT_MAX)
    return _choice(label, NEEDS_YOU_REPLY.format(label=label, card=card) if card else "")


def needs_you_settled(chat: Mapping[str, Any]) -> dict:
    """The question once its card has moved on: the same message with no choices."""
    return {name: value for name, value in chat.items() if name != "choices"}


def failure_message(reply: str, offer: bool, label: str = "") -> dict | None:
    """A failure wake's reply: its first sentence as the headline, the rest as detail, an offer with ``offer``.

    ``offer`` is whether the reply gets its button: ``slack_ux_failure.present``
    found the closing yes/no question, or the reply declared its next step,
    which ``label`` then is (``reply`` without the step's line); with no
    ``label`` the button reads Try again. None when the rest is past
    :data:`DETAIL_MAX`, or there is no headline, and the reply posts as text.
    """
    headline, body = _presenter.split_answer(reply)
    detail = "\n\n".join(body).strip()
    if not headline or len(detail) > DETAIL_MAX:
        return None
    choice = _choice(label or OFFER_LABEL, next_step=bool(label)) if offer else None
    return message(headline=headline, detail=detail, choices=[choice] if choice else None)


def _triage_label(label: Any) -> str:
    """An incident choice's label: the option's title on one line, without the recommended suffix, clipped."""
    return _presenter._clip(_line(str(label).removesuffix(RECOMMENDED_SUFFIX)), _presenter.BUTTON_TEXT_MAX)


def triage_message(triage: Mapping[str, Any], fold_text: str) -> dict | None:
    """``slack_ux_incident.parse_triage``'s result as the alert's edit, or None when it cannot fold.

    Each label is the option's title, the recommended one primary rather than suffixed. The title is
    display only: a click sends the choice's reply, one of the fixed option replies ("apply Option B",
    or "apply" for the single fix), and a choice whose reply is any other text makes no message. A
    ``detail`` (a drift alert's what, who and when, ``slack_ux_incident.drift_triage``) sits under
    the headline.
    """
    if len(fold_text) > FOLD_TEXT_MAX:
        return None
    choices = []
    for label, reply, recommended in triage["choices"]:
        if not FIXED_OPTION_REPLY.fullmatch(str(reply)):
            return None
        choice = _choice(_triage_label(label), str(reply), primary=bool(recommended))
        if choice is None:
            return None
        choices.append(choice)
    if sum(1 for choice in choices if choice.get("primary")) > 1 or len(choices) > CHOICES_MAX:
        return None
    return message(
        headline=_headline(triage["headline"]),
        detail=str(triage.get("detail") or "")[:DETAIL_MAX],
        fold={"title": str(triage.get("fold_title") or FOLD_TITLE_DEFAULT)[:FOLD_TITLE_MAX], "text": fold_text},
        choices=choices,
        links=_links([(TRIAGE_LINK_LABEL.format(label=label), url) for label, url in triage.get("links") or ()]),
    )


def _triage_button_text(label: Any) -> str:
    """An incident choice's label as its button shows it: ``_triage_label`` without its Unicode
    format characters, on one line, clipped (the text that ``_choice`` gives the button)."""
    return _presenter._clip(_line(_button_text(_triage_label(label))), _presenter.BUTTON_TEXT_MAX)


def triage_text(triage: Mapping[str, Any], report: str) -> str:
    """The alert edit's fallback: the headline, the detail, each option by its button's text
    with the reply that asks for it, then the report. The headline and the detail are read
    without their Unicode format characters (``_button_text``) and are on one line each; a
    line that is empty then is left out."""
    offers = [TRIAGE_OFFER.format(label=_triage_button_text(label), reply=reply) for label, reply, _rec in triage["choices"]]
    lines = [_headline(_button_text(triage["headline"])), _line(_button_text(triage.get("detail")))]
    head = "\n".join([*(line for line in lines if line), *offers])
    return f"{head}\n\n{report}"
