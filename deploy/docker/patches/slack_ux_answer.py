"""Lead a finished card's answer with its first sentence and fold the rest.

Installed into the image at ``/opt/hermes/gateway/slack_ux_answer.py``.
``apply_slack_ux_answer.py`` makes the kanban notifier hand the terminal send
the adapter :func:`adapter_for` returns, inside the one
``slack_ux_incident.adapter_for`` wraps. With ``KAGE_SLACK_UX`` off, or for
anything but a ``completed`` card on Slack, that is the notifier's own
adapter, so the delivery is upstream's.

Upstream, and why it changes
----------------------------
With the flag on, the completion message on Slack is the worker's answer alone
(``kanban_notifier.completion_text``), and the specialists' SOULs have it lead
with the answer (``agents/platform/SOUL.md`` §7, ``agents/cluster/SOUL.md``
step 4). Upstream still posts it as one run of prose, so the answer
sits at the same weight as the reasoning under it. With the flag on, the
message is instead the answer's first sentence in bold, then everything after
it in a collapsed fold titled :data:`FOLD_TITLE`, rendered by the Slack
plugin's own ``block_kit.render_blocks``, the renderer the upstream post goes
through. The message's ``text`` is the whole answer as mrkdwn, as upstream's
is, because the adapter reads a thread back from ``text`` and top-level
blocks, never a fold's.

The first sentence is ``slack_presenter.split_lead``'s, the sentence
``slack_presenter.split_answer`` takes its headline from. A bold headline is
plain text with its code spans kept as code, so an answer it cannot carry whole
keeps the upstream post: one whose first line is a heading, a list item, a
code fence, a quote or a table row, one opening on a bold label, or whose first sentence is longer than ``HEADLINE_MAX``
with no clause to cut it at (``slack_presenter.clause_cut``; with one, the headline is the sentence up to the cut and the rest
of it leads the fold), runs onto a second line, or holds a link or a mention. So does one with nothing after
that sentence, one whose first line ends in a colon (what it introduces is the
answer), one longer than :data:`FOLD_TEXT_MAX`, a
fold ``block_kit`` cannot render or that would hold a block outside
:data:`FOLD_CHILD_TYPES` (a divider), and an adapter not rendering
``rich_blocks``, since upstream would then post text alone. A refused fold
logs why; a failed post falls back to the upstream send. A closing question posts after
the fold, unfolded, so an offer is never hidden. An answer that ends by asking which of
two to five options to take (``slack_moments.answer_choices``, the rule next's emitter
applies too) keeps its opening paragraph and the options' shown lines above the fold, the
question below it, and the options as choice buttons (``kage_answer.choice.<n>``, value
the label) in a thread, which ``slack_ux_clicks`` answers as the clicker's reply; outside one the options stay text.
An answer that declares its next step on a last line of its own (``slack_moments.next_step``,
``[next: check seeded-a]``) gets that step as one such button in a thread, the line left
out of the blocks, after the question when there is one; an answer ``split`` refuses is
then drawn whole, as upstream's renderer draws it, with the button under it. Options the
answer offers win over a declared step. The line itself is plumbing and is never posted as
text: outside a thread, for a step-shaped line the parser refuses, and on the upstream post an
answer keeps for any other reason (an actionable report, one that cannot be drawn whole within
Slack's 50 blocks, an adapter not rendering rich blocks), it is taken off and nothing takes its
place. The folded post
carries what upstream's adds: link-preview settings, ``reply_broadcast``, the
feedback buttons, the status clear and the reply tracking for the thread. An incident report
that edits its alert never reaches this send, and a report a reply can act on
(``kanban_notifier.actionable_report``) keeps the upstream post here whatever it
opens on, so its options are never folded away.
"""

from __future__ import annotations

import logging
import re
import sys
from importlib import util as importlib_util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)

try:
    import slack_moments as _moments
    import slack_presenter as _presenter
except ImportError:  # the scripts directory is not on PYTHONPATH
    _moments = _presenter = None

#: The Slack plugin's markdown renderer, beside this module's ``gateway/``
#: directory. It imports only ``re`` and ``typing``, so it loads by path.
BLOCK_KIT = Path(__file__).resolve().parents[1] / "plugins" / "platforms" / "slack" / "block_kit.py"

SLACK = "slack"
COMPLETED = "completed"
FOLD_TITLE = "why"
#: The adapter's ``config.extra`` switches for its own Block Kit: the local
#: renderer the fold is rendered with, and Slack's native ``markdown`` block,
#: which upstream prefers over it.
RICH_BLOCKS = "rich_blocks"
MARKDOWN_BLOCKS = "markdown_blocks"
#: The label upstream's send passes ``_outbound_blocked``.
OUTBOUND_LABEL = "outbound generic send to"
#: As ``slack_ux_incident``'s: an answer longer than this keeps the upstream
#: post, and the message ``text`` stays far inside Slack's 40,000 characters.
FOLD_TEXT_MAX = 12000
#: The block types Slack has been seen to keep inside a collapsible
#: ``container``: ``slack_ux_incident``'s, and ``table``, read back from
#: ``conversations.history`` after a post, so a fleet answer's table folds.
FOLD_CHILD_TYPES = frozenset({"header", "section", "rich_text", "table"})
#: What a plain-text headline would lose: a markdown link, a url, a Slack mention or link.
LOSES_CONTENT = re.compile(r"\]\(|https?://|<[@#!]", re.IGNORECASE)
#: Holds a code span's place while the rest of the headline is made plain.
CODE_MARK = "\x01"
#: Emphasis markers split_lead may close at the cut, longest first.
MARKERS = ("**", "__", "*", "_")
#: A bold label opening the answer: a phrase of more than one word closed without a stop and
#: followed by a colon or a dash ("**Memory check**: ..."), or any phrase whose colon or dash sits
#: inside the bold ("**Memory check:** ..."). It is not a sentence, and the eval's ``answer_first``
#: fails it too; a one-word answer ("**No**: ...") is one. The phrase stops at its own closer, so
#: a later "**cpu**: 40%" on the line is not read as the label.
BOLD_LABEL = re.compile(
    r"^(\*\*|__)(?=\S)(?:(?:(?!\1)[^\n])*?\s(?:(?!\1)[^\n])*?(?<=[^\s.!?])\1[ \t]*[:\u2014\u2013]"
    r"|(?:(?!\1)[^\n])*?[:\u2014\u2013][ \t]*\1)"
)
#: A ``Label: value`` line of up to three words before the colon: evidence, not a sentence a
#: question below it continues.
LABEL_LINE = re.compile(r"^\S+(?: \S+){0,2}:\s+\S")
#: A quote or a table row: lines the presenter reads as text that are not a prose sentence either.
NOT_PROSE_LINE = re.compile(r"^\s*[>|]")
#: The choice buttons' action-id prefix: ``<prefix>.choice.<n>``, which ``slack_ux_clicks`` answers.
ACTION_PREFIX = "kage_answer"
#: Slack's cap on a message's blocks: an answer drawn whole at it has no room for a step's button.
MESSAGE_BLOCKS_MAX = 50
#: Upstream's per-post ``config.extra`` switches the folded post carries as well.
REPLY_BROADCAST = "reply_broadcast"
#: The Slack adapter module's link-preview helper, read from the adapter's own module.
UNFURL_KWARGS = "_slack_unfurl_kwargs"
#: What goes between the text shown and a confirm marker put back as its last line (_with_marker).
MARKER_BREAK = "\n\n"


def enabled() -> bool:
    """Whether ``KAGE_SLACK_UX`` is on and the presenter is importable."""
    return _presenter is not None and _presenter.enabled()


def _not_prose(line: str) -> bool:
    """Whether ``line`` is a heading, a list item or a fence, as the presenter reads them, or a quote or a table row."""
    return bool(
        _presenter.HEADING.match(line)
        or _presenter.LIST_MARKER.match(line)
        or _presenter._opens_fence(line)
        or NOT_PROSE_LINE.match(line)
    )


def _marker_aside(content: str) -> tuple[str, str]:
    """``(content without its confirm marker, the marker line)``, or ``(content, "")``.

    The marker is the one the gateway's finder takes (``slack_moments.posted_offer``). This path
    posts straight to Slack: no gateway reads the marker here, so nothing draws a Confirm control,
    and the person should see what the agent offered. The marker is set aside only so the step
    and the layout are read as if it were not there, then put back as the last line shown.
    """
    _summary, posted, _rest, ok = _moments.posted_offer(content)
    if not ok:
        return content, ""
    return _moments.without_posted_offer(content), posted.rstrip().rsplit("\n", 1)[-1].strip()


def _with_marker(text: str, marker: str) -> str:
    """``text`` with ``marker`` back as its last line, or ``text`` when there is none."""
    if not marker:
        return text
    return f"{text}{MARKER_BREAK}{marker}" if text else marker


def _refuse(reason: str) -> None:
    logger.info("slack_ux_answer: the fold is refused: %s", reason)


_block_kit = None


def _load_block_kit() -> Any:
    global _block_kit
    if _block_kit is None:
        spec = importlib_util.spec_from_file_location("slack_ux_answer_block_kit", BLOCK_KIT)
        module = importlib_util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _block_kit = module
    return _block_kit


def _headline_runs(lead: str) -> list[tuple[str, bool]]:
    """``lead`` as ``(text, is_code)`` runs: each code span kept as code, the rest made plain."""
    held, codes, last = [], [], 0
    for start, end, opener in _presenter._code_spans(lead):
        held += [lead[last:start], f"{CODE_MARK}{len(codes)}{CODE_MARK}"]
        codes.append(lead[start + opener:end - opener].strip())
        last = end
    held.append(lead[last:])
    runs = []
    for index, part in enumerate(_presenter._plain("".join(held)).split(CODE_MARK)):
        text = codes[int(part)] if index % 2 else part
        if text:
            runs.append((text, bool(index % 2)))
    return runs


def split(answer: str) -> tuple[list[tuple[str, bool]], str] | None:
    """``(headline, rest)``: the first sentence as plain and code runs, everything after it as markdown.

    None, with the reason logged, when the headline cannot carry that sentence whole or
    nothing follows it.
    """
    if len(answer) > FOLD_TEXT_MAX:
        return _refuse(f"longer than {FOLD_TEXT_MAX} characters")
    opener = answer.lstrip("\n")
    if _not_prose(opener.partition("\n")[0]):
        return _refuse("it opens with a heading, a list item, a code fence, a quote or a table row")
    if BOLD_LABEL.match(opener):
        return _refuse("it opens with a bold label, not a sentence")
    lead, _body = _presenter.split_lead(answer, cut=False)
    if LOSES_CONTENT.search(lead):
        return _refuse("the first sentence holds a link or a mention")
    headline = _headline_runs(lead)
    if not headline:
        return _refuse("it does not open with a sentence")
    overflow = ""
    if sum(len(text) for text, _code in headline) > _presenter.HEADLINE_MAX:
        # split_lead's cut: the headline is the sentence up to a clause, and the rest of it leads the fold.
        clause = _presenter.clause_cut(lead)
        if clause is None:
            return _refuse("the first sentence is longer than HEADLINE_MAX and no clause of it fits")
        cut, overflow = clause
        headline = _headline_runs(cut)
    # The rest is cut from the answer as written, so its line breaks reach block_kit as they
    # would upstream; split_lead's body joins a first paragraph's lines into one.
    first_line, _, after = answer.strip().partition("\n")
    written, reopen = lead, ""
    # "**One. Two.** Three." comes back as "**One.**": split_lead closed the run it cut, so the
    # rest reopens it.
    for marker in MARKERS:
        if lead.endswith(marker) and not first_line.startswith(lead) and first_line.startswith(lead[: -len(marker)]):
            written, reopen = lead[: -len(marker)], marker
            break
    if not first_line.startswith(written):
        return _refuse("the first sentence runs onto a second line")
    if overflow and reopen:
        return _refuse("the first sentence was cut inside an emphasis run")
    tail = " ".join(part for part in (overflow, first_line[len(written):].strip()) if part)
    rest = "\n".join(part for part in (tail, after) if part).strip()
    if not rest:
        return _refuse("nothing follows the first sentence")
    # "Here's what I found:" is no headline: what it introduces is the answer, so it posts as written.
    text, code = headline[-1]
    if not code and text.rstrip().endswith(":"):
        return _refuse("the first line ends in a colon")
    # The reopened marker leads whatever the rest is, a wrapped run's second line included.
    return headline, reopen + rest


def trailing_question(rest: str) -> tuple[str, str]:
    """``(rest, question)``: the rest's last sentence split off when it asks a question, else ``(rest, "")``.

    A question folded away under :data:`FOLD_TITLE` is one nobody sees, so it posts after the fold.
    """
    lines = rest.rstrip().split("\n")
    first = len(lines) - 1
    # Walk back over a soft-wrapped question's earlier lines. A line starting in lower case
    # continues the one above (the presenter's SENTENCE_END rule); any other continues it unless
    # the line above ends a sentence by the presenter's rules, is a label, or is not prose.
    while first and lines[first - 1].strip():
        above, line = lines[first - 1].strip(), lines[first].strip()
        if not line[:1].islower() and (
            LABEL_LINE.match(above)
            or _not_prose(lines[first - 1])
            or len(above) + 1 in _presenter.sentence_starts(f"{above} {line}")
        ):
            break
        first -= 1
    question_lines = lines[first:]
    if not question_lines[-1].endswith("?") or any(_not_prose(line) for line in question_lines):
        return rest, ""
    joined = " ".join(line.strip() for line in question_lines)
    starts = _presenter.sentence_starts(joined)
    cut = starts[-1] if starts else 0
    kept = "\n".join(part for part in ("\n".join(lines[:first]), joined[:cut].rstrip()) if part).strip()
    return kept, joined[cut:].strip()


def render_fold(rest: str, mrkdwn_fn: Any = None) -> list[dict] | None:
    """``rest`` as the blocks the adapter's own send would render; None, with the reason logged, if it cannot fold."""
    block_kit = _load_block_kit()
    blocks = block_kit.sanitize_blocks(block_kit.render_blocks(rest, mrkdwn_fn=mrkdwn_fn))
    if not blocks:
        return _refuse("the Slack plugin rendered no blocks")
    outside = sorted({str(block.get("type")) for block in blocks} - FOLD_CHILD_TYPES)
    if outside:
        return _refuse("block types outside FOLD_CHILD_TYPES: " + ", ".join(outside))
    return blocks


def render_whole(markdown: str, mrkdwn_fn: Any = None) -> list[dict] | None:
    """``markdown`` as the blocks the adapter's own send would post at the top level, or None for
    none; unlike :func:`render_fold`, any block type the plugin renders (a divider) is kept."""
    block_kit = _load_block_kit()
    blocks = block_kit.sanitize_blocks(block_kit.render_blocks(markdown, mrkdwn_fn=mrkdwn_fn))
    return blocks or _refuse("the Slack plugin rendered no blocks")


def choice_blocks(options: list[tuple[str, bool]]) -> list[dict]:
    """``slack_moments.answer_choices``'s options as choice buttons, the primary one drawn as Slack's
    primary; each button's value is its label, so a click answers with what the button says."""
    return _presenter._actions([
        _presenter._button(
            label, f"{ACTION_PREFIX}.{_presenter.CHOICE_ACTION}.{i}", value=label,
            style=_presenter.PRIMARY_STYLE if primary else None,
        )
        for i, (label, primary) in enumerate(options)
    ])


def blocks_answer(
    headline: list[tuple[str, bool]],
    fold_blocks: list[dict],
    question_blocks: list[dict] = (),
    detail_blocks: list[dict] = (),
    action_blocks: list[dict] = (),
) -> list[dict]:
    """``headline`` in bold, its code runs as code too, ``detail_blocks`` unfolded, ``fold_blocks``
    folded under :data:`FOLD_TITLE`, then ``question_blocks`` unfolded and ``action_blocks``. No fold
    when ``fold_blocks`` is empty."""
    bold = [
        {"type": "text", "text": text, "style": {"bold": True, "code": True} if code else {"bold": True}}
        for text, code in headline
    ]
    fold = {
        "type": "container",
        "title": {"type": "plain_text", "text": FOLD_TITLE},
        "is_collapsible": True,
        "default_collapsed": True,
        "child_blocks": fold_blocks,
    }
    return [
        {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": bold}]},
        *detail_blocks,
        *([fold] if fold_blocks else []),
        *question_blocks,
        *action_blocks,
    ]


def _renders_rich_blocks(adapter: Any) -> bool:
    flag = getattr(adapter, "_extra_flag", None)
    return callable(flag) and bool(flag(RICH_BLOCKS)) and not flag(MARKDOWN_BLOCKS)


class _AnswerFolder:
    """The notifier's adapter, with ``send`` posting the answer folded."""

    def __init__(self, adapter: Any, chat_id: str, fold: bool = True):
        self._adapter = adapter
        self._chat_id = chat_id
        self._fold = fold

    def __getattr__(self, name: str) -> Any:
        return getattr(self._adapter, name)

    async def send(self, chat_id: Any, content: Any, metadata: Any = None, **kwargs: Any) -> Any:
        if str(chat_id) == self._chat_id and isinstance(content, str) and not kwargs:
            posted = None
            if self._fold:
                try:
                    posted = await self._post(content.strip(), metadata)
                except Exception as exc:  # noqa: BLE001 — the upstream post still delivers it
                    logger.warning("slack_ux_answer: could not post the answer folded, posting it whole: %s", exc)
            if posted is not None:
                return posted
            # Whatever posts it, the declared step's line is plumbing no one reads as text. A confirm
            # marker stays, as the last line (_marker_aside: nothing draws its control here).
            unmarked, marker = _marker_aside(content)
            content = _with_marker(_moments.visible_text(unmarked) or unmarked, marker)
        return await self._adapter.send(chat_id, content, metadata=metadata, **kwargs)

    async def _post(self, content: str, metadata: Any) -> Any:
        """The folded post's result, or None when it is refused and the upstream send should run."""
        from gateway.kanban_notifier import actionable_report

        # A report a reply can act on keeps its options and call to action in sight, whatever it
        # opens on: the predicate the incident editor and the incidents store read it by.
        if actionable_report(content):
            return _refuse("it is a report with options to act on")
        adapter = self._adapter
        mrkdwn_fn = getattr(adapter, "format_message", None)
        in_thread = bool(adapter._resolve_thread_ts(None, metadata))
        # The declared next step is a button in a thread, where a click answers. Its line, and any
        # step-shaped line the parser refuses, is never shown as text: it is taken off before the
        # closing question is found, so the question still posts unfolded. This path posts
        # straight to Slack: no gateway reads a confirm marker here, so nothing draws a Confirm
        # control, and the person should see what the agent offered. The marker is set aside while
        # the step and the layout are read, so a step line just above or below it is still the
        # step, and put back as the last line shown, in the blocks and the text alike.
        unmarked, marker = _marker_aside(content)
        _shown, step = _moments.next_step(unmarked)
        shown_answer = _moments.visible_text(unmarked)
        shown_text = _with_marker(shown_answer, marker)
        step_blocks = choice_blocks([(step, False)]) if step and in_thread else []
        parts = split(shown_answer)
        layout, offered, drawn = None, None, "folded"
        if parts is not None:
            headline, rest = parts
            offered = _moments.answer_choices(rest, buttons=in_thread)
            if offered is not None:
                # An answer asking which of its options to take: the opening paragraph and the
                # options' shown lines stay in sight, the rest folds, and the options are buttons,
                # which a declared step does not join.
                shown, rest, question, options = offered
                detail_blocks = render_fold(shown, mrkdwn_fn) if shown else []
                # A click answers in the thread it was clicked in, so outside a thread the options
                # stay in sight as written, as a needs-you question's and a failure reply's offer do.
                action_blocks = choice_blocks(options) if in_thread else []
            else:
                rest, question = trailing_question(rest)
                detail_blocks, action_blocks = [], step_blocks
            fold_blocks = render_fold(rest, mrkdwn_fn) if rest else []
            question = _with_marker(question, marker)
            question_blocks = render_fold(question, mrkdwn_fn) if question else []
            if fold_blocks is not None and question_blocks is not None and detail_blocks is not None:
                layout = blocks_answer(headline, fold_blocks, question_blocks, detail_blocks, action_blocks)
        if layout is None:
            # split or the fold refused (a divider cannot fold): with a declared step and no options,
            # the answer as upstream draws it, without the step's line, and the step's button.
            # Options the answer asks the user to choose from win here too, as on the fold path.
            if not step_blocks or offered is not None or _moments.answer_choices(shown_answer) is not None:
                return None
            whole_blocks = render_whole(shown_text, mrkdwn_fn)
            if whole_blocks is None or len(whole_blocks) >= MESSAGE_BLOCKS_MAX:
                return None
            layout = [*whole_blocks, *step_blocks]
            drawn = "drawn whole with its step's button"
        if adapter._outbound_blocked(self._chat_id, OUTBOUND_LABEL):
            # Upstream's send refuses it as well, and says so in its result.
            return None
        channel = await adapter._dm_target(self._chat_id, metadata)
        team_id = adapter._metadata_team_id(metadata)
        thread_ts = adapter._resolve_thread_ts(None, metadata)
        extra = getattr(getattr(adapter, "config", None), "extra", None) or {}
        unfurl = getattr(sys.modules.get(type(adapter).__module__), UNFURL_KWARGS, None)
        # What upstream's _post_chunks and _maybe_blocks add to the post: mrkdwn, link previews,
        # the feedback buttons, and the channel copy of a threaded reply.
        kwargs = {"mrkdwn": True, **(unfurl(extra) if callable(unfurl) else {})}
        if thread_ts:
            kwargs["thread_ts"] = thread_ts
            if extra.get(REPLY_BROADCAST):
                kwargs[REPLY_BROADCAST] = True
        response = await adapter._client_for(channel, metadata).chat_postMessage(
            channel=channel,
            text=mrkdwn_fn(shown_text) if callable(mrkdwn_fn) else shown_text,
            blocks=adapter._append_feedback_block(layout),
            **kwargs,
        )
        ts = str(response.get("ts") or "")
        try:
            if thread_ts:
                await adapter.stop_typing(self._chat_id, metadata=metadata)
            if ts:
                # As upstream's send does, so a reply in the thread is answered without an @mention.
                adapter._bot_message_ts.add(adapter._workspace_message_marker(team_id, ts))
                if thread_ts:
                    adapter._bot_message_ts.add(adapter._workspace_message_marker(team_id, thread_ts))
                adapter._trim_bot_message_timestamps()
        except Exception as exc:  # noqa: BLE001 — posted; only the status clear or reply tracking is lost
            logger.debug("slack_ux_answer: could not finish after posting %s: %s", ts, exc)
        logger.info("slack_ux_answer: posted the answer %s in %s", drawn, channel)
        return SimpleNamespace(success=True, message_id=ts, error=None)


def adapter_for(adapter: Any, platform: str, event: Any, task: Any, sub: Any) -> Any:
    """``adapter``, or one whose ``send`` posts a finished card's answer folded.

    The folder is returned with the flag on, on Slack, for a ``completed`` event
    bound for a chat. Through an adapter rendering ``rich_blocks`` it folds; through
    any other it only takes a declared step's line off the text. Whether an answer
    folds is decided when it is sent, since that is when its text is known.
    Everything else, including any error deciding, gets ``adapter`` itself.
    """
    try:
        if not enabled() or str(platform or "").lower() != SLACK:
            return adapter
        if getattr(event, "kind", None) != COMPLETED or not isinstance(sub, dict):
            return adapter
        chat_id = str(sub.get("chat_id") or "").strip()
        if not chat_id:
            return adapter
        # An adapter not rendering rich blocks gets no fold, only the step line taken off.
        return _AnswerFolder(adapter, chat_id, fold=_renders_rich_blocks(adapter))
    except Exception as exc:  # noqa: BLE001 — never fail a delivery on presentation
        logger.warning("slack_ux_answer: not folding the answer: %s", exc)
        return adapter
