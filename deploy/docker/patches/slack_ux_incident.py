"""Turn an incident alert into its triage when the report lands.

Installed into the image at ``/opt/hermes/gateway/slack_ux_incident.py``.
``apply_slack_ux_incident.py`` makes the kanban notifier hand the terminal
send the adapter :func:`adapter_for` returns. With ``KAGE_SLACK_UX`` off, or
for anything but an incident report bound for its own alert's thread on
Slack, that is the adapter it was handed: the notifier's own, so the delivery
is upstream's, or with the flag on ``slack_ux_answer``'s, which folds a
finished card's answer.

Upstream, and why it changes
----------------------------
The event watcher posts the alert ("🚨 ... Digging down to the root cause")
and the triage card's report arrives as a reply under it, so the channel
keeps showing the alert while the diagnosis sits in the thread. With the flag
on, the report replaces the alert in place instead: the alert message is
edited into the report's "What's wrong" sentence, one button per option, the
links on the report's 🔗 line as link buttons, and the report, up to its
first divider, in a collapsed fold, rendered by the Slack plugin's own ``block_kit.render_blocks``,
the renderer the threaded reply goes through when the adapter sends rich
blocks. A declared next step (the report's last ``[next: ...]`` line,
``slack_moments.visible_text``) is left out of all of it: the options are the
alert's buttons. The message's ``text`` is the headline, the choices and then the
whole report, because the adapter reads a thread back from ``text`` and
top-level blocks, never a fold's. That holds on a cold read of the thread
only: a session already open on it fetches at most the newer replies, which
skips the edited alert, and a typed ``apply`` there finds the report through
the ``incidents`` row below.

A button's text is the option's title, with `` (recommended)`` after the
recommended one's (the single-fix shape has none); its value is the reply the
report's call to action asks for, ``apply Option B`` (``apply`` for the
single-fix shape), and that is what ``slack_ux_clicks`` sends as the
clicker's message in the thread. The title is display only: it is never
part of what a click sends. When the report's ``To
authorize:`` bullet states that the recommended or single fix's Pull Request is
already being opened automatically (``INCIDENT_TRIAGE_OPEN_PULL_REQUEST=true``), :func:`parse_triage` strips that recommended or single choice from
``choices`` so Slack renders buttons only for non-recommended alternatives (or
no choice buttons when there is only one proposed fix). Typing ``apply`` still works:
the ``incidents`` row the notifier stores after the send is keyed to the same
thread, and the report text is untouched, only laid out.

The event watcher's crashloop alert, posted to a Slack thread with the flag
on, also records the thread's session title on its routing row, read back by
:func:`alert_title`. A drift alert records one too ("checkout-gateway HPA
drift in seeded-b") and marks the row as drift (:func:`is_drift_alert`), and its
triage is laid out by :func:`drift_triage`: the rest of the "What's wrong"
paragraph, which says what changed, who changed it and when, goes on a line
under the headline, no button carries the `` (recommended)`` suffix, the
primary style alone marking the recommended one, and the fold, which still
holds the report, is titled "diff", since the drift report's "Why" opens on a
diff of the changed field.
Any other alert records neither.

Only the first report in a thread takes the alert. ``POST /v1/incidents``
keeps the notifier's first report per thread (it takes over only a row that
names no source), and a second one edited over it would
show options the stored row does not have and erase the first from Slack; a
thread that already has a row gets the reply upstream posts. That row is a
best-effort write after the send, so this process also remembers the alerts
it edited and never edits one twice; only a failed write followed by a
gateway restart leaves a thread open to a second edit. A report with no
"What's wrong" sentence, an option named but not parsed, an
:func:`_indented_fence` line outside a code fence from its "What to do"
heading on, two results from the two fence rules (:func:`parse_triage`), a fold
``block_kit`` cannot render or that would hold a block outside
``FOLD_CHILD_TYPES``, or any failure to edit, also falls back to that reply,
and a refused fold logs why. The fold stops at the report's first divider
outside a code fence, by ``block_kit``'s fence rule, so a closing ``---``
and a note after it do not refuse it; the message ``text`` still carries them.
Lists are not modelled: under a list item ``block_kit`` reads an indented
fence or divider as list content, so such a report can fall back to the
threaded reply or fold where Slack draws no divider.

Where the gateway holds the platform, the report reaches the alert's thread through the
kanban notifier's chat.notify stand-in (``kanban_chat_notify``), and the edit
is a ``kube-agents.chat/v1`` message (:func:`chat_triage`) sent with the
``update`` key the event watcher's alert post carries, one per alert
(``chat_notify.alert_update_key`` of the alert's event session, found by its
thread as :func:`alert_title` finds it), so the gateway edits the alert in place. The
fold is the report's markdown up to the same divider, laid out by the
renderer. Each button is the option's title, the recommended one primary, and
its reply is the same fixed text: "apply Option B" (or "apply" for the single
fix), which asks for what the report's call to action asks for and holds no
word of the title.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections import OrderedDict
from contextlib import closing
from importlib import util as importlib_util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)

try:
    import slack_presenter as _presenter
except ImportError:  # the scripts directory is not on PYTHONPATH
    _presenter = None
try:
    import slack_moments as _moments
except ImportError:  # the scripts directory is not on PYTHONPATH
    _moments = None
try:
    import chat_message as _chat
except ImportError:  # the scripts directory is not on PYTHONPATH, or predates it
    _chat = None

#: The Slack plugin's markdown renderer, beside this module's ``gateway/``
#: directory. It imports only ``re`` and ``typing``, so it loads by path.
BLOCK_KIT = Path(__file__).resolve().parents[1] / "plugins" / "platforms" / "slack" / "block_kit.py"

SLACK = "slack"
COMPLETED = "completed"

#: The routing database the event watcher writes, read here as
#: ``kanban_event_routing`` reads it: read-only, through a URI.
DB_PATH_ENV = "SESSION_KV_DB_PATH"
DEFAULT_DB_PATH = "/var/lib/kube-agents/session/session_kv.db"
DB_TIMEOUT_SECONDS = 2.0
#: Event sessions, as ``session_kv_server`` names them. Cron reports register
#: threads too, under other ids, and must never be edited.
ALERT_SESSION_LIKE = "k8s-evt-%"

ACTION_PREFIX = "kage_incident"
FOLD_TITLE_OPTIONS = "why · what each option does"
FOLD_TITLE_SINGLE = "why · what the fix does"
#: A drift triage's fold: the report, whose "Why" opens on a diff of the changed field.
FOLD_TITLE_DRIFT = "diff"
OPTION_LABEL = "{title}"
SINGLE_LABEL = "{title}"
RECOMMENDED_SUFFIX = " (recommended)"
#: What a click sends: the report's call to action, naming the option and nothing else. The
#: option's title is display only and is never part of it.
OPTION_REPLY = "apply Option {letter}"
SINGLE_REPLY = "apply"
#: What the fallback text offers to type: the reply, then the option's title.
OFFER = "{reply}: {title}"
#: Where ``session_kv_server._record_alert_title`` puts the thread's session title.
ALERT_TITLE_KEY = "title"
#: Where it marks a drift alert (``session_kv_server.ALERT_KIND_KEY`` / ``ALERT_KIND_DRIFT``).
ALERT_KIND_KEY = "alert_kind"
ALERT_KIND_DRIFT = "drift"
LINK_LABEL = "{label} ↗"
PRIMARY = "primary"
#: A report longer than this keeps the threaded reply; triage reports are a
#: few hundred words, Slack's limit on a container's content is not published,
#: and the message ``text``, which carries the report too, stays far inside
#: Slack's 40,000 characters.
FOLD_TEXT_MAX = 12000
#: The block types Slack has been seen to keep inside a collapsible
#: ``container`` (read back from ``conversations.replies`` on a live alert).
#: The plugin also renders ``table`` and ``divider``; a fold holding one keeps
#: the threaded reply until a live run shows Slack accepts it there.
FOLD_CHILD_TYPES = frozenset({"header", "section", "rich_text"})
#: A line the plugin renders as a ``divider`` (its ``_HR_RE``); the fold ends before the first.
DIVIDER = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
#: A line the plugin opens a code fence on (its ``_FENCE_RE``): any indent, a code span's
#: backticks included. Not the presenter's CommonMark rule, so the cut falls where the plugin
#: renders the divider.
BLOCK_KIT_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")

HEADING = re.compile(r"^ {0,3}#{1,6} +(.+?)[ #]*$")
WHATS_WRONG = re.compile(r"what(?:['’]s| is) wrong", re.IGNORECASE)
WHAT_TO_DO = re.compile(r"what to do", re.IGNORECASE)
#: A parenthesised title, one level of nested parentheses allowed: ``(Scale to 4 (from 2))``.
TITLE = r"\(((?:[^()\n]|\([^()\n]*\))+)\)"
#: An option bullet: ``- **Option A (<title>):** ...``.
OPTION_LINE = re.compile(r"^\s*[-*]\s+[*_]*Option ([A-Z])\s*" + TITLE)
#: The single-fix bullet: ``- **Proposed fix (<title>):** ...``.
PROPOSED_FIX_LINE = re.compile(r"^\s*[-*]\s+[*_]*Proposed fix\s*" + TITLE)
#: The report's links line, 🔗 first; links elsewhere in the prose stay in the fold only.
LINKS_LINE = re.compile(r"^[^\w\n]*🔗")
#: Any option the section names, parsed or not.
OPTION_NAMED = re.compile(r"\bOption ([A-Z])\b")
#: A proposed fix the section names in any shape: bullet, numbered, bold label, heading, any case.
PROPOSED_FIX_NAMED = re.compile(r"\bproposed fix\b", re.IGNORECASE)
#: The recommendation line, ``- ✅ **Recommended: Option B**``; only markup may precede the
#: word, so ``Not Recommended: Option A`` is not one. The emphasis may be ``_`` as well as ``*``
#: (``__Recommended: Option B__``), so the letter's boundary excludes ``_`` where ``\b`` would
#: count it as a letter, as ``OPENING_PULL_REQUEST`` does for its marker words.
RECOMMENDED = re.compile(r"^[^\w\n]*[*_]*Recommended[*_]*:?[*_\s]*Option ([A-Z])(?![^\W_])", re.MULTILINE)
#: A markdown link; the url may hold balanced parentheses, as a Logs Explorer query does.
MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^()\s]+(?:\([^()\s]*\)[^()\s]*)*)\)")
#: How many edited alerts this process remembers.
EDITED_MAX = 512
#: The open-PR ``To authorize`` clause from ``session_kv_server._triage_authorize_clauses(True)``,
#: matched on its fixed marker words ``is being opened automatically``
#: (``session_kv_server.TRIAGE_OPEN_PR_MARKER``; ``kanban_board_health`` and the bench case read the
#: same words). Keyed on the report text rather than ``os.environ`` so drift and controller-stall
#: reports on the same install keep their ``apply`` buttons, and a report delivered after the env
#: changes is read against the call to action it actually carries. Only the marker counts: a
#: restatement of the reply-wanted clause (``a Pull Request will be opened``, ``is being opened for
#: review``) keeps its buttons, because stripping them would leave a report that asks for ``apply``
#: with no button for it. The words may wrap onto continuation lines of the bullet. The label
#: and the marker words may carry ``*`` or ``_`` emphasis (``__To authorize__``,
#: ``_is being opened automatically_``), so the marker's boundaries exclude ``_`` where ``\b``
#: would count it as a letter; an indented continuation line may open with bold
#: (``  **is being opened automatically**``). The clause ends at an unordered list marker (``-``,
#: ``*``, ``+``) followed by whitespace, a thematic break (``---``, ``***``, ``___``, a trailing
#: ``\r`` allowed), a ``#`` line, a blank line, or an unindented line opening with ``-``, ``*``
#: or ``+`` at all: an unindented ``**Note:**`` paragraph under the bullet is not part of it.
OPENING_PULL_REQUEST = re.compile(
    r"^[^\w\n]*[*_]*To authorize[*_]*:?"
    r"(?:[^\n]|\n(?![-*+]|[ \t]*(?:[-*+][ \t]|#|(?P<hr>[-*_])(?:[ \t]*(?P=hr)){2,}[ \t\r]*$)|\s*$))*?"
    r"(?<![^\W_])is\s+being\s+opened\s+automatically(?![^\W_])",
    re.IGNORECASE | re.MULTILINE,
)

#: ``(chat_id, thread_id)`` of the alerts this process has edited, oldest first.
_edited: OrderedDict[tuple[str, str], None] = OrderedDict()


def _chat_ux_platforms() -> tuple:
    """The platforms whose alerts the triage edits (kanban_notifier.CHAT_UX_PLATFORMS): Slack,
    and Google Chat where the gateway serves it, where the edit is a chat message the gateway
    lays out. Slack alone on an image without the notifier module."""
    try:
        try:
            from gateway import kanban_notifier
        except ImportError:  # Unit tests import the patch modules flat.
            import kanban_notifier
        return tuple(kanban_notifier.CHAT_UX_PLATFORMS)
    except Exception:  # noqa: BLE001 - never fail a delivery on presentation
        return (SLACK,)


def enabled() -> bool:
    """Whether ``KAGE_SLACK_UX`` is on and the presenter is importable."""
    return _presenter is not None and _presenter.enabled()


def _next_fence(line: str, fence: str | None) -> str | None:
    """The presenter's fence rule, so the sections and the headline read fences alike."""
    return _presenter.next_fence(line, fence)


def _indented_fence(line: str) -> bool:
    """Whether :data:`BLOCK_KIT_FENCE` matches ``line`` and the presenter's ``FENCE`` does not:
    the blanks in front of the marker are four or more spaces, or hold a tab or another blank
    that is no space."""
    return bool(BLOCK_KIT_FENCE.match(line)) and not _presenter.FENCE.match(line)


def _part(heading: str, marked: list[tuple[str, bool]]) -> tuple[str, str, list[str], bool]:
    """One section of ``_parts``, from its lines and the mark of each: outside a code fence or not.

    The body is the lines without the blank lines at its two ends, the lead of its first line and
    the tail of its last. Its prose is the lines that the pass over the whole report marked as
    outside a code fence.
    """
    kept = [i for i, (line, _outside) in enumerate(marked) if line.strip()]
    if not kept:
        return heading, "", [""], False
    rows = marked[kept[0]:kept[-1] + 1]
    lines = "\n".join(line for line, _outside in rows).strip().split("\n")
    prose = [line for line, (_raw, outside) in zip(lines, rows) if outside]
    return heading, "\n".join(lines), prose, any(outside and _indented_fence(raw) for raw, outside in rows)


def _parts(report: str, plugin: bool = False) -> list[tuple[str, str, list[str], bool]]:
    """``(heading, body, prose, indented)`` for each markdown heading in ``report``, in order.

    ``prose`` holds the lines of ``body`` outside code fences, fence lines dropped. ``indented``
    says that one of them was an :func:`_indented_fence` line in the report, before the body
    lost the lead of its first line. With ``plugin``, a line is outside a code fence by
    :func:`_block_kit_fence`, read from the start of the report; the headings are the same.
    """
    out: list[tuple[str, str, list[str], bool]] = []
    heading, marked = None, []
    fence = drawn = None
    for line in report.split("\n"):
        was, fence = fence, _next_fence(line, fence)
        was_drawn, drawn = drawn, _block_kit_fence(line, drawn)
        match = None if (was or fence) else HEADING.match(line)
        if match:
            if heading is not None:
                out.append(_part(heading, marked))
            heading, marked = match.group(1).strip(), []
        elif heading is not None:
            outside = (was_drawn is None and drawn is None) if plugin else (was is None and fence is None)
            marked.append((line, outside))
    if heading is not None:
        out.append(_part(heading, marked))
    return out


def _sections(report: str) -> list[tuple[str, str]]:
    """``(heading, body)`` for each markdown heading in ``report``, in order."""
    return [(heading, body) for heading, body, _prose, _indented in _parts(report)]


def _section(sections: list[tuple[str, str]], name: re.Pattern) -> str:
    return next((body for heading, body in sections if name.search(heading)), "")


def _own_title(title: str) -> str:
    """``title`` without a trailing recommended suffix of its own.

    A click strips the suffix from any incident label, and could not tell a
    title's own from the one :func:`_option_choice` adds.
    """
    while title.endswith(RECOMMENDED_SUFFIX):
        title = title.removesuffix(RECOMMENDED_SUFFIX)
    return title


def _option_choice(letter: str, title: str, recommended: bool) -> tuple[str, str, bool]:
    """A lettered option's ``(label, reply, recommended)``; the title is clipped before the suffix, so it shows.

    The label alone carries the title (:func:`_own_title`); the reply names the option by its letter.
    """
    label = OPTION_LABEL.format(title=_own_title(title))
    if recommended:
        label = _presenter._clip(label, _presenter.BUTTON_TEXT_MAX - len(RECOMMENDED_SUFFIX)) + RECOMMENDED_SUFFIX
    return label, OPTION_REPLY.format(letter=letter), recommended


def parse_triage(report: str) -> dict | None:
    """The headline, choices and links of a triage report, or None if it has no option.

    ``a2a/lib/chatanswer/triage.go`` ports this function and :func:`chat_triage` to Go for the
    card of an alert run, with bounds of its own; a change of the form here goes there too.

    ``choices`` are ``(label, reply, recommended)`` triples in the report's order, and
    ``titles`` holds each choice's whole title, for display. None too when the lines read as
    prose by the presenter's fence rule and the lines read as prose by ``block_kit``'s
    (:func:`_block_kit_fence`) give two results: such a report keeps the threaded reply.
    """
    triage = _triage(_parts(report))
    if triage is not None and triage != _triage(_parts(report, plugin=True)):
        return None
    return triage


def _triage(parts: list[tuple[str, str, list[str], bool]]) -> dict | None:
    """:func:`parse_triage` for one reading of the report's lines (:func:`_parts`)."""
    sections = [(heading, body) for heading, body, _prose, _indented in parts]
    starts = [i for i, (heading, _body) in enumerate(sections) if WHAT_TO_DO.search(heading)]
    if len(starts) > 1:
        # Buttons from one section under a fold showing both would misstate the report.
        return None
    # "What to do" runs to the end of the report, so a stray `#` line cannot cut it short, and a
    # fenced block may quote the option shape, so only prose lines count. Each line is prose or
    # not as the pass over the whole report read it.
    lines = [line for _heading, _body, prose, _indented in parts[starts[0]:] for line in prose] if starts else [""]
    if starts and any(indented for _heading, _body, _prose, indented in parts[starts[0]:]):
        # A report with such a line keeps the threaded reply.
        return None
    what_to_do = "\n".join(lines)
    options: list[tuple[str, str]] = []
    recommended = RECOMMENDED.search(what_to_do)
    seen = set()
    for line in lines:
        option = OPTION_LINE.match(line)
        if option and option.group(1) not in seen:
            letter = option.group(1)
            seen.add(letter)
            options.append((letter, _presenter._plain(option.group(2))))
    choices = [_option_choice(letter, title, bool(recommended) and recommended.group(1) == letter)
               for letter, title in options]
    titles = [_own_title(title) for _letter, title in options]
    # Fenced lines and headings count here: neither may hide an option from the guard.
    named = "\n".join(f"{heading}\n{body}" for heading, body in sections[starts[0]:]) if starts else ""
    if not set(OPTION_NAMED.findall(named)) <= seen:
        # A button row missing an option the report offers would misstate it.
        return None
    if choices and PROPOSED_FIX_NAMED.search(named):
        # So would lettered buttons beside a "Proposed fix" bullet that has none.
        return None
    if not choices:
        # One button stands for one fix; a second fix named anywhere would be left out.
        fixes = [m for m in map(PROPOSED_FIX_LINE.match, lines) if m]
        if len(fixes) == 1 and len(PROPOSED_FIX_NAMED.findall(named)) == 1:
            title = _presenter._plain(fixes[0].group(1))
            choices.append((SINGLE_LABEL.format(title=title), SINGLE_REPLY, True))
            titles.append(title)
    if not choices:
        return None
    headline, _body = _presenter.split_answer(_section(sections, WHATS_WRONG))
    if not headline:
        return None
    fold_title = FOLD_TITLE_OPTIONS if len(choices) > 1 else FOLD_TITLE_SINGLE
    if OPENING_PULL_REQUEST.search(what_to_do):
        kept = [i for i, choice in enumerate(choices) if not choice[2]]
        choices, titles = [choices[i] for i in kept], [titles[i] for i in kept]
    return {
        "headline": headline,
        "choices": choices,
        "titles": titles,
        # A link the presenter would not make a button of is dropped, an overlong one included,
        # since a clipped url is a dead one; the fold still has it.
        "links": [
            (_presenter._plain(label), url) for line in lines if LINKS_LINE.match(line)
            for label, raw in MD_LINK.findall(line)
            for url in (raw.translate(_presenter.MRKDWN_URL_ESCAPES),)
            if _presenter._safe_link_url(url)
        ],
        "fold_title": fold_title,
    }


def _text(text: str, **style: bool) -> dict:
    element: dict = {"type": "text", "text": text}
    if style:
        element["style"] = style
    return element


_block_kit = None


def _load_block_kit() -> Any:
    global _block_kit
    if _block_kit is None:
        spec = importlib_util.spec_from_file_location("slack_ux_incident_block_kit", BLOCK_KIT)
        module = importlib_util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _block_kit = module
    return _block_kit


def _block_kit_fence(line: str, fence: str | None) -> str | None:
    """The fence open after ``line`` by ``render_blocks``' fence rule: any line starting with the opener closes it.

    List content is not modelled; see the module docstring.
    """
    if fence is None:
        match = BLOCK_KIT_FENCE.match(line)
        return match.group(1) if match else None
    return None if line.lstrip().startswith(fence) else fence


def _before_divider(report: str) -> str:
    """``report`` up to its first :data:`DIVIDER` line outside a code fence the plugin reads."""
    lines, fence = report.split("\n"), None
    for i, line in enumerate(lines):
        was, fence = fence, _block_kit_fence(line, fence)
        if was is None and fence is None and DIVIDER.match(line):
            return "\n".join(lines[:i]).rstrip()
    return report


def _refuse_fold(reason: str) -> None:
    logger.info("slack_ux_incident: keeping the threaded reply, the fold is refused: %s", reason)


def render_fold(report: str, mrkdwn_fn: Any = None) -> list[dict] | None:
    """``report`` up to its first divider, as the blocks the adapter's own send would render.

    None, with the reason logged, if it cannot be folded.
    """
    shown = _before_divider(report)
    if shown != report and parse_triage(shown) != parse_triage(report):
        # The buttons would offer what the fold no longer shows.
        return _refuse_fold("a divider comes before the headline, an option or a link")
    block_kit = _load_block_kit()
    blocks = block_kit.sanitize_blocks(block_kit.render_blocks(shown, mrkdwn_fn=mrkdwn_fn))
    if not blocks:
        return _refuse_fold("the Slack plugin rendered no blocks")
    outside = sorted({str(block.get("type")) for block in blocks} - FOLD_CHILD_TYPES)
    if outside:
        return _refuse_fold("block types outside FOLD_CHILD_TYPES: " + ", ".join(outside))
    return blocks


def drift_triage(triage: dict, report: str) -> dict:
    """``triage`` laid out as a drift alert's: what changed, who and when under the headline.

    The detail is the rest of the report's "What's wrong" paragraph, as plain
    text. The recommended choice keeps its primary style and loses its
    `` (recommended)`` suffix, so each button reads as the choice it is. The
    fold is titled :data:`FOLD_TITLE_DRIFT`; it still holds the report, whose
    "Why" opens on a diff of the field that changed.
    """
    _headline, body = _presenter.split_answer(_section(_sections(report), WHATS_WRONG))
    prose = []
    for line in (body[0].split("\n") if body else []):
        # A list, a fence or a heading under the sentence ends the detail, by the presenter's own rules.
        if _presenter.LIST_MARKER.match(line) or _presenter.HEADING.match(line) or _presenter._opens_fence(line):
            break
        prose.append(line)
    detail = _presenter._plain(" ".join(" ".join(prose).split())).strip()
    return {
        **triage,
        "fold_title": FOLD_TITLE_DRIFT,
        "detail": _presenter._clip(detail, _presenter.ROW_TEXT_MAX) if detail else "",
        # Rebuilt from the whole title: the recommended label was clipped short to fit the suffix.
        "choices": [(_presenter._clip(title, _presenter.BUTTON_TEXT_MAX), reply, recommended)
                    for (_label, reply, recommended), title in zip(triage["choices"], triage["titles"])],
    }


def blocks_triage(triage: dict, fold_blocks: list[dict]) -> list[dict]:
    """Headline, any detail line, option and link buttons, and ``fold_blocks`` folded, as Block Kit."""
    buttons = []
    for i, (label, reply, recommended) in enumerate(triage["choices"]):
        button = _presenter._button(label, f"{ACTION_PREFIX}.{_presenter.CHOICE_ACTION}.{i}", value=reply)
        if recommended:
            button["style"] = PRIMARY
        buttons.append(button)
    for i, (label, url) in enumerate(triage["links"]):
        buttons.append(
            _presenter._button(LINK_LABEL.format(label=label), f"{ACTION_PREFIX}.{_presenter.LINK_ACTION}.{i}", url=url)
        )
    headline = {
        "type": "rich_text",
        "elements": [{"type": "rich_text_section", "elements": [_text(triage["headline"], bold=True)]}],
    }
    if triage.get("detail"):
        headline["elements"].append({"type": "rich_text_section", "elements": [_text(triage["detail"])]})
    fold = {
        "type": "container",
        "title": {"type": "plain_text", "text": triage["fold_title"]},
        "is_collapsible": True,
        "default_collapsed": True,
        "child_blocks": fold_blocks,
    }
    return [headline, *_presenter._actions(buttons), fold]


def fallback_text(triage: dict) -> str:
    """The headline, any detail, the links and each reply with its option's title, as mrkdwn; :func:`message_text` starts with it."""
    offers = [OFFER.format(reply=reply, title=title)
              for (_label, reply, _rec), title in zip(triage["choices"], triage["titles"])]
    return _presenter.fallback_text(
        triage["headline"], links=triage["links"], choices=offers, after_rows=triage.get("detail") or "",
    )


def message_text(triage: dict, report: str, mrkdwn_fn: Any = None) -> str:
    """The edited message's ``text``: :func:`fallback_text`, then the whole report as mrkdwn."""
    return "\n\n".join((fallback_text(triage), mrkdwn_fn(report) if callable(mrkdwn_fn) else report))


def _db_path() -> str:
    return os.environ.get(DB_PATH_ENV) or DEFAULT_DB_PATH


def _alert_metas(conn: sqlite3.Connection, chat_id: str, thread_id: str) -> list[dict]:
    """The routing metadata of every event alert posted as ``thread_id`` in ``chat_id`` on a platform the triage edits."""
    return [meta for _session, meta in _alert_rows(conn, chat_id, thread_id)]


def _alert_rows(conn: sqlite3.Connection, chat_id: str, thread_id: str) -> list[tuple[str, dict]]:
    """``(event session id, routing metadata)`` of every event alert posted as ``thread_id`` in ``chat_id`` on a platform the triage edits (Slack, or Google Chat where the gateway serves it)."""
    # The LIKE on metadata narrows the scan; the JSON check below decides.
    rows = conn.execute(
        "SELECT session_id, metadata FROM session_metadata WHERE session_id LIKE ? AND metadata LIKE '%' || ? || '%'",
        (ALERT_SESSION_LIKE, thread_id),
    ).fetchall()
    metas = []
    for session_id, blob in rows:
        try:
            meta = json.loads(blob or "")
        except ValueError:
            continue
        if (
            isinstance(meta, dict)
            and str(meta.get("platform") or "").lower() in _chat_ux_platforms()
            and str(meta.get("thread_id") or "") == thread_id
            and str(meta.get("chat_id") or "") == chat_id
        ):
            metas.append((str(session_id), meta))
    return metas


def alert_session(chat_id: str, thread_id: str, db_path: str | None = None) -> str:
    """The event session whose alert was posted as ``thread_id`` in ``chat_id``, else ""."""
    db_path = db_path or _db_path()
    if not os.path.exists(db_path):
        return ""
    with closing(_read_only(db_path)) as conn:
        rows = _alert_rows(conn, chat_id, thread_id)
    return rows[0][0] if rows else ""


def _read_only(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=DB_TIMEOUT_SECONDS)


def is_open_alert(chat_id: str, thread_id: str, db_path: str | None = None) -> bool:
    """Whether ``thread_id`` is an event alert on Slack that no stored report owns yet."""
    db_path = db_path or _db_path()
    if not os.path.exists(db_path):
        return False
    with closing(_read_only(db_path)) as conn:
        if conn.execute(
            "SELECT 1 FROM incidents WHERE chat_id = ? AND thread_id = ?", (chat_id, thread_id)
        ).fetchone():
            return False
        return bool(_alert_metas(conn, chat_id, thread_id))


def is_drift_alert(chat_id: str, thread_id: str, db_path: str | None = None) -> bool:
    """Whether the alert posted as ``thread_id`` in ``chat_id`` is a drift alert."""
    db_path = db_path or _db_path()
    if not os.path.exists(db_path):
        return False
    with closing(_read_only(db_path)) as conn:
        metas = _alert_metas(conn, chat_id, thread_id)
    return any(meta.get(ALERT_KIND_KEY) == ALERT_KIND_DRIFT for meta in metas)


def alert_title(chat_id: str, thread_id: str, db_path: str | None = None) -> str:
    """The session title the event watcher recorded for the alert posted as ``thread_id``, else ""."""
    db_path = db_path or _db_path()
    if not os.path.exists(db_path):
        return ""
    with closing(_read_only(db_path)) as conn:
        metas = _alert_metas(conn, chat_id, thread_id)
    return next((str(meta[ALERT_TITLE_KEY]) for meta in metas if meta.get(ALERT_TITLE_KEY)), "")


class _AlertEditor:
    """The notifier's adapter, with ``send`` editing the alert instead of replying under it."""

    def __init__(
        self, adapter: Any, chat_id: str, thread_id: str, triage: dict, fold_blocks: list[dict], text: str
    ):
        self._adapter = adapter
        self._chat_id = chat_id
        self._thread_id = thread_id
        self._triage = triage
        self._fold_blocks = fold_blocks
        self._text = text

    def __getattr__(self, name: str) -> Any:
        return getattr(self._adapter, name)

    async def send(self, chat_id: Any, content: Any, metadata: Any = None, **kwargs: Any) -> Any:
        key = (self._chat_id, self._thread_id)
        if str(chat_id) == self._chat_id and key not in _edited:
            _edited[key] = None
            while len(_edited) > EDITED_MAX:
                _edited.popitem(last=False)
            try:
                await self._adapter._client_for(self._chat_id, metadata).chat_update(
                    channel=self._chat_id,
                    ts=self._thread_id,
                    text=self._text,
                    blocks=blocks_triage(self._triage, self._fold_blocks),
                )
                logger.info("slack_ux_incident: edited alert %s into its triage", self._thread_id)
                return SimpleNamespace(success=True, message_id=self._thread_id, error=None)
            except Exception as exc:  # noqa: BLE001 — the threaded reply still delivers it
                _edited.pop(key, None)
                logger.warning(
                    "slack_ux_incident: could not edit alert %s, replying under it: %s", self._thread_id, exc
                )
        return await self._adapter.send(chat_id, content, metadata=metadata, **kwargs)


def chat_triage(report: str, drift: bool = False) -> tuple[dict, str] | None:
    """``(chat message, its fallback)`` for an alert's triage over chat.notify, or None when it keeps the threaded reply.

    :func:`parse_triage`'s headline, choices and links, and the report up to its
    first divider as the fold, refused on the same grounds as :func:`render_fold`
    but for ``block_kit``'s own, which the renderer replaces. A ``drift`` alert's
    is laid out by :func:`drift_triage`.
    """
    if _chat is None:
        return None
    triage = parse_triage(report)
    if triage is None:
        return None
    shown = _before_divider(report)
    if shown != report and parse_triage(shown) != triage:
        _refuse_fold("a divider comes before the headline, an option or a link")
        return None
    if drift:
        triage = drift_triage(triage, report)
    chat = _chat.triage_message(triage, shown)
    if chat is None:
        return None
    return chat, _chat.triage_text(triage, report)


class _ChatAlertEditor:
    """The chat.notify stand-in, with ``send`` editing the alert by its update key instead of replying under it."""

    def __init__(self, adapter: Any, chat_id: str, thread_id: str, chat: dict, text: str):
        self._adapter = adapter
        self._chat_id = chat_id
        self._thread_id = thread_id
        self._chat = chat
        self._text = text

    def __getattr__(self, name: str) -> Any:
        return getattr(self._adapter, name)

    async def send(self, chat_id: Any, content: Any, metadata: Any = None, **kwargs: Any) -> Any:
        key = (self._chat_id, self._thread_id)
        if str(chat_id) == self._chat_id and key not in _edited:
            _edited[key] = None
            while len(_edited) > EDITED_MAX:
                _edited.popitem(last=False)
            try:
                update = _chat.alert_update(alert_session(self._chat_id, self._thread_id))
                result = await self._adapter.send_chat(chat_id, self._text, self._chat, update, metadata=metadata)
            except Exception as exc:  # noqa: BLE001 — the threaded reply still delivers it
                result = SimpleNamespace(success=False, error=str(exc))
            if getattr(result, "success", False) is True:
                logger.info("slack_ux_incident: sent alert %s's triage over chat.notify", self._thread_id)
                return result
            _edited.pop(key, None)
            logger.warning(
                "slack_ux_incident: the triage of alert %s was refused over chat.notify, replying under it: %s",
                self._thread_id, getattr(result, "error", None),
            )
        return await self._adapter.send(chat_id, content, metadata=metadata, **kwargs)


def adapter_for(adapter: Any, platform: str, event: Any, task: Any, sub: Any) -> Any:
    """``adapter``, or one whose ``send`` edits the alert this report answers.

    The editor is returned only with the flag on, on Slack or on Google Chat through
    the chat.notify stand-in, for a ``completed``
    event whose result is an actionable report with at least one option,
    bound for the thread of an event alert that has no stored report yet.
    Everything else, including any error deciding, gets ``adapter`` itself.
    """
    try:
        name = str(platform or "").lower()
        if not enabled() or name not in _chat_ux_platforms():
            return adapter
        if name != SLACK and not callable(getattr(adapter, "send_chat", None)):
            # Google Chat edits the alert only through the chat.notify stand-in
            # where the gateway lays the triage out; Hermes's own adapter takes
            # text and has no Slack client.
            return adapter
        if getattr(event, "kind", None) != COMPLETED or not isinstance(sub, dict):
            return adapter
        from gateway.kanban_notifier import (
            RESULT_LIMIT,
            actionable_report,
            clip_handoff,
        )

        result = getattr(task, "result", None)
        if not actionable_report(result):
            return adapter
        report = str(result).strip()
        if _moments is not None:
            # A declared next step is never shown; the alert's options are its buttons. Taken off
            # before the clip, which could otherwise leave a cut fragment of the line.
            report = _moments.visible_text(report) or report
        report = clip_handoff(report, RESULT_LIMIT)
        if len(report) > FOLD_TEXT_MAX:
            return adapter
        chat_id = str(sub.get("chat_id") or "").strip()
        thread_id = str(sub.get("thread_id") or "").strip()
        if not (chat_id and thread_id):
            return adapter
        triage = parse_triage(report)
        if triage is None or (chat_id, thread_id) in _edited or not is_open_alert(chat_id, thread_id):
            return adapter
        drift = is_drift_alert(chat_id, thread_id)
        if _chat is not None and callable(getattr(adapter, "send_chat", None)):
            laid_out = chat_triage(report, drift)
            return adapter if laid_out is None else _ChatAlertEditor(adapter, chat_id, thread_id, *laid_out)
        if drift:
            triage = drift_triage(triage, report)
        mrkdwn_fn = getattr(adapter, "format_message", None)
        fold_blocks = render_fold(report, mrkdwn_fn)
        if not fold_blocks:
            return adapter
        return _AlertEditor(adapter, chat_id, thread_id, triage, fold_blocks, message_text(triage, report, mrkdwn_fn))
    except Exception as exc:  # noqa: BLE001 — never fail a delivery on presentation
        logger.warning("slack_ux_incident: not editing the alert: %s", exc)
        return adapter
