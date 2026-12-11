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

"""The Slack transport behind ``AGENT_TRANSPORT=slack``.

The other two transports skip Slack on purpose: ``api`` is the agent's own
endpoint and ``inject`` enters the A2A gateway through its side door. This one
goes the way a person does. A test user mentions the install's bot in a CI
channel with ``chat.postMessage`` and a user token, Slack delivers it over
Socket Mode, and the transport reads the thread back until the turn settles.
A prompt opening with ``[bench:reply-under-home-post: <marker>]`` (HOME_POST_DIRECTIVE)
starts no thread: it waits for the bot's newest top-level post holding the
marker in the channel, a post the case's setup had the agent make on its own
(a scheduled report, an alert), and replies under it as the test user.
What it grades is the report the thread delivered (split_thread; the harness folds it), and it times each Slack leg:
post to the bot's first reaction, to its first reply (the ack), and to the
answer.

Slack attributes a post made with a user token through an app to the app
(``bot_id``), which the gateway drops as bot traffic unless the install lists
the test user in ``A2A_SLACK_TEST_USERS`` (the chart's
``operator.slackTestUsers``). The install must also allow the user, and the
bot and the user must both be in the channel.

A turn has settled once the thread holds a bot reply, the bot's reaction on the
ask is gone or is one of the settle marks (the gateway removes the in-flight
mark once work succeeds, and leaves ⏸️ on a blocked turn and ❌ on a failed one,
a2a/gateway/slack_reactions.go), and no bot message has arrived or changed for
:data:`SETTLE_QUIET_SECONDS`.

Advisory: the lane this transport serves gates nothing. Only the standard
library is used, like the inject transport and ``hack/slack-live-check``.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

SLACK_API_BASE = "https://slack.com/api/"
# The gateway's progress posts, which carry no content of the turn's own: the
# status line's placeholder and its "<icon> *<state>*[ — <progress>]" edits
# (relay.go statusLine, terminalLine), and a non-final status note (relay.go,
# "ℹ️ " + note). hack/slack-live-check/harness.py reads the same grammar.
STATUS_PLACEHOLDER = "⏳ submitted…"
STATUS_LINE_PATTERN = re.compile(r"\S+ \*[a-z-]+\*(?: — .*)?", re.DOTALL)
STATUS_NOTE_PREFIX = "ℹ️ "
# Block Kit types emitted only by the gateway's live progress message
# (a2a/gateway/slack_chat.go slackChatPlan), never by a delivered result or
# question.
PROGRESS_BLOCK_TYPES = frozenset({"task_card", "plan"})
# Action ID prefixes for non-choice buttons (external link buttons and board
# row controls in a2a/gateway/slack_chat.go, slack_board.go, and gchat_board.go)
# that must not turn a result post into a paused question.
_NON_CHOICE_ACTION_PREFIXES = ("kage.link.", "kage_board.", "kage.board.")
# Question-mark boundary immediately before an inline flattened choice list
# ("Which one? • Option A • Option B"): ignores earlier prose bullets and
# ignores any "?" appearing inside the choice labels themselves.
_QUESTION_OPTION_BOUNDARY = re.compile(r"\?(?=[ \t]* • )")
# Characters that may immediately precede an inner Slack *emphasis* opener
# inside an outer bold lead (e.g. "*Note: *not* recommended.*" or
# "*All pods (including *coredns*) are Running.*").
_INNER_EM_BEFORE = frozenset(" \t([\"'\u2014\u2013")
_BOLD_CLOSE_SENTENCE_END = frozenset(".!?")
_BOLD_CLOSE_CLAUSE = frozenset(":\u2014\u2013")
# The trailing attribution appended to a question post's fallback text
# (deploy/docker/patches/slack_ux_moments.py QUESTION_CARD_NOTE).
_QUESTION_CARD_SUFFIX = re.compile(r"\s*\(Question from card [^)]+\.\)\s*$")
# Inline bullet separator used when a question's choice list is flattened onto
# one line in Slack fallback text.
_INLINE_OPTION_BULLET = " • "
# The id a thread post stands under in a delivered section: Slack shows no
# task id, so the post's own timestamp names it.
POST_ID_PREFIX = "slack-"
# The three values the transport needs, from the environment; the lane script
# reads the token from Secret Manager into the process and never onto disk.
USER_TOKEN_ENV = "BENCH_SLACK_USER_TOKEN"
CHANNEL_ENV = "BENCH_SLACK_CHANNEL_ID"
BOT_USER_ENV = "BENCH_SLACK_BOT_USER_ID"
REQUIRED_ENV = (USER_TOKEN_ENV, CHANNEL_ENV, BOT_USER_ENV)
# A user token, rotating (xoxe.xoxp-) or not; never the bot's.
USER_TOKEN_PREFIXES = ("xoxp-", "xoxe.xoxp-")
# Where the turn's three Slack legs are written as JSON, when set; the lane
# script sets it beside the run's KUBE_AGENTS_TIMING_FILE, which carries only
# the post-to-answer leg the scorer reads.
TIMING_FILE_ENV = "BENCH_SLACK_TIMING_FILE"
# A second turn the lane sends once the first settles, replying in its thread:
# a follow-up, or a typed choice for a question's buttons. Recorded beside the
# first turn's timing under slack_then_*; the case grades the first turn.
THEN_ENV = "BENCH_SLACK_THEN"
# A prompt whose first line is "[bench:reply-under-home-post: <marker>]" replies in
# the thread of a post the agent made on its own in the channel (the home
# channel, on the lane), not in a thread a mention opens: the case's setup has
# the agent post (a scheduled report, an alert), and the rest of the prompt is
# the reply. The post is the newest top-level bot post holding <marker> since
# the case started (CASE_START_ENV, epoch seconds, which the lane's runner sets
# before each case), or, run by hand without it, since HOME_POST_LOOKBACK_ENV
# seconds before the turn (default HOME_POST_LOOKBACK_SECONDS). So an earlier
# run's post with the same marker is never this run's. It is watched for up to
# HOME_POST_WAIT_ENV seconds (default HOME_POST_WAIT_SECONDS), since it may
# land after the setup returns, read every HOME_POST_POLL_SECONDS.
HOME_POST_DIRECTIVE = "[bench:reply-under-home-post:"
CASE_START_ENV = "BENCH_SLACK_CASE_START"
# Taken off the case's start before it bounds the search: the runner's clock
# and Slack's timestamps differ, and a post a few seconds after the start must
# not read as before it. An earlier run's post comes before its own setup, far
# outside it.
CASE_START_MARGIN_SECONDS = 60.0
HOME_POST_LOOKBACK_ENV = "BENCH_SLACK_HOME_POST_LOOKBACK"
HOME_POST_LOOKBACK_SECONDS = 3600.0
HOME_POST_WAIT_ENV = "BENCH_SLACK_HOME_POST_WAIT"
HOME_POST_WAIT_SECONDS = 600.0
HOME_POST_POLL_SECONDS = 10.0
HISTORY_PAGE_LIMIT = 200

POLL_SECONDS = 2.0
# The bot's reactions that end a turn rather than mark it in flight: blocked and
# failed (slackMarkEmoji in a2a/gateway/slack_reactions.go).
SETTLE_REACTIONS = frozenset({"double_vertical_bar", "x"})
# The blocked mark alone: a typed answer continues a paused ask, which keeps ⏸️
# until the continuing task draws its first mark. A failed ask's ❌ never lifts.
BLOCKED_REACTION = "double_vertical_bar"
# How long the thread must stay unchanged, after the reaction is gone, for the
# turn to count as settled: long enough to cover the gap between a status line's
# last edit and the answer's post.
SETTLE_QUIET_SECONDS = 15.0
HTTP_TIMEOUT_SECONDS = 20
HTTP_OK = 200
HTTP_TOO_MANY_REQUESTS = 429
# The error a request that never got an HTTP answer (DNS, connect, reset, read
# timeout, a short read) is reported under; transient, so the poll goes on.
CONNECTION_ERROR = "connection_error"
RATE_LIMIT_DEFAULT_WAIT_SECONDS = 2.0
RATE_LIMIT_MAX_WAIT_SECONDS = 15.0
RATE_LIMIT_MAX_RETRIES = 3
REPLIES_PAGE_LIMIT = 100


class SlackAPIError(Exception):
    def __init__(self, method: str, error: str) -> None:
        super().__init__(f"{method}: {error}")
        self.method = method
        self.error = error

    @property
    def transient(self) -> bool:
        return (self.error == f"http_{HTTP_TOO_MANY_REQUESTS}" or self.error.startswith("http_5")
                or self.error.startswith(CONNECTION_ERROR))


class SlackClient:
    """The Slack Web API over plain HTTPS, as the test user."""

    def __init__(self, user_token: str, base: str = SLACK_API_BASE,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._user_token = user_token
        self._base = base
        self._sleep = sleep

    def call(self, method: str, **params: str) -> dict:
        body = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}).encode()
        headers = {"Authorization": f"Bearer {self._user_token}",
                   "Content-Type": "application/x-www-form-urlencoded"}
        status, payload = 0, b""
        for attempt in range(RATE_LIMIT_MAX_RETRIES + 1):
            req = urllib.request.Request(self._base + method, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                    status, payload = resp.status, resp.read()
            except urllib.error.HTTPError as exc:
                status, payload = exc.code, b""
                if status == HTTP_TOO_MANY_REQUESTS and attempt < RATE_LIMIT_MAX_RETRIES:
                    self._sleep(retry_after(exc.headers.get("Retry-After")))
                    continue
            except (OSError, http.client.HTTPException) as exc:
                # URLError, a timeout, a reset or a short read: no answer at all.
                raise SlackAPIError(method, f"{CONNECTION_ERROR} ({type(exc).__name__})") from exc
            break
        if status != HTTP_OK:
            raise SlackAPIError(method, f"http_{status}")
        data = json.loads(payload or b"{}")
        if not data.get("ok"):
            raise SlackAPIError(method, str(data.get("error", "unknown_error")))
        return data


def retry_after(value: str | None) -> float:
    try:
        wait = float(value) if value is not None else RATE_LIMIT_DEFAULT_WAIT_SECONDS
    except ValueError:
        wait = RATE_LIMIT_DEFAULT_WAIT_SECONDS
    if not math.isfinite(wait) or wait < 0:
        wait = RATE_LIMIT_DEFAULT_WAIT_SECONDS
    return min(wait, RATE_LIMIT_MAX_WAIT_SECONDS)


def ts_value(ts: str | None) -> Decimal | None:
    try:
        return Decimal(ts) if ts else None
    except InvalidOperation:
        return None


def is_bot_message(msg: dict, bot_user: str) -> bool:
    """Whether the install's bot posted it: by its member id, never by a bot_id alone,
    which another app's post, or a test user's post through one, also carries."""
    return msg.get("user") == bot_user


def _all_blocks(msg: dict) -> list[dict]:
    """Every Block Kit block on msg: top-level blocks plus any attachment blocks."""
    blocks: list[dict] = list(msg.get("blocks") or [])
    for att in msg.get("attachments") or []:
        if isinstance(att, dict):
            blocks.extend(att.get("blocks") or [])
    return [b for b in blocks if isinstance(b, dict)]


def _is_choice_button(element: object) -> bool:
    """Whether a Block Kit actions element is an interactive choice button
    (excluding external URL link buttons and board action buttons)."""
    if not isinstance(element, dict) or element.get("type") != "button":
        return False
    if element.get("url"):
        return False
    action_id = str(element.get("action_id") or "")
    if action_id.startswith(_NON_CHOICE_ACTION_PREFIXES):
        return False
    return True


def has_buttons(msg: dict) -> bool:
    """Whether the message carries an actions block with a choice button: a question's choices.

    Checks both top-level ``blocks`` and sidebar ``attachments[*].blocks``,
    since the gateway places a toned question's choice buttons inside its
    colored sidebar attachment (``a2a/gateway/slack_chat.go``). Excludes
    external URL link buttons and board row controls.
    """
    for block in _all_blocks(msg):
        if block.get("type") == "actions" and any(_is_choice_button(e) for e in block.get("elements") or []):
            return True
    return False


def is_progress(msg: dict) -> bool:
    """Whether a bot post is the gateway's progress rather than content: the
    status line, its placeholder, a status note, or a Block Kit task_card/plan
    progress message."""
    if any(b.get("type") in PROGRESS_BLOCK_TYPES for b in _all_blocks(msg)):
        return True
    text = msg.get("text", "").strip()
    return (text == STATUS_PLACEHOLDER or text.startswith(STATUS_NOTE_PREFIX)
            or STATUS_LINE_PATTERN.fullmatch(text) is not None)


def _is_bold_close_after(line: str, pos: int) -> bool:
    """Whether ``line[pos:]`` is a valid boundary after a closing Slack bold ``*``."""
    if pos >= len(line):
        return True
    ch = line[pos]
    if ch.isspace():
        return True
    if ch in _BOLD_CLOSE_SENTENCE_END and (pos + 1 >= len(line) or line[pos + 1].isspace()):
        return True
    if ch in _BOLD_CLOSE_CLAUSE and pos + 1 < len(line) and line[pos + 1].isspace():
        return True
    return False


def _normalize_slack_bold_lead(text: str) -> str:
    """Convert a leading Slack mrkdwn ``*bold*`` span on the first line to ``**bold**``.

    Uses a single linear pass (O(n), zero regex backtracking) so pathological
    unclosed ``*`` lines cannot stall the grader. Preserves single/double
    backtick spans, inner ``*emphasis*`` pairs, and bare in-word/path ``*``.
    """
    first_line, sep, rest = text.partition("\n")
    if len(first_line) < 3 or first_line[0] != "*" or first_line[1] in ("*", " ", "\t"):
        return text
    in_inner_em = False
    i = 1
    n = len(first_line)
    while i < n:
        if first_line.startswith("``", i):
            end = first_line.find("``", i + 2)
            if end >= 0:
                i = end + 2
                continue
        elif first_line[i] == "`":
            end = first_line.find("`", i + 1)
            if end >= 0:
                i = end + 1
                continue
        elif first_line[i] == "*":
            prev_ch = first_line[i - 1]
            next_ch = first_line[i + 1] if i + 1 < n else ""
            if (
                not in_inner_em
                and prev_ch in _INNER_EM_BEFORE
                and next_ch
                and not next_ch.isspace()
                and next_ch != "*"
            ):
                in_inner_em = True
                i += 1
                continue
            if in_inner_em and not prev_ch.isspace():
                in_inner_em = False
                i += 1
                continue
            if not in_inner_em and i > 1 and not prev_ch.isspace() and _is_bold_close_after(first_line, i + 1):
                return f"**{first_line[1:i]}**{first_line[i + 1:]}{sep}{rest}"
        i += 1
    return text


def card_post_text(msg: dict) -> str:
    """Normalize a delegated card's Slack fallback text back to the Markdown
    shape the shared verifiers expect.

    - Question posts (``has_buttons``): strip the trailing ``(Question from
      card ...)`` fallback attribution and split inline `` • `` choice items
      after the question mark onto their own bullet lines so the question
      matches how Slack displays the choice buttons.
    - Result posts: convert a leading Slack mrkdwn bold span (``*...*``) to
      Markdown bold (``**...**``) so ``answer_first`` grades what Slack renders
      as bold without loosening ``answer_first`` on Markdown transports.
    """
    text = str(msg.get("text") or "")
    if has_buttons(msg):
        text = _QUESTION_CARD_SUFFIX.sub("", text)
        match = _QUESTION_OPTION_BOUNDARY.search(text)
        if match is not None:
            head, tail = text[: match.end()], text[match.end() :]
            text = head + tail.replace(_INLINE_OPTION_BULLET, "\n• ")
        return text
    return _normalize_slack_bold_lead(text)


def post_id(msg: dict) -> str:
    return POST_ID_PREFIX + str(msg.get("ts", "")).replace(".", "")


def split_thread(posts: list[dict]) -> tuple[dict | None, list[dict]]:
    """The thread's content posts as the ack and the card posts after it.

    The router's first content post is its reply to the ask (the ack, or the
    whole answer when nothing was delegated); every later content post is a
    delegated card's delivery, a question when it carries buttons.
    """
    content = [p for p in posts if not is_progress(p)]
    return (content[0], content[1:]) if content else (None, [])


def parse_home_post(prompt: str) -> tuple[str, str] | None:
    """The (marker, reply) of a reply-under-home-post prompt, or None for any other prompt.

    Raises ValueError for the directive with no marker or no reply: a case
    written wrong, never a turn to post.
    """
    first, _, rest = prompt.lstrip().partition("\n")
    first = first.strip()
    if not first.startswith(HOME_POST_DIRECTIVE):
        return None
    inner = first[len(HOME_POST_DIRECTIVE):]
    close = inner.find("]")
    if close < 0:
        raise ValueError(f"{HOME_POST_DIRECTIVE} <marker>] is not closed: {first!r}")
    if inner[close + 1:].strip():
        # The marker ends at the directive's own "]"; anything after it on the
        # line is a case written wrong, never more marker.
        raise ValueError(f"{HOME_POST_DIRECTIVE} <marker>] has text after it on its line: {first!r}")
    marker = inner[:close].strip()
    reply = rest.strip()
    if not marker or not reply:
        raise ValueError(f"{HOME_POST_DIRECTIVE} <marker>] needs a marker and a reply after it")
    return marker, reply


def is_top_level(msg: dict) -> bool:
    """Whether msg opens its own thread or none, rather than replying in one."""
    thread = msg.get("thread_ts")
    return not thread or thread == msg.get("ts")


@dataclass
class SlackExchange:
    """One turn as the thread showed it.

    ``outcome`` is ``settled`` (the turn ended), ``timeout`` (the deadline came
    first) or ``no_reply`` (the deadline came with no bot reply at all). The
    timestamps are Slack's, except the reaction's, which is when the poll first
    saw it: a reaction carries none.
    """

    ask_ts: str
    outcome: str = ""
    posts: list[dict] = field(default_factory=list)
    reaction: str = ""
    reaction_seen: Decimal | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def deliverable(self) -> str:
        return self.posts[-1].get("text", "") if self.posts else ""

    @property
    def buttons(self) -> bool:
        return any(has_buttons(p) for p in self.posts)

    def timing(self) -> dict:
        posted = ts_value(self.ask_ts)

        def since(t: Decimal | None) -> float | None:
            return None if t is None or posted is None else round(float(t - posted), 3)

        first = ts_value(self.posts[0].get("ts")) if self.posts else None
        last = self.posts[-1] if self.posts else {}
        answer = ts_value((last.get("edited") or {}).get("ts")) or ts_value(last.get("ts"))
        return {
            "slack_post_to_first_reaction_s": since(self.reaction_seen),
            "slack_post_to_ack_s": since(first),
            "slack_post_to_answer_s": since(answer) if self.outcome == "settled" else None,
        }


class SlackTurn:
    """Post one ask as the test user and read the thread until it settles."""

    def __init__(self, client: SlackClient, channel: str, bot_user: str, *,
                 clock: Callable[[], float] | None = None,
                 wall: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 poll_seconds: float = POLL_SECONDS,
                 quiet_seconds: float = SETTLE_QUIET_SECONDS) -> None:
        self.client = client
        self.channel = channel
        self.bot_user = bot_user
        self._clock = clock or time.monotonic
        self._wall = wall or time.time
        self._sleep = sleep or time.sleep
        self._poll, self._quiet = poll_seconds, quiet_seconds

    def run(self, prompt: str, deadline_seconds: float) -> SlackExchange:
        sent = self.client.call("chat.postMessage", channel=self.channel, text=f"<@{self.bot_user}> {prompt}")
        ex = SlackExchange(ask_ts=str(sent["ts"]))
        return self._await(ex, ex.ask_ts, deadline_seconds)

    def follow_up(self, first: SlackExchange, text: str, deadline_seconds: float) -> SlackExchange:
        """Reply in the first ask's thread as the test user and read that turn until it settles.

        The exchange's ask is the reply, and its posts are the bot's replies
        after it. A typed answer to a question goes this way, since Slack's
        Web API cannot press a button; the gateway reads it as continuing the
        first ask and marks that ask, not the reply, while the work runs, so
        the first ask's reactions are read as well.
        """
        sent = self.client.call("chat.postMessage", channel=self.channel, thread_ts=first.ask_ts,
                                text=f"<@{self.bot_user}> {text}")
        ex = SlackExchange(ask_ts=str(sent["ts"]))
        return self._await(ex, first.ask_ts, deadline_seconds, also_marked=first.ask_ts)

    def find_home_post(self, marker: str, since: float, wait_seconds: float,
                       errors: list[str] | None = None) -> dict | None:
        """The newest top-level post of the bot's holding marker, posted after since
        (epoch seconds), watched for until wait_seconds pass; None if none came.

        A thread reply never counts (a post the agent made on its own opens its
        thread), and neither does another app's post or a test user's. A
        transient read error is polled through and appended to errors.
        """
        oldest = f"{since:.6f}"
        deadline = self._clock() + wait_seconds
        while True:
            try:
                found = [m for m in self._history(oldest)
                         if is_bot_message(m, self.bot_user) and is_top_level(m) and marker in str(m.get("text") or "")]
            except SlackAPIError as err:
                if not err.transient:
                    raise
                if errors is not None:
                    errors.append(str(err))
                found = []
            if found:
                return max(found, key=lambda m: ts_value(m.get("ts")) or Decimal(0))
            if self._clock() >= deadline:
                return None
            self._sleep(max(self._poll, HOME_POST_POLL_SECONDS))

    def wall(self) -> float:
        """The wall clock the turn reads, epoch seconds."""
        return self._wall()

    def reply_under(self, post_ts: str, text: str, deadline_seconds: float) -> SlackExchange:
        """Reply in post_ts's thread as the test user, mentioning the bot, and read that
        turn until it settles. The exchange's posts are the bot's replies after the reply,
        so the post itself and anything before the reply in its thread are not the turn's."""
        sent = self.client.call("chat.postMessage", channel=self.channel, thread_ts=post_ts,
                                text=f"<@{self.bot_user}> {text}")
        ex = SlackExchange(ask_ts=str(sent["ts"]))
        return self._await(ex, post_ts, deadline_seconds)

    def _history(self, oldest: str) -> list[dict]:
        messages: list[dict] = []
        cursor = ""
        while True:
            params = {"channel": self.channel, "oldest": oldest, "limit": str(HISTORY_PAGE_LIMIT)}
            if cursor:
                params["cursor"] = cursor
            page = self.client.call("conversations.history", **params)
            messages.extend(page.get("messages") or [])
            cursor = (page.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                return messages

    def _await(self, ex: SlackExchange, root_ts: str, deadline_seconds: float,
               also_marked: str = "") -> SlackExchange:
        """Poll ex's reaction and the bot's posts after ex's ask in root_ts's thread until the
        turn settles.

        also_marked is a continued ask's message (a typed answer's first ask). Its
        reactions never count as ex's own; they hold the turn open while it is in
        flight, and while it still carries the ⏸️ Turn 1 left on it (the gateway
        keeps it until the continuing task draws its first mark), since until
        then the answer has not visibly taken. A ❌ Turn 1 left never lifts, so
        it holds nothing.
        """
        after = ts_value(ex.ask_ts)
        left_by_first = set(self._bot_reactions(also_marked)) if also_marked else set()
        deadline = self._clock() + deadline_seconds
        last_shape: tuple = ()
        quiet_since: float | None = None
        reacting = False
        while self._clock() < deadline:
            self._sleep(self._poll)
            try:
                names = self._bot_reactions(ex.ask_ts)
                continued = set(self._bot_reactions(also_marked)) if also_marked else set()
                ex.posts = [p for p in self._bot_replies(root_ts)
                            if after is None or (ts_value(p.get("ts")) or after) > after]
            except SlackAPIError as err:
                if err.transient:
                    ex.errors.append(str(err))
                    continue
                raise
            if names and not ex.reaction:
                ex.reaction, ex.reaction_seen = names[0], Decimal(str(self._wall()))
            # The ask's own mark stays on beside a blocked mark (the gateway adds
            # it after the ask's), so any settle mark ends the turn.
            reacting = bool(names) and not SETTLE_REACTIONS.intersection(names)
            if also_marked and ((continued and not SETTLE_REACTIONS & continued)
                                or (BLOCKED_REACTION in left_by_first and continued == left_by_first)):
                reacting = True
            shape = tuple((p.get("ts"), (p.get("edited") or {}).get("ts"), p.get("text")) for p in ex.posts)
            if shape != last_shape:
                last_shape, quiet_since = shape, self._clock()
            if ex.posts and not reacting and quiet_since is not None and self._clock() - quiet_since >= self._quiet:
                ex.outcome = "settled"
                return ex
        ex.outcome = "timeout" if ex.posts else "no_reply"
        return ex

    def _bot_reactions(self, ts: str) -> list[str]:
        """Every reaction the bot has on the ask, in Slack's order."""
        message = self.client.call("reactions.get", channel=self.channel, timestamp=ts, full="true").get("message") or {}
        return [str(r.get("name", "")) for r in message.get("reactions") or []
                if self.bot_user in (r.get("users") or [])]

    def _bot_replies(self, ts: str) -> list[dict]:
        messages: list[dict] = []
        cursor = ""
        while True:
            params = {"channel": self.channel, "ts": ts, "limit": str(REPLIES_PAGE_LIMIT)}
            if cursor:
                params["cursor"] = cursor
            page = self.client.call("conversations.replies", **params)
            messages.extend(page.get("messages") or [])
            cursor = (page.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                break
        return [m for m in messages if m.get("ts") != ts and is_bot_message(m, self.bot_user)]


def write_timing(timing: dict) -> None:
    """Write the turn's Slack legs to TIMING_FILE_ENV's path, when set. Best effort."""
    path = os.environ.get(TIMING_FILE_ENV)
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(timing, fh, sort_keys=True)
    except OSError:
        pass
