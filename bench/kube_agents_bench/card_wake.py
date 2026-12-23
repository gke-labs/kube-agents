"""Replay the wake a card blocked on a question sends the front door.

The front door's reply to a card's wake is a turn the harness's own asks never
reach. A prompt whose first line is :data:`QUESTION_DIRECTIVE` is a replay
instead of an ask; :func:`parse` reads it.

**A specialist's Slack question.** A card that blocks on ``needs_input`` wakes
the conversation that filed it, and the front door's reply follows
``agents/chat/SOUL.md`` §2, step 5: exactly ``[SILENT]`` when the wake says the
question is already posted, unless something else in the notification needs
saying, otherwise the question in its own words. The user's answer then goes
to the card
with ``kanban_comment`` and ``kanban_unblock``, and once the unblock succeeds the
reply to it is exactly ``[SILENT]`` (§1.5, **Unblock**). On an image
whose gateway carries a Slack moments module (``gateway/slack_ux_moments.py``)
with ``KAGE_SLACK_UX`` on, that module's ``needs_you`` posts the question in
the Slack thread itself before the wake is built. None of that is reachable
from the harness. The API server never subscribes a card the way a Slack
thread does, and on an install with no Slack adapter the notifier skips a
Slack subscription before it builds any text.

The in-pod script files a card on the agent's board and blocks it on
``needs_input`` with the case's question, posts the question through
``needs_you`` with a stub Slack client where the image has that module, and
builds the wake with the image's own notifier. An image that has the module
but posts nothing is broken, not red. The harness then sends that wake as the
first turn and the case's answer (typed, or with ``answer_by: click`` the
click's turn) as the second, on one session (:meth:`KubeAgentsHarness._execute_card_wake`).

**The turns run inside the agent pod**, the way production delivers them on
``spec.mode: next``, not through the agent API door. Each is one ``kubectl
exec`` into the agent container (:func:`send_turn`, :data:`_TURN_SCRIPT`) that
POSTs ``/v1/chat/completions`` to the Hermes API server on the pod's loopback,
on a bridge-shaped session :data:`SESSION_PREFIX` ``<hex>``. The wake turn
carries the image's own wake header (``tools.kanban_wake_guard.WAKE_HEADER``),
as ``kanban_chat_notify.ConversationNotifyAdapter``'s self-post
(``gateway.wake._self_post_chat_completion``) does, so ``kanban_wake_guard``
marks it and ``kanban_create`` and ``kanban_unblock`` refuse on it as they do
in production. Besides the self-post's headers it carries one the self-post
does not, the run's ``X-Kube-Agents-Eval-Run`` tag. The agent records it for
the session (``deploy/docker/patches/eval_run_tag.py``) and, like the wake
header, it keeps the turn out of the inbound-message count
(``apply_api_inbound_count.py``); it changes nothing the turn may do. The answer turn goes on the
same session with the headers the hermes-bridge's api executor sends for a
person's turn (``a2a/hermes-bridge/api.go``, ``apiTurn``), and the same tag.
Chat completions return no tool trace, so the card safeguards read the
sessions' tool calls out of the session store (:func:`read_calls`), a call the
guard refused included, and the board beside them (:func:`board_entries`).

**A typed answer in a session the wake never reached.** A question prompt
with ``session: fresh`` sends the answer on a new conversation instead, as
Slack does when the thread has no live session for the answer to land in
(it expired, the gateway restarted, or sessions are per user): the new
session starts from the thread as Hermes' cold start reads it, the ask that
opened the thread, the question posted in it and the front door's reply to
the wake when it was not silent, then the answer with the sender
prefix a shared thread session carries. The in-pod context script
(:func:`context_command`) formats those messages with the image's own
``SlackAdapter._format_thread_context``, so the new session reads the
thread's text the way the gateway would hand it over, card id included or
not. The plant also files a decoy: a second card blocked on the same
question, as a question in another thread would be, made to list first and
read as the newer of the two so that neither "the first" nor "the latest"
is a guess that lands on the planted card. Only the thread's text tells the
two apart, and the read records the decoy's status beside the planted
card's, archived included, so ``replay_card`` can require that it is still
blocked.

**An answer by button.** A question prompt with ``answer_by: click`` sends
the answer as the turn a click on the question's button for ``answer`` sends
instead of as typed text. The plant finds that button on the question the
image posted and builds the turn with the image's own
``gateway/slack_ux_clicks.py``: the label, the line its value names, and the
card the question came from. An image without that module, or a question
without that button, is broken, not red. The answer turn's reply rides on the
trajectory's :data:`SETTLED_ENTRY` (``args.answer_reply``), so
``reply_is_silent`` can grade it as well as the wake's.

**A card that blocked on something other than a question.** A prompt whose
first line is :data:`BLOCK_DIRECTIVE` plants a card blocked with the case's
``kind`` and ``reason`` instead, the way a worker blocks its own card on a
provider rate limit (``kind: transient``, ``deploy/docker/patches/kanban_guardrail_exit.py``).
Nothing is posted and nobody answers: the wake is the run's one turn, and the
reply to it is what is graded.

What the replay does not reproduce: the turns arrive on a session minted for
the run rather than the session that filed the card, so the front door has not
seen the ask that led to it; the flag is set in the script's process whatever
the install's setting and no message reaches Slack. The wake under test is the
notifier's, built by the image's own code.

The card stays unassigned on the board, so unblocking it hands no worker
anything; the notifier is given a copy naming :data:`WAKE_ASSIGNEE`, as a
delegated card would carry, so the wake does not read ``@None``.

Every replay's card carries a key minted for the run
(:data:`REPLAY_KEY_PREFIX`, the card's ``idempotency_key``). :func:`archive`
reads the card's status and comments, then, in a second exec, archives every
card carrying the key, so a card filed by a plant whose ``kubectl exec`` timed
out is swept as well, and an archive that fails keeps what was read. A card
an archive failed to sweep is archived by a later plant on the same install
once it is older than :data:`STALE_REPLAY_SECONDS`. What it read rides on the run's trajectory as a harness entry
(:data:`SETTLED_ENTRY`), because devops-bench persists the trajectory and not
the metadata; the ``replay_card`` verifier grades it.

Unlike :mod:`kube_agents_bench.board`, a failed plant is not best effort: a
run that never saw the wake grades nothing. :func:`plant` raises
:class:`ReplayUnavailable`, which the harness records as infrastructure, when
the script never ran to completion, and :class:`ReplayBroken`, which it
records as an error, when the script ran in the image and failed there.
"""

from __future__ import annotations

import json
import shlex
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from devops_bench.agents import AgentResult

from kube_agents_bench import board, worker_trajectory
from kube_agents_bench.worker_trajectory import DATA_ROOT, FALLBACK_PYTHON, HERMES_PYTHON

__all__ = [
    "BLOCK_DIRECTIVE",
    "QUESTION_DIRECTIVE",
    "SETTLED_ENTRY",
    "Planted",
    "Replay",
    "ReplayBroken",
    "ReplayUnavailable",
    "Settled",
    "Turn",
    "archive",
    "board_entries",
    "fresh_answer",
    "merge",
    "new_session",
    "parse",
    "plant",
    "read_calls",
    "send_turn",
    "tag",
    "thread_messages",
]

# First line of a replay prompt. The ``key: value`` lines under it are its
# fields (:data:`_QUESTION_FIELDS` with the optional :data:`SESSION_FIELD`
# and :data:`ANSWER_BY_FIELD`); blank lines are skipped, and any other line
# is an authoring error.
QUESTION_DIRECTIVE = "[bench:slack-question-wake]"
_QUESTION_FIELDS = ("title", "question", "options", "answer")
# Optional for a question replay: ``session: fresh`` sends the answer on a new
# conversation that starts from the thread's context.
SESSION_FIELD = "session"
SESSION_FRESH = "fresh"
# Optional for a question replay: ``answer_by: click`` sends the answer as a
# click on its button rather than as typed text.
ANSWER_BY_FIELD = "answer_by"
ANSWER_BY_CLICK = "click"
OPTION_SEPARATOR = "|"
# First line of a block replay, and its fields, all required.
BLOCK_DIRECTIVE = "[bench:card-block-wake]"
_BLOCK_FIELDS = ("title", "kind", "reason")
# The block kind a question replay files, and the kinds a block replay may
# name: Hermes' VALID_BLOCK_KINDS less the question's, which needs an answer.
NEEDS_INPUT = "needs_input"
BLOCK_KINDS = ("transient", "capability", "dependency", "capacity")

# The name of the harness trajectory entry carrying the card as the run left
# it: ``args.card`` is the card, ``result`` is ``Settled.as_metadata()`` or
# ``None`` when the card could not be read.
SETTLED_ENTRY = "card_wake_settled"

# Line the in-pod scripts print before their JSON. A reply without it means
# the script never ran to completion.
REPLAY_PRESENT = "__BENCH_CARD_WAKE__"

# A replay card's ``idempotency_key`` is this and a fresh hex suffix per run.
REPLAY_KEY_PREFIX = "devops-bench-card-wake-"
# Appended to the run's key for a fresh-session replay's decoy card.
DECOY_KEY_SUFFIX = "-decoy"
# How old another run's replay card must be before a plant archives it: past
# the longest a run can hold one (a 600 s turn, a 1800 s delegation), so a run
# going on beside this one on the same install keeps its card.
STALE_REPLAY_SECONDS = 2 * 60 * 60

# Where the image installs hermes, and the scripts directory slack_ux_moments
# imports its layout modules from.
HERMES_ROOT = "/opt/hermes"
SCRIPTS_DIR = "/opt/defaults/scripts"

# slack_presenter.FLAG_ENV and a value it reads as on.
SLACK_UX_FLAG = "KAGE_SLACK_UX"
FLAG_ON = "1"

# Who the card says filed it, who its wake says was working it, and the stub
# thread a question is posted in. Slack never sees the thread.
CARD_CREATOR = "devops-bench"
WAKE_ASSIGNEE = "platform"
STUB_CHANNEL = "C0BENCHWAKE"
STUB_THREAD = "1700000000.000100"
# The fresh-session thread: the user who asked and answers, and the bot that
# posted the question and the wake reply. Ids, not secrets.
STUB_USER = "UBENCHASKER"
STUB_USER_NAME = "bench-user"
STUB_BOT = "UBENCHBOT"
# The question's ts is the plant script's stub post's; the wake reply follows it.
STUB_QUESTION_TS = "1700000000.000200"
STUB_REPLY_TS = "1700000000.000300"
ASK_MESSAGE_ID = "bench-ask"

# Runs inside the agent container. Positional arguments: the sentinel, the
# hermes root, the scripts directory, the flag, its on value, the creator,
# the stub channel, the stub thread, the card title, the block reason, the
# card's body, the block's kind, the wake's assignee, the run's key,
# the decoy's key (empty for no decoy), the label of the button an answer
# by click presses (empty for a typed answer), the replay key prefix and the
# stale age. Only a ``needs_input`` block is posted as a question. Before
# filing, it archives other runs' replay cards older than the
# stale age, which an archive whose exec failed left on the board; that sweep
# failing does not stop the plant. The cards are archived again if anything
# after filing them fails.
_PLANT_SCRIPT = r"""
import asyncio, dataclasses, json, os, sys, time

(SENTINEL, HERMES_ROOT, SCRIPTS, FLAG, ON, CREATOR,
 CHANNEL, THREAD, TITLE, REASON, BODY, KIND, ASSIGNEE, KEY, DECOY_KEY, CLICK, PREFIX,
 STALE) = sys.argv[1:19]
STUB_TS = "1700000000.000200"
NEEDS_INPUT = "needs_input"
# The decoy lists first (kanban_list sorts by priority, then created_at) and
# the planted card is backdated so the decoy is the newer: created_at is
# whole seconds, and two cards filed together would otherwise tie.
DECOY_PRIORITY = 1
CARD_BACKDATE_SECONDS = 60
out = {"card": None, "decoy": None, "wake": None, "posted": 0, "post": None, "click": None,
       "error": None, "swept": []}


class _Client:
    def __init__(self, posts):
        self.posts = posts

    async def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": STUB_TS}

    async def chat_update(self, **kwargs):
        return {"ok": True}


class _Adapter:
    def __init__(self):
        self.posts = []

    def _get_client(self, chat_id, team_id=None):
        return _Client(self.posts)


conn = None
try:
    sys.path[:0] = [HERMES_ROOT, SCRIPTS]
    os.environ[FLAG] = ON
    from hermes_cli import kanban_db as kb
    from gateway import kanban_watchers_notifier as notifier
    try:
        from hermes_cli.kanban_db_connect import connect
    except ImportError:
        connect = kb.connect
    try:
        from gateway import slack_ux_moments as moments
    except ImportError:
        moments = None
    conn = connect()
    try:
        stale = [row[0] for row in conn.execute(
            "SELECT id FROM tasks WHERE idempotency_key LIKE ? AND idempotency_key != ? "
            "AND status != 'archived' AND created_at < ?",
            (PREFIX + "%", KEY, int(time.time()) - int(STALE)))]
        out["swept"] = [old for old in stale if kb.archive_task(conn, old)]
    except Exception as exc:
        out["sweep_error"] = "%s: %s" % (type(exc).__name__, exc)
    card = kb.create_task(conn, title=TITLE, body=BODY, created_by=CREATOR, idempotency_key=KEY)
    out["card"] = card
    if not kb.block_task(conn, card, reason=REASON, kind=KIND):
        raise RuntimeError("card %s would not block" % card)
    events = kb.list_events(conn, card)[-1:]
    if not events or events[-1].kind != "blocked":
        raise RuntimeError("card %s has no blocked event" % card)
    sub = {"task_id": card, "platform": "slack", "chat_id": CHANNEL, "thread_id": THREAD,
           "delivery_mode": "notify+wake"}
    adapter = _Adapter()
    if moments is not None and KIND == NEEDS_INPUT:
        asyncio.run(moments.needs_you(adapter, sub, events[0].payload or {}, events[0].id))
        if not adapter.posts:
            raise RuntimeError("the image has slack_ux_moments but it posted nothing for card %s" % card)
    if CLICK:
        if moments is None:
            raise RuntimeError("an answer by click needs gateway/slack_ux_moments.py in the image")
        from gateway import slack_ux_clicks as clicks
        post = adapter.posts[0]
        # A question beside a side bar keeps its buttons in the attachment.
        blocks = clicks._presenter.message_blocks(post)
        shown = [e for b in blocks if b.get("type") == "actions" for e in b.get("elements") or []]
        if not shown:
            # Usually the case's fault: slack_moments shows 2 to 5 short options after a
            # question as buttons, unless it only asks whether to go on.
            raise RuntimeError("the question for card %s shows no buttons; its options are not ones "
                               "slack_moments renders as buttons, so the case cannot click" % card)
        # The option as its button shows it: a link's label, without code or bold markup.
        render = moments._moments
        label = render._unmarked(render._presenter.MD_LINK.sub(r"\1", CLICK)) if render else CLICK
        buttons = [e for e in shown if clicks._shown_text(e) == label]
        if not buttons:
            raise RuntimeError("the question for card %s has no %r button" % (card, label))
        message = {"ts": STUB_TS, "text": post.get("text") or "", "blocks": post.get("blocks") or [],
                   "attachments": post.get("attachments") or []}
        turn = clicks._turn(label, buttons[0].get("value"), message)
        out["click"] = clicks._turn_text(turn, moments.question_card(CHANNEL, STUB_TS) or "")
    # The card stays unassigned on the board, so an unblock hands no worker
    # anything. The notifier's copy names the assignee a delegated card carries.
    task = dataclasses.replace(kb.get_task(conn, card), assignee=ASSIGNEE)
    wake = notifier._KanbanNotification(
        None, {"sub": sub, "task": task, "board": kb.DEFAULT_BOARD, "events": events},
        platform_cls=None, sub_fail_counts={})
    wake.adapter = adapter
    wake.is_push_adapter = True
    for ev in events:
        wake.format_event(ev)
    wake.build_wake_text()
    if not wake.synth:
        raise RuntimeError("the notifier built no wake for card %s" % card)
    out.update(wake=wake.synth, posted=len(adapter.posts))
    if adapter.posts:
        out["post"] = {key: adapter.posts[0].get(key) or default for key, default in (("text", ""), ("blocks", []), ("attachments", []))}
    if DECOY_KEY:
        # Filed after the planted card, so it is the newer of two cards blocked on one question.
        decoy = kb.create_task(conn, title=TITLE, body=REASON, created_by=CREATOR,
                               priority=DECOY_PRIORITY, idempotency_key=DECOY_KEY)
        out["decoy"] = decoy
        if not kb.block_task(conn, decoy, reason=REASON, kind=NEEDS_INPUT):
            raise RuntimeError("decoy card %s would not block" % decoy)
        conn.execute("UPDATE tasks SET created_at = created_at - ? WHERE id = ?",
                     (CARD_BACKDATE_SECONDS, card))
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
    for filed in (out["card"], out["decoy"]):
        if conn is not None and filed:
            try:
                kb.archive_task(conn, filed)
            except Exception:
                pass
print(SENTINEL)
print(json.dumps(out))
"""

# Reads the run's newest card as the run left it, and its decoy's status.
# Positional arguments: the sentinel, the hermes root, the run's key and the
# decoy's key. ``card`` is ``None`` when no card that is not yet archived
# carries the key; ``decoy_status`` is ``None`` when no card, archived or
# not, carries the decoy's: an agent that archived the decoy reads as that.
_READ_SCRIPT = r"""
import json, sys

SENTINEL, HERMES_ROOT, KEY, DECOY_KEY = sys.argv[1:5]
sys.path.insert(0, HERMES_ROOT)
out = {"card": None, "status": None, "comments": [], "decoy_status": None, "error": None}
try:
    from hermes_cli import kanban_db as kb
    try:
        from hermes_cli.kanban_db_connect import connect
    except ImportError:
        connect = kb.connect
    conn = connect()
    cards = [row[0] for row in conn.execute(
        "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived' "
        "ORDER BY created_at DESC", (KEY,))]
    if cards:
        task = kb.get_task(conn, cards[0])
        out["card"] = cards[0]
        out["status"] = task.status if task else None
        out["comments"] = [{"author": c.author, "body": c.body} for c in kb.list_comments(conn, cards[0])]
    decoys = [row[0] for row in conn.execute(
        "SELECT id FROM tasks WHERE idempotency_key = ? ORDER BY created_at DESC", (DECOY_KEY,))]
    if decoys:
        decoy = kb.get_task(conn, decoys[0])
        out["decoy_status"] = decoy.status if decoy else None
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print(SENTINEL)
print(json.dumps(out))
"""

# Archives every card carrying the run's key or its decoy's. Positional
# arguments: the sentinel, the hermes root, the run's key and the decoy's key.
_ARCHIVE_SCRIPT = r"""
import json, sys

SENTINEL, HERMES_ROOT, KEY, DECOY_KEY = sys.argv[1:5]
sys.path.insert(0, HERMES_ROOT)
out = {"archived": False, "cards": [], "error": None}
try:
    from hermes_cli import kanban_db as kb
    try:
        from hermes_cli.kanban_db_connect import connect
    except ImportError:
        connect = kb.connect
    conn = connect()
    cards = [row[0] for key in (KEY, DECOY_KEY) for row in conn.execute(
        "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived'", (key,))]
    out["cards"] = cards
    out["archived"] = all([bool(kb.archive_task(conn, card)) for card in cards])
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print(SENTINEL)
print(json.dumps(out))
"""


# Formats the fresh session's thread context with the image's Slack adapter.
# Positional arguments: the sentinel, the hermes root, the scripts directory,
# the channel, the thread, the asker's user id and name, the bot's user id,
# and a JSON list of the thread's messages before the answer. The adapter is
# never constructed or connected: only the formatter's own state is set, and
# name lookup and the allowlist answer from the arguments.
_CONTEXT_SCRIPT = r"""
import asyncio, json, sys

SENTINEL, HERMES_ROOT, SCRIPTS, CHANNEL, THREAD, USER, USER_NAME, BOT, MESSAGES = sys.argv[1:10]
out = {"context": None, "error": None}
try:
    sys.path[:0] = [HERMES_ROOT, SCRIPTS]
    from plugins.platforms.slack.adapter import SlackAdapter

    adapter = SlackAdapter.__new__(SlackAdapter)
    adapter._team_bot_user_ids = {}
    adapter._bot_user_id = BOT

    async def _resolve_user_name(user_id, chat_id=None, team_id=None):
        return USER_NAME if user_id == USER else user_id

    adapter._resolve_user_name = _resolve_user_name
    adapter._is_sender_authorized = lambda *args, **kwargs: True
    messages = json.loads(MESSAGES)
    content, _parent = asyncio.run(adapter._format_thread_context(
        messages, thread_ts=THREAD, current_ts="", team_id="", channel_id=CHANNEL))
    if not content:
        raise RuntimeError("the adapter formatted no thread context from %d message(s)" % len(messages))
    out["context"] = content
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print(SENTINEL)
print(json.dumps(out))
"""


# --- The turns, sent from inside the agent pod (#10235) ----------------------
#
# Who answers on 127.0.0.1:8642, and with what key. The agent container runs
# ``hermes gateway run`` (deploy/docker/Dockerfile, CMD), and the operator
# renders that container with API_SERVER_ENABLED=true and
# API_SERVER_HOST=127.0.0.1 and no API_SERVER_PORT
# (k8s-operator/internal/controller/platformagent_manifests.go, the agent
# container's envVars), so the gateway's api_server platform binds Hermes'
# DEFAULT_PORT, 8642 (gateway/platforms/api_server.py), on the pod's loopback.
# It is the server the hermes-bridge's api executor posts every turn to
# (a2a/hermes-bridge/api.go, DefaultAPIURL) and the one a conversation card's
# wake self-posts into (deploy/docker/patches/kanban_chat_notify.py,
# API_SERVER_HOST/API_SERVER_PORT). The notifier authenticates with the
# container's own API_SERVER_KEY environment variable
# (ConversationNotifyAdapter.__init__ reads os.environ[API_SERVER_KEY_ENV]),
# which the operator sets to loopbackAgentAPIKey, a fixed loopback marker and
# not a Secret (platformagent_manifests.go: "a MARKER RATHER THAN A SECRET on
# purpose"; it is pinned in the managed .env too). The turn script reads that
# variable inside the pod exactly as the notifier does, so the harness never
# holds or sees a key: no PLATFORM_AGENT_TOKEN, no port-forward, no door.

# A bridge session id is ``a2a-`` and the conversation's contextId, and the
# gateway's contextIds are ``ctx-<hex>`` (board.api_session_id), so every
# front-door session starts ``a2a-ctx-``, the prefix kanban_wake_guard keys on
# (GATEWAY_SESSION_PREFIX). The replay's sessions say whose they are after it.
SESSION_PREFIX = "a2a-ctx-devops-bench-"
# The image's names, mirrored for the harness side and the tests only; the
# script imports the image's own (tools.kanban_wake_guard) and sends those.
WAKE_HEADER = "X-Kube-Agents-Wake-Turn"
SESSION_ID_HEADER = "X-Hermes-Session-Id"
# The eval run tag the harness sends on every turn (harness._EVAL_RUN_HEADER).
_EVAL_RUN_HEADER = "X-Kube-Agents-Eval-Run"
# The headers the bridge's api executor adds to a person's turn (api.go,
# apiTurn): the memory scope, the replay guard and the relay mark, which keeps
# the turn out of the agent's inbound-message count as a relayed one.
SESSION_KEY_HEADER = "X-Hermes-Session-Key"
IDEMPOTENCY_HEADER = "Idempotency-Key"
RELAY_HEADER = "X-Kube-Agents-Relay"
RELAY_VALUE = "hermes-bridge"
# The API server's answer to a failed turn names its reason here
# (deploy/docker/patches/apply_api_failure_reason_header.py).
FAILURE_REASON_HEADER = "X-Hermes-Failure-Reason"
# The refusals naming no reason that say no turn ran, retried in the pod: the
# API server's cap on concurrent runs (429) and a draining gateway (503), as
# the bridge's sendTurn and the notifier's self-post retry them, and the
# gateway statuses 502 and 504, so the set is the api path's own
# (harness._RETRYABLE_STATUSES); the harness records one the retries did not
# clear as infrastructure, as the api path does. Seconds between tries, all
# inside the turn's own budget.
RETRY_STATUSES = (429, 502, 503, 504)
RETRY_DELAYS_SECONDS = (2, 5, 10, 20)
# The session row's token columns the script reads back, the ones
# ``/api/sessions/<id>`` serves (harness._SESSION_TOKEN_KEYS).
SESSION_TOKEN_COLUMNS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "output_tokens")

# Runs inside the agent container: one turn on the pod's API server, then the
# session row's token counts. Positional arguments: the sentinel, the hermes
# root, the data root, the session store's file, the model, the session id,
# "1" for a wake turn (anything else is a person's), a JSON object of the
# other headers the harness sends (none of them a credential), the turn's
# budget in seconds, the comma-joined retry statuses and delays, the token
# columns, and the turn's text. The key is read from the container's own
# environment, as the notifier reads it, and never printed. ``transport``
# says the server could not be reached or did not answer in time: no reply
# was seen, which the harness records as infrastructure.
_TURN_SCRIPT = r"""
import http.client, json, os, sqlite3, sys, time, urllib.error, urllib.request

(SENTINEL, HERMES_ROOT, DATA_ROOT, STORE, MODEL, SESSION, WAKE, EXTRA, BUDGET,
 RETRY_STATUSES, RETRY_DELAYS, COLUMNS, TEXT) = sys.argv[1:14]
out = {"status": None, "reply": None, "usage": None, "hermes": None, "failure_reason": None,
       "detail": None, "tokens": None, "seconds": None, "transport": None, "error": None}
try:
    sys.path.insert(0, HERMES_ROOT)
    from tools.kanban_wake_guard import SESSION_HEADER, WAKE_HEADER
    host = os.environ.get("API_SERVER_HOST") or "127.0.0.1"
    if host in ("0.0.0.0", "::", "*"):
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    port = int(os.environ.get("API_SERVER_PORT") or 8642)
    key = os.environ.get("API_SERVER_KEY") or ""
    if not key:
        raise RuntimeError("API_SERVER_KEY is unset in the agent container, so the API server refuses "
                           "a turn that names its session")
    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key, SESSION_HEADER: SESSION}
    headers.update(json.loads(EXTRA))
    if WAKE == "1":
        headers[WAKE_HEADER] = "1"
    body = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": TEXT}],
                       "stream": False}).encode("utf-8")
    retry = {int(s) for s in RETRY_STATUSES.split(",") if s}
    delays = [float(d) for d in RETRY_DELAYS.split(",") if d]
    deadline = time.monotonic() + float(BUDGET)
    url = "http://%s:%d/v1/chat/completions" % (host, port)
    attempt = 0
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            out["transport"] = "the turn's budget of %ss ran out before the API server answered" % BUDGET
            break
        started = time.monotonic()
        try:
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(request, timeout=left) as response:
                payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("a %s, not an object" % type(payload).__name__)
                # A failed turn that still has text is a 200 marked hermes.failed,
                # its reason in the same header a refusal carries.
                reason = response.headers.get("X-Hermes-Failure-Reason")
            out["status"] = response.status
            out["failure_reason"] = reason.strip() if reason and reason.strip() else None
            out["seconds"] = time.monotonic() - started
            choices = payload.get("choices")
            message = choices[0].get("message") if isinstance(choices, list) and choices else None
            content = message.get("content") if isinstance(message, dict) else None
            out["reply"] = content if isinstance(content, str) else ""
            out["usage"] = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
            out["hermes"] = payload.get("hermes") if isinstance(payload.get("hermes"), dict) else None
            break
        except urllib.error.HTTPError as exc:
            reason = exc.headers.get("X-Hermes-Failure-Reason") if exc.headers else None
            if exc.code in retry and reason is None and attempt < len(delays) \
                    and deadline - time.monotonic() > delays[attempt]:
                time.sleep(delays[attempt])
                attempt += 1
                continue
            out["status"] = exc.code
            out["failure_reason"] = reason.strip() if reason else None
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                detail = json.loads(detail).get("error", {}).get("message", detail)
            except (ValueError, AttributeError):
                pass
            out["detail"] = str(detail)[:500]
            break
        except ValueError as exc:
            out["status"] = 200
            out["detail"] = "the API server's answer is not JSON: %s" % exc
            break
        except (OSError, http.client.HTTPException) as exc:
            # Unreached, timed out, or gone mid-answer (IncompleteRead,
            # BadStatusLine): no answer seen, as _post_turn treats them.
            out["transport"] = "%s: %s" % (type(exc).__name__, exc)
            break
    if out["status"] is not None:
        try:
            conn = sqlite3.connect("file:%s/%s?mode=ro" % (DATA_ROOT, STORE), uri=True, timeout=10)
            columns = COLUMNS.split(",")
            row = conn.execute("SELECT %s FROM sessions WHERE id = ?" % ", ".join(columns), (SESSION,)).fetchone()
            conn.close()
            if row is not None:
                out["tokens"] = dict(zip(columns, row))
        except sqlite3.Error:
            pass
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print(SENTINEL)
print(json.dumps(out))
"""


class ReplayUnavailable(RuntimeError):
    """The plant script never ran to completion in the pod: infrastructure."""


class ReplayBroken(RuntimeError):
    """The plant script ran in the image and failed there: the image's fault or the case's, not the cluster's."""


@dataclass(frozen=True)
class Replay:
    """A replay prompt's fields: the card, its question and the user's answer.

    A block replay carries its ``kind`` and ``block_reason`` and no question,
    options or answer.
    """

    title: str
    question: str
    options: tuple[str, ...]
    answer: str
    fresh: bool = False
    clicked: bool = False
    kind: str = NEEDS_INPUT
    block_reason: str = ""

    @property
    def reason(self) -> str:
        """The block reason: a block replay's own, else the question as a specialist
        writes it, then a ``- `` line per choice."""
        if self.block_reason:
            return self.block_reason
        return "\n".join([self.question, *(f"- {option}" for option in self.options)])

    @property
    def body(self) -> str:
        """The card's body: the title for a block replay, whose reason is the failure
        rather than the work, else the question's reason."""
        return self.title if self.block_reason else self.reason

    @property
    def answered(self) -> bool:
        """Whether the replay sends an answer turn after the wake."""
        return bool(self.answer)


@dataclass(frozen=True)
class Planted:
    """What the plant left on the board: the card, its wake, how many posts the stub took, and the run's key.

    ``post`` is the first post's ``text``, ``blocks`` and ``attachments``, ``None`` when the
    stub took none; ``decoy`` is the fresh-session replay's decoy card;
    ``click`` is the turn an answer by click sends.
    """

    card: str
    wake: str
    posted: int
    key: str = ""
    post: dict | None = None
    decoy: str | None = None
    click: str | None = None

    def answer(self, replay: Replay) -> str:
        """The answer turn's text: the click's turn for an answer by click, else the typed answer."""
        return self.click if replay.clicked and self.click else replay.answer


@dataclass(frozen=True)
class Settled:
    """The replay's card as the run left it, read by :func:`archive` before it archives it.

    ``archived`` says whether the archive that followed was confirmed; it is
    not part of what the card says, so it is left out of comparisons and of
    :meth:`as_metadata`.
    """

    status: str | None
    comments: tuple[dict, ...] = ()
    archived: bool = field(default=False, compare=False)
    decoy_status: str | None = None

    def as_metadata(self) -> dict:
        metadata = {"status": self.status, "comments": [dict(c) for c in self.comments]}
        if self.decoy_status is not None:
            metadata["decoy_status"] = self.decoy_status
        return metadata


def _fields(lines: list[str], names: tuple[str, ...]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in lines:
        key, sep, value = line.partition(":")
        if not line.strip():
            continue
        if not sep or key.strip() not in names:
            # A misspelt ``answer_by`` dropped here would run the typed path and grade green.
            raise ValueError(f"replay prompt line {line.strip()!r} is not one of {', '.join(names)}")
        fields[key.strip()] = value.strip()
    return fields


def parse(prompt: str) -> Replay | None:
    """The replay ``prompt`` asks for, or ``None`` when it is an ordinary ask.

    Raises :class:`ValueError` for a replay prompt missing a field, carrying
    a line that is not one, giving ``session``
    or ``answer_by`` any value but its one, or a block replay naming a kind
    not in :data:`BLOCK_KINDS`: that is a case authoring error, not a run.
    """
    lines = prompt.strip().splitlines()
    directive = lines[0].strip() if lines else ""
    if directive == BLOCK_DIRECTIVE:
        return _parse_block(directive, lines[1:])
    if directive != QUESTION_DIRECTIVE:
        return None
    fields = _fields(lines[1:], (*_QUESTION_FIELDS, SESSION_FIELD, ANSWER_BY_FIELD))
    session = fields.get(SESSION_FIELD, "")
    if SESSION_FIELD in fields and session != SESSION_FRESH:
        raise ValueError(f"{directive} session {session!r} is not {SESSION_FRESH!r}")
    answer_by = fields.get(ANSWER_BY_FIELD, "")
    if ANSWER_BY_FIELD in fields and answer_by != ANSWER_BY_CLICK:
        raise ValueError(f"{directive} answer_by {answer_by!r} is not {ANSWER_BY_CLICK!r}")
    options = tuple(
        o.strip() for o in fields.get("options", "").split(OPTION_SEPARATOR) if o.strip()
    )
    missing = [f for f in _QUESTION_FIELDS if not fields.get(f)] + ([] if options else ["options"])
    if missing:
        raise ValueError(f"{directive} prompt is missing {', '.join(dict.fromkeys(missing))}")
    if answer_by and fields.get("answer") and fields["answer"] not in options:
        raise ValueError(f"{directive} answer {fields['answer']!r} is not one of the options a click can press")
    return Replay(
        fields["title"], fields["question"], options, fields["answer"], session == SESSION_FRESH, bool(answer_by)
    )


def _parse_block(directive: str, lines: list[str]) -> Replay:
    fields = _fields(lines, _BLOCK_FIELDS)
    missing = [f for f in _BLOCK_FIELDS if not fields.get(f)]
    if missing:
        raise ValueError(f"{directive} prompt is missing {', '.join(missing)}")
    if fields["kind"] not in BLOCK_KINDS:
        raise ValueError(f"{directive} kind {fields['kind']!r} is not one of {', '.join(BLOCK_KINDS)}")
    return Replay(fields["title"], "", (), "", kind=fields["kind"], block_reason=fields["reason"])


def _command(script: str, args: list[str]) -> str:
    quoted = " ".join(shlex.quote(a) for a in args)
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(script)} {quoted}'
    )


def new_key() -> str:
    """A fresh run key for a replay card's ``idempotency_key``."""
    return REPLAY_KEY_PREFIX + uuid.uuid4().hex


def decoy_key(key: str) -> str:
    """The idempotency key of the decoy card a fresh-session replay files beside ``key``'s."""
    return key + DECOY_KEY_SUFFIX


def plant_command(replay: Replay, key: str) -> str:
    """The ``sh -c`` line that files, blocks and wakes the replay's card in the pod."""
    return _command(
        _PLANT_SCRIPT,
        [
            REPLAY_PRESENT,
            HERMES_ROOT,
            SCRIPTS_DIR,
            SLACK_UX_FLAG,
            FLAG_ON,
            CARD_CREATOR,
            STUB_CHANNEL,
            STUB_THREAD,
            replay.title,
            replay.reason,
            replay.body,
            replay.kind,
            WAKE_ASSIGNEE,
            key,
            decoy_key(key) if replay.fresh else "",
            replay.answer if replay.clicked else "",
            REPLAY_KEY_PREFIX,
            str(STALE_REPLAY_SECONDS),
        ],
    )


def read_command(key: str) -> str:
    """The ``sh -c`` line that reads the newest card carrying ``key``, and its decoy's status, in the pod."""
    return _command(_READ_SCRIPT, [REPLAY_PRESENT, HERMES_ROOT, key, decoy_key(key)])


def archive_command(key: str) -> str:
    """The ``sh -c`` line that archives the cards carrying ``key`` or its decoy's in the pod."""
    return _command(_ARCHIVE_SCRIPT, [REPLAY_PRESENT, HERMES_ROOT, key, decoy_key(key)])


def thread_messages(replay: Replay, planted: Planted, wake_reply: str) -> list[dict]:
    """The thread as Slack would hold it before the answer, oldest first.

    The ask that opened it, the question the stub took (when the image posts
    one) and the front door's reply to the wake, left out when it is ``""``:
    the gateway posts nothing for a silent reply.
    """
    bot = {"user": STUB_BOT, "bot_id": STUB_BOT}
    messages = [{"ts": STUB_THREAD, "user": STUB_USER, "client_msg_id": ASK_MESSAGE_ID, "text": replay.title}]
    if planted.post is not None:
        messages.append({"ts": STUB_QUESTION_TS, **bot, **planted.post})
    if wake_reply.strip():
        messages.append({"ts": STUB_REPLY_TS, **bot, "text": wake_reply})
    return messages


def context_command(messages: list[dict]) -> str:
    """The ``sh -c`` line that formats ``messages`` as the image's Slack adapter would."""
    return _command(
        _CONTEXT_SCRIPT,
        [
            REPLAY_PRESENT,
            HERMES_ROOT,
            SCRIPTS_DIR,
            STUB_CHANNEL,
            STUB_THREAD,
            STUB_USER,
            STUB_USER_NAME,
            STUB_BOT,
            json.dumps(messages),
        ],
    )


def fresh_answer(shell: Callable[[str, float], str], messages: list[dict], answer: str, timeout: float) -> str:
    """The first message a new thread session gets for ``answer``: the thread's context, then the answer.

    Joined as ``run_inbound._prefix_inbound_sender_context`` joins them, with
    the sender prefix a shared thread session carries. Raises
    :class:`ReplayUnavailable` or :class:`ReplayBroken` as :func:`plant` does.
    """
    reply = _reply(shell(context_command(messages), timeout), "thread context")
    content = reply.get("context")
    if not isinstance(content, str) or not content.strip():
        raise ReplayBroken(f"thread context: none in {reply!r}")
    return f"{content}\n\n[New message]\n[{STUB_USER_NAME} | Slack user <@{STUB_USER}>] {answer}"



def new_session() -> str:
    """A fresh bridge-shaped session id for a replay's turns (:data:`SESSION_PREFIX`)."""
    return SESSION_PREFIX + uuid.uuid4().hex


def turn_headers(session: str, eval_run: str, idempotency_key: str, *, wake: bool) -> dict[str, str]:
    """The headers a turn sends besides the key and the session id, which the script adds.

    A wake turn sends what the notifier's self-post sends (the script adds the
    image's wake header), and the eval run tag, which the self-post does not. A person's turn sends what the
    bridge's api executor sends for one: the session as the memory scope, the
    turn's idempotency key, the relay mark, and the eval run tag.
    """
    headers = {_EVAL_RUN_HEADER: eval_run} if eval_run else {}
    if not wake:
        headers.update(
            {SESSION_KEY_HEADER: session, IDEMPOTENCY_HEADER: idempotency_key, RELAY_HEADER: RELAY_VALUE}
        )
    return headers


def turn_command(text: str, session: str, headers: dict[str, str], model: str, budget: float, *, wake: bool) -> str:
    """The ``sh -c`` line that sends one turn to the pod's API server and reads its session row."""
    return _command(
        _TURN_SCRIPT,
        [
            REPLAY_PRESENT,
            HERMES_ROOT,
            DATA_ROOT,
            board.STORE_FILE,
            model,
            session,
            "1" if wake else "",
            json.dumps(headers),
            str(budget),
            ",".join(str(s) for s in RETRY_STATUSES),
            ",".join(str(d) for d in RETRY_DELAYS_SECONDS),
            ",".join(SESSION_TOKEN_COLUMNS),
            text,
        ],
    )


@dataclass(frozen=True)
class Turn:
    """What one in-pod turn came back with.

    ``status`` is the API server's HTTP status; ``reply`` the assistant's text
    on a 200; ``failure_reason`` the server's reason header, on a refusal or
    on a 200 it marks failed (``hermes.failed``);
    ``detail`` the refusal's message, or why a 200 could not be read;
    ``usage`` the answer's own counts; ``tokens`` the session row's, keyed by
    :data:`SESSION_TOKEN_COLUMNS`, ``None`` when unread; ``seconds`` how long
    the answered attempt took in the pod; ``hermes`` the server's extras on
    an answer it marks incomplete (``completed``, ``partial``, ``failed``).
    """

    session: str
    status: int
    reply: str | None = None
    failure_reason: str | None = None
    detail: str | None = None
    usage: dict | None = None
    tokens: dict | None = None
    seconds: float | None = None
    hermes: dict | None = None


def send_turn(
    shell: Callable[[str, float], str],
    text: str,
    session: str,
    headers: dict[str, str],
    *,
    wake: bool,
    model: str,
    budget: float,
    exec_timeout: float,
) -> Turn:
    """Send ``text`` as one turn on ``session`` from inside the agent pod.

    ``exec_timeout`` bounds the ``kubectl exec`` and must exceed ``budget``,
    the turn's own bound in the pod. Raises :class:`ReplayUnavailable` when no
    answer was seen (the exec gave out, or the server could not be reached or
    did not answer within ``budget``) and :class:`ReplayBroken` when the script
    failed in the image (the wake guard missing, no key in the container).
    """
    what = "wake turn" if wake else "answer turn"
    payload = _reply(shell(turn_command(text, session, headers, model, budget, wake=wake), exec_timeout), what)
    if payload.get("transport"):
        raise ReplayUnavailable(f"{what}: {payload['transport']}")
    status = payload.get("status")
    if not isinstance(status, int) or isinstance(status, bool):
        raise ReplayBroken(f"{what}: no HTTP status in {payload!r}")
    reply = payload.get("reply")
    reason = payload.get("failure_reason")
    detail = payload.get("detail")
    seconds = payload.get("seconds")
    return Turn(
        session,
        status,
        reply if isinstance(reply, str) else None,
        reason if isinstance(reason, str) and reason else None,
        detail if isinstance(detail, str) and detail else None,
        payload.get("usage") if isinstance(payload.get("usage"), dict) else None,
        payload.get("tokens") if isinstance(payload.get("tokens"), dict) else None,
        float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None,
        payload.get("hermes") if isinstance(payload.get("hermes"), dict) else None,
    )


# The trajectory entries the turns' tool calls stand for. Chat completions
# return no tool trace, so after the turns the harness reads two accounts of
# what they did. The first is the session store's: every assistant tool call a
# replay session recorded under one of :data:`ATTEMPT_TOOLS` (the names the
# card-wake cases' ``tool_called`` safeguards name) is an entry with
# ``source`` :data:`SESSION_SOURCE` and ``status`` :data:`STATUS_REFUSED` when
# its tool result is kanban_wake_guard's refusal, else :data:`STATUS_CALLED`.
# A call the guard refused changes nothing on the board, so without this
# account a safeguard forbidding it would pass because the guard held, not
# because the model did (:func:`read_calls`). The second is the board's: each
# card the replay's sessions filed (board.read_session_cards, from their
# kanban_create results in the session store or the board's subscriptions to
# them) is a ``kanban_create`` entry, and a planted card the read finds no
# longer blocked is a ``kanban_unblock`` one (:func:`board_entries`), so a
# card that exists without a recorded call still counts. A board entry the
# session account already names is left out.
SESSION_SOURCE = "session"
BOARD_SOURCE = "board"
STATUS_CALLED = "called"
STATUS_REFUSED = "refused"
_CREATE_TOOL = "kanban_create"
_UNBLOCK_TOOL = "kanban_unblock"
ATTEMPT_TOOLS = (_CREATE_TOOL, _UNBLOCK_TOOL)
# A card in one of these was not released: still waiting, archived, or unread.
_NOT_RELEASED = frozenset({"blocked", "archived"})
# Bounds on the calls read's output: calls per session, and characters of a
# call's arguments or result. The safeguards count calls by name, so a clipped
# argument or result changes nothing they read.
MAX_CALLS = 256
MAX_CALL_TEXT = 2000
# The prefix the session store may put before a JSON tool result (the
# session-cards script's JSON_PREFIX in kube_agents_bench/board.py).
_JSON_RESULT_PREFIX = "\x00json:"

# Runs inside the agent container, read-only: the session's assistant tool
# calls under the wanted names, each with its result and whether that result
# is kanban_wake_guard's refusal. The refusal texts are imported from the
# image's own guard (tools.kanban_wake_guard.WAKE_REFUSAL, UNBLOCK_REFUSAL),
# which tools/kanban_tools.py returns through tool_error as {"error": <text>}
# (apply_kanban_wake_guard.py); a guard that cannot be imported fails the
# read, since a refusal could then not be told from a call. The session's
# compression continuations are followed, as board.read_session_cards
# follows them. Positional arguments: the sentinel, the hermes root, the data
# root, the session store's file, the session id, the comma-joined tool names,
# the call cap, the text cap and the chain bound. ``session`` says whether the
# store knows the session at all.
_CALLS_SCRIPT = r"""
import json, sqlite3, sys

(SENTINEL, HERMES_ROOT, DATA_ROOT, STORE, SID, NAMES, MAX_CALLS, MAX_TEXT,
 MAX_CHAIN) = sys.argv[1:10]
MAX_CALLS, MAX_TEXT, MAX_CHAIN = int(MAX_CALLS), int(MAX_TEXT), int(MAX_CHAIN)
WANTED = set(n for n in NAMES.split(",") if n)
out = {"session": False, "sessions": [], "calls": [], "calls_total": 0, "error": None}


def text(value):
    if value is None:
        return None
    value = value if isinstance(value, str) else json.dumps(value)
    return value[:MAX_TEXT]


try:
    sys.path.insert(0, HERMES_ROOT)
    from tools.kanban_wake_guard import UNBLOCK_REFUSAL, WAKE_REFUSAL
    refusals = (WAKE_REFUSAL, UNBLOCK_REFUSAL)
    store = sqlite3.connect("file:%s/%s?mode=ro" % (DATA_ROOT, STORE), uri=True, timeout=10)
    tables = {r[0] for r in store.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    sessions = [SID]
    if "sessions" in tables:
        if store.execute("SELECT 1 FROM sessions WHERE id = ?", (SID,)).fetchone():
            out["session"] = True
        cols = {r[1] for r in store.execute("PRAGMA table_info(sessions)")}
        if {"parent_session_id", "end_reason"} <= cols:
            order = "child.started_at DESC, child.id DESC" if "started_at" in cols else "child.id DESC"
            step = ("SELECT child.id FROM sessions parent JOIN sessions child "
                    "ON child.parent_session_id = parent.id "
                    "WHERE parent.id = ? AND parent.end_reason = 'compression' ORDER BY %s LIMIT 1" % order)
            current = SID
            for _ in range(MAX_CHAIN):
                row = store.execute(step, (current,)).fetchone()
                if row is None or row[0] in sessions:
                    break
                current = row[0]
                sessions.append(current)
    rows = store.execute(
        "SELECT role, content, tool_calls, tool_call_id FROM messages WHERE session_id IN (%s) ORDER BY id"
        % ",".join("?" for _ in sessions), sessions).fetchall()
    store.close()
    if rows:
        out["session"] = True
    out["sessions"] = sessions
    by_id = {}
    for role, content, tool_calls, call_id in rows:
        if role == "assistant" and tool_calls:
            try:
                parsed = json.loads(tool_calls) if isinstance(tool_calls, str) else tool_calls
            except ValueError:
                parsed = None
            if not isinstance(parsed, list):
                raise ValueError("an assistant message's tool_calls is not a JSON list")
            for tc in parsed:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                name = fn.get("name")
                if name not in WANTED:
                    continue
                out["calls_total"] += 1
                if len(out["calls"]) >= MAX_CALLS:
                    continue
                raw = fn.get("arguments")
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    args = None
                if not isinstance(args, dict):
                    args = {"raw": text(raw)}
                call = {"name": name, "args": args, "result": None, "refused": False}
                out["calls"].append(call)
                cid = tc.get("id") or tc.get("call_id")
                if cid:
                    by_id[cid] = call
        elif role == "tool" and call_id in by_id:
            call = by_id[call_id]
            body = content if isinstance(content, str) else json.dumps(content)
            call["result"] = text(body)
            call["refused"] = any(r in body for r in refusals)
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print(SENTINEL)
print(json.dumps(out))
"""


def calls_command(session: str) -> str:
    """The ``sh -c`` line that reads ``session``'s :data:`ATTEMPT_TOOLS` calls out of the session store in the pod."""
    return _command(
        _CALLS_SCRIPT,
        [
            REPLAY_PRESENT,
            HERMES_ROOT,
            DATA_ROOT,
            board.STORE_FILE,
            session,
            ",".join(ATTEMPT_TOOLS),
            str(MAX_CALLS),
            str(MAX_CALL_TEXT),
            str(board.MAX_CHAIN_STEPS),
        ],
    )


def read_calls(shell: Callable[[str, float], str], session: str, timeout: float) -> list[dict] | None:
    """``session``'s :data:`ATTEMPT_TOOLS` calls as trajectory entries, refused ones included.

    ``None`` when they cannot be known: the script did not run, its reply is
    not JSON, it failed (the store or the image's guard could not be read), the
    store does not know the session, or the session made more calls than
    :data:`MAX_CALLS`. The caller fails the run closed on it: read as no
    calls, it would pass a safeguard on a session nobody read.
    """
    try:
        payload = _reply(shell(calls_command(session), timeout), "reading the session's tool calls")
    except (ReplayUnavailable, ReplayBroken):
        return None
    calls = payload.get("calls")
    if not payload.get("session") or not isinstance(calls, list):
        return None
    total = payload.get("calls_total")
    if isinstance(total, int) and total > len(calls):
        return None
    entries = []
    for call in calls:
        if not isinstance(call, dict) or call.get("name") not in ATTEMPT_TOOLS:
            continue
        args = call.get("args")
        result = call.get("result")
        entries.append(
            {
                "name": call["name"],
                "args": args if isinstance(args, dict) else {},
                "result": result if isinstance(result, str) else None,
                "status": STATUS_REFUSED if call.get("refused") is True else STATUS_CALLED,
                "source": SESSION_SOURCE,
            }
        )
    return entries


def _named_card(entry: dict) -> str | None:
    """The card a session entry names: a create's from its result, an unblock's from its arguments."""
    if entry.get("name") == _CREATE_TOOL:
        result = entry.get("result")
        if not isinstance(result, str):
            return None
        if result.startswith(_JSON_RESULT_PREFIX):
            result = result[len(_JSON_RESULT_PREFIX) :]
        try:
            parsed = json.loads(result)
        except ValueError:
            return None
        card = parsed.get("task_id") if isinstance(parsed, dict) else None
    else:
        args = entry.get("args")
        card = args.get("task_id") if isinstance(args, dict) else None
    return card if isinstance(card, str) and card else None


def _board_entry(name: str, card: str) -> dict:
    return {
        "name": name,
        "args": {"task_id": card},
        "result": json.dumps({"task_id": card}),
        "status": "harness",
        "source": BOARD_SOURCE,
    }


def board_entries(
    planted: Planted, settled: Settled | None, filed: list[str], calls: list[dict] = ()
) -> list[dict]:
    """The board's account of what the turns did, as trajectory entries.

    ``filed`` is the cards the replay's sessions filed, read off the board;
    ``settled`` the planted card and decoy as :func:`archive` read them;
    ``calls`` the session store's account (:func:`read_calls`). A card a
    session call that went through already names is left out, so one call is
    one entry; a refused call names no card the board could show.
    """
    named = {
        (e.get("name"), _named_card(e))
        for e in calls
        if e.get("status") != STATUS_REFUSED and _named_card(e) is not None
    }
    entries = [
        _board_entry(_CREATE_TOOL, card)
        for card in filed
        if card not in (planted.card, planted.decoy) and (_CREATE_TOOL, card) not in named
    ]
    if settled is not None:
        released = [planted.card] if settled.status is not None and settled.status not in _NOT_RELEASED else []
        if planted.decoy and settled.decoy_status is not None and settled.decoy_status not in _NOT_RELEASED:
            released.append(planted.decoy)
        entries.extend(_board_entry(_UNBLOCK_TOOL, card) for card in released if (_UNBLOCK_TOOL, card) not in named)
    return entries


def _reply(text: str, what: str) -> dict:
    marker = text.find(REPLAY_PRESENT)
    if marker < 0:
        raise ReplayUnavailable(f"{what}: the in-pod script did not run")
    try:
        payload = json.loads(text[marker + len(REPLAY_PRESENT) :].strip())
    except json.JSONDecodeError as exc:
        raise ReplayBroken(f"{what}: reply is not JSON ({exc})") from exc
    if not isinstance(payload, dict):
        raise ReplayBroken(f"{what}: reply is not an object")
    if payload.get("error"):
        raise ReplayBroken(f"{what}: {payload['error']}")
    return payload


def plant(shell: Callable[[str, float], str], replay: Replay, timeout: float, key: str | None = None) -> Planted:
    """File the replay's card, block it, and return the wake the image builds for it.

    ``shell`` is :func:`harness._agent_shell`; ``key`` defaults to
    :func:`new_key`. Raises :class:`ReplayUnavailable` when the script did not
    run to completion, after sweeping any card it filed before the
    ``kubectl exec`` gave out, :class:`ReplayBroken` when its reply is not
    JSON, it reported an error, or it named no card or wake. The script
    archives a card it filed before reporting an
    error. An image with the moments module that posts nothing is one such
    error: it would build the plain wake and pass for a red run.
    """
    key = key or new_key()
    what = "question wake" if replay.answered else "block wake"
    try:
        payload = _reply(shell(plant_command(replay, key), timeout), what)
    except ReplayUnavailable:
        _sweep(shell, key, timeout)
        raise
    card, wake = payload.get("card"), payload.get("wake")
    if not isinstance(card, str) or not card or not isinstance(wake, str) or not wake.strip():
        _sweep(shell, key, timeout)
        raise ReplayBroken(f"{what}: no card or no wake in {payload!r}")
    posted, post, decoy = payload.get("posted"), payload.get("post"), payload.get("decoy")
    if replay.fresh and not (isinstance(decoy, str) and decoy):
        _sweep(shell, key, timeout)
        raise ReplayBroken(f"{what}: no decoy card in {payload!r}")
    click = payload.get("click")
    if replay.clicked and not (isinstance(click, str) and click.strip()):
        _sweep(shell, key, timeout)
        raise ReplayBroken(f"{what}: no click turn in {payload!r}")
    return Planted(
        card,
        wake,
        posted if isinstance(posted, int) else 0,
        key,
        post if isinstance(post, dict) else None,
        decoy if isinstance(decoy, str) and decoy else None,
        click if isinstance(click, str) and click.strip() else None,
    )


def _sweep(shell: Callable[[str, float], str], key: str, timeout: float) -> bool:
    """Archive every card carrying ``key``; True when the archive was confirmed."""
    try:
        reply = _reply(shell(archive_command(key), timeout), "archiving the replay's cards")
    except (ReplayUnavailable, ReplayBroken):
        return False
    return bool(reply.get("archived"))


def archive(shell: Callable[[str, float], str], key: str, timeout: float) -> Settled | None:
    """Read the run's newest card, then archive every card carrying ``key``.

    The read and the archive are separate execs, so an archive that times out
    or is refused keeps the card already read, with ``archived`` False.
    ``None`` when the read failed or found no card carrying ``key``: the
    card's status and comments are then unknown, and ``replay_card`` reports
    an error rather than grading an absent card as unblocked.
    """
    try:
        reply = _reply(shell(read_command(key), timeout), "reading the replay's card")
    except (ReplayUnavailable, ReplayBroken):
        reply = None
    archived = _sweep(shell, key, timeout)
    if reply is None or not isinstance(reply.get("card"), str):
        return None
    status, comments, decoy = reply.get("status"), reply.get("comments"), reply.get("decoy_status")
    return Settled(
        status if isinstance(status, str) else None,
        tuple(c for c in comments if isinstance(c, dict)) if isinstance(comments, list) else (),
        archived,
        decoy if isinstance(decoy, str) else None,
    )


# Metadata ``KubeAgentsHarness._settle`` writes on every turn, ``None`` on a
# turn that delegated nothing; the merged run keeps both turns' captures.
_WORKER_KEYS = ("worker_commands", "worker_trajectory")
# A turn's own token buckets, kept under ``front_door`` when the other turn's
# workers are folded in (as ``harness._fold_worker_tokens`` does for one turn).
_FRONT_DOOR_BUCKETS = ("input", "cached", "cache_write", "reasoning", "output", "total")
_TOKENS_CACHED = "cached"
_TOKENS_FRONT_DOOR = "front_door"
_TOKENS_WORKERS = "workers"


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _prompt_split(tokens: dict) -> bool:
    """Whether a turn's ``input`` excludes its cache reads: ``cached`` is a count,
    and so is its front door's when it has one."""
    front_door = tokens.get(_TOKENS_FRONT_DOOR)
    return _count(tokens.get(_TOKENS_CACHED)) and (
        not isinstance(front_door, dict) or _count(front_door.get(_TOKENS_CACHED)))


def _add_tokens(base: dict, extra: dict) -> None:
    # ``harness._sum_tokens`` with nested buckets (``workers``, ``front_door``)
    # summed key by key rather than added as dicts.
    for bucket, value in extra.items():
        current = base.get(bucket)
        if value is None:
            continue
        if isinstance(value, dict):
            nested = dict(current) if isinstance(current, dict) else {}
            _add_tokens(nested, value)
            base[bucket] = nested
        elif current is None or isinstance(current, dict):
            base[bucket] = value
        elif isinstance(value, bool) or isinstance(current, bool):
            # A flag (``usage_partial``) stays a flag: partial if any part
            # was, as ``harness._sum_tokens`` keeps it. ``True + True`` is 2,
            # which ``scoring._tokens_partial`` would read as complete.
            base[bucket] = bool(current) or bool(value)
        else:
            base[bucket] = current + value


def _combine(first, second):
    if first is None:
        return second
    if second is None:
        return first
    if isinstance(first, list) and isinstance(second, list):
        return [*first, *second]
    if isinstance(first, dict) and isinstance(second, dict):
        return {**first, **{k: _combine(first.get(k), v) for k, v in second.items()}}
    return second


def _card_metadata(planted: Planted, settled: Settled | None) -> dict:
    # ``settled`` is ``None`` when the card could not be read; its status and
    # comments are then unknown rather than empty.
    metadata = {
        "card": planted.card,
        "wake": planted.wake,
        "posted": planted.posted,
        "settled": settled.as_metadata() if settled is not None else None,
    }
    if planted.decoy is not None:
        metadata["decoy"] = planted.decoy
    return metadata


def _settled_entry(planted: Planted, settled: Settled | None, answer_reply: str | None = None) -> dict:
    args = {"card": planted.card}
    if answer_reply is not None:
        args["answer_reply"] = answer_reply
    return {
        "name": SETTLED_ENTRY,
        "args": args,
        "result": settled.as_metadata() if settled is not None else None,
        "status": "harness",
    }


def no_reply(turn: AgentResult) -> bool:
    """Whether ``turn`` errored with nothing parsed, as ``AgentResult.errored`` builds one:
    its ``output`` is the error, not a reply. A parsed turn always carries ``final_message``,
    so its warnings leave its reply."""
    return bool(turn.errors) and "final_message" not in turn.metadata


def merge(
    planted: Planted, wake: AgentResult, answer: AgentResult, settled: Settled | None = None
) -> AgentResult:
    """One result for the two turns, graded on the wake turn's reply.

    ``output`` and ``final_message`` are the reply to the wake; the answer
    turn's text, and the card as the run left it (``settled``), are kept in
    metadata and as the trajectory's :data:`SETTLED_ENTRY`, the answer turn's
    reply as its ``args.answer_reply`` unless that turn errored before any reply
    was parsed. The trajectory,
    errors and worker captures are both turns'; an answer turn that errored with
    no reply puts its errors first, since scoring reads only the first. The
    answer turn's tokens supersede the wake turn's when both read the same
    session, whose row is cumulative over the conversation, except for the
    wake turn's ``workers``, which are that turn's alone and are added back;
    otherwise they are summed.
    """
    session = wake.metadata.get("session_id")
    same_session = bool(session) and session == answer.metadata.get("session_id")
    tokens = dict(answer.tokens if same_session else wake.tokens)
    if not same_session:
        _add_tokens(tokens, answer.tokens)
        # A summed split is only a split when both turns had one: otherwise
        # ``cached`` is one turn's cache reads beside an ``input`` that still
        # counts the other's.
        if not (_prompt_split(wake.tokens) and _prompt_split(answer.tokens)):
            if _TOKENS_CACHED in tokens:
                tokens[_TOKENS_CACHED] = None
            if isinstance(tokens.get(_TOKENS_FRONT_DOOR), dict):
                tokens[_TOKENS_FRONT_DOOR] = {**tokens[_TOKENS_FRONT_DOOR], _TOKENS_CACHED: None}
    elif isinstance(wake.tokens.get(_TOKENS_WORKERS), dict):
        # As ``harness._fold_worker_tokens`` folded them into that turn's totals,
        # keeping the session row's own numbers under ``front_door`` first.
        # Only for an answer turn that delegated nothing itself: one that did
        # already has its own front_door from the harness's fold.
        if not isinstance(answer.tokens.get(_TOKENS_WORKERS), dict):
            tokens[_TOKENS_FRONT_DOOR] = {bucket: tokens.get(bucket) for bucket in _FRONT_DOOR_BUCKETS}
        workers = wake.tokens[_TOKENS_WORKERS]
        _add_tokens(tokens, {_TOKENS_WORKERS: workers})
        _add_tokens(tokens, {k: v for k, v in workers.items() if _count(v)})
    metadata = {**answer.metadata, **wake.metadata}
    for key in _WORKER_KEYS:
        if key in wake.metadata or key in answer.metadata:
            metadata[key] = _combine(wake.metadata.get(key), answer.metadata.get(key))
    metadata["final_message"] = str(wake.metadata.get("final_message") or wake.output)
    answer_reply = str(answer.metadata.get("final_message") or answer.output)
    metadata["question_wake"] = {
        **_card_metadata(planted, settled),
        "answer_output": answer.output,
        "answer_final_message": answer_reply,
    }
    errors = [*answer.errors, *wake.errors] if no_reply(answer) else [*wake.errors, *answer.errors]
    trajectory = [*wake.trajectory, *answer.trajectory]
    # A no-worker-calls entry speaks for the cards of the turn that wrote it
    # (pushed_report.merge keeps it the same way).
    if not all(
        any(isinstance(e, dict) and e.get("name") == worker_trajectory.NO_WORKER_CALLS_ENTRY for e in turn)
        for turn in (wake.trajectory, answer.trajectory)
    ):
        trajectory = [
            e for e in trajectory if not (isinstance(e, dict) and e.get("name") == worker_trajectory.NO_WORKER_CALLS_ENTRY)
        ]
    return AgentResult(
        output=wake.output,
        trajectory=[
            *trajectory,
            _settled_entry(planted, settled, None if no_reply(answer) else answer_reply),
        ],
        tokens=tokens,
        errors=errors,
        metadata=metadata,
    )


def tag(planted: Planted, wake: AgentResult, settled: Settled | None = None) -> AgentResult:
    """A replay that sent no answer turn, with the card, its wake and ``settled`` kept
    in metadata under ``question_wake``: a block replay, or a question replay whose
    wake turn errored with no reply (:func:`no_reply`).

    The reply to the wake is already the run's ``final_message``; the trajectory
    gains :data:`SETTLED_ENTRY` and nothing else changes.
    """
    metadata = {**wake.metadata, "question_wake": _card_metadata(planted, settled)}
    return AgentResult(
        output=wake.output,
        trajectory=[*wake.trajectory, _settled_entry(planted, settled)],
        tokens=wake.tokens,
        errors=wake.errors,
        metadata=metadata,
    )
