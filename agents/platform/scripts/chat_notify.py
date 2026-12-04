"""Route a proactive chat post through the A2A gateway when the gateway holds the chat backend.

The operator does not render the Hermes chat platform that ``hermes send``
posts through for a backend the A2A gateway consumes: Google Chat and Slack,
each whenever it is enabled. Every caller that posts unprompted (the alert path, the cron
relay, the Cluster Agent reconcile notice, ``send_notification``) would then post
nowhere. The operator names the platforms the gateway now holds, and for the
ones :func:`routed_platforms` picks these callers run
``a2a notify`` instead, which asks the gateway to post to the home channel over
its ``chat.notify`` route.

:func:`command` is the whole switch: it takes the target the callers already
build for ``hermes send --to`` (``platform``, ``platform:chat``, or
``platform:chat:thread``) and returns the argv to run. Both commands print one
JSON object with ``message_id``; ``a2a notify`` adds ``thread_id``, which
:func:`thread_from_response` prefers over deriving the thread from the message
name.

The gateway posts these to the configured home channel (it posts into a
conversation only for a request naming one, which the kanban notifier sends
for a card's report). A target's chat id is therefore not forwarded: a thread names its own space, and a post
with no thread goes to the home channel, which is where a bare platform target
went under ``hermes send`` too.

:func:`conversation_command` is the other route: a post into one gateway
conversation, home channel or not, for a caller that knows the conversation and
its context id (:func:`conversation_route` reads them from what the hermes-bridge
recorded). Onboarding's report goes this way to the conversation that started it.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing

# The variable the operator renders into the agent container when the A2A
# gateway holds the chat backend (platformagent_manifests.go,
# a2aNotifyPlatformEnvVar): every armed platform whose home channel the CR
# sets, and absent when none is. Its value is a list of platform names as
# Hermes spells them, separated by PLATFORM_LIST_SEPARATOR; one name is a list
# of one. routed_platforms() adds a learned Slack channel or Chat space and the
# fallback.
NOTIFY_PLATFORM_ENV = "A2A_NOTIFY_PLATFORM"
# The variable the operator renders whenever the gateway arms its chat.notify
# route, home channel or not (platformagent_a2a_manifests.go,
# a2aNotifyConversationsEnvVar): the platforms whose backends the gateway holds,
# in the same list form.
NOTIFY_CONVERSATIONS_ENV = "A2A_NOTIFY_CONVERSATIONS"
# What separates the platform names in either variable.
PLATFORM_LIST_SEPARATOR = ","
# The platforms NOTIFY_CONVERSATIONS_ENV may name that serve gateway
# conversations and never home posts: the eval inject door's, which the
# operator names only under its eval flag. routed_platforms' every-armed-route
# fallback leaves them out (kanban_chat_notify.CONVERSATION_ONLY_PLATFORMS
# spells the same tuple).
CONVERSATION_ONLY_PLATFORMS = ("inject",)
# The operator projects the home channel it admitted (the CR field, else the
# channel the gateway learned) into a ConfigMap mounted as a directory in the
# agent pod, so a learned channel reaches the pod without a restart. One file
# per platform, the Slack channel id or the Chat space name, or empty; the
# directory is absent on an operator older than the projection and where the
# gateway holds neither platform, and the Chat file alone is absent on an
# operator older than Chat's learn. No env
# override: the agent's own
# .env is loaded into its environment, so a seam there would let a line on
# the writable volume point the readers at a file of its own.
HOME_FILE_DIR = "/etc/kube-agents/chat-home"
HOME_FILE_KEY = "slack_home"
GCHAT_HOME_FILE_KEY = "gchat_home"
# Every platform's file in that directory.
HOME_FILE_KEYS = (HOME_FILE_KEY, GCHAT_HOME_FILE_KEY)
#: The Slack platform name, whose threads go out channel-qualified (command).
SLACK_PLATFORM = "slack"
#: The Teams platform name. A Teams conversation id is "<kind>:<body>"
#: ("19:…" for a channel, group or meeting chat, "a:…" for a personal chat),
#: so it carries the one ":" the <platform>:<chat>:<thread> target splits on,
#: and a Teams thread is the last TEAMS_ID_SEGMENTS segments of a target,
#: whatever a builder put before them (the chat id, which for Teams is the
#: thread's own conversation, or nothing).
TEAMS_PLATFORM = "teams"
TEAMS_ID_SEGMENTS = 2
# What a Teams thread's id carries after its conversation: the post that opened
# it. A personal or group chat has no threads, and the gateway names the chat
# itself as where a post there landed.
TEAMS_THREAD_TOKEN = ";messageid="
# What `a2a notify` needs to reach the bus (a2a/cmd/a2a/main.go, connect): the
# bus URL and an identity, A2A_BUS_USER or the older NATS_USER.
BUS_URL_ENV = "NATS_URL"
BUS_USER_ENVS = ("A2A_BUS_USER", "NATS_USER")
# The CA the CLI trusts the bus by (a2a/lib/tls.go, EnvNATSCAFile). Not read
# here: the Go CLI reads it, so a child that runs `a2a notify` has to be
# handed it, and the MCP env contract test asserts that from this name.
BUS_CA_ENV = "NATS_CA_FILE"
# Where the hermes-bridge records which gateway conversation an `a2a-*` session
# answers (a2a/hermes-bridge/route.go; session_kv_server.py, CONVERSATION_ROUTE_KEY).
SESSION_KV_DB_ENV = "SESSION_KV_DB_PATH"
SESSION_KV_DEFAULT_DB = "/var/lib/kube-agents/session/session_kv.db"
CONVERSATION_ROUTE_KEY = "conversation_route"
SESSION_KV_TIMEOUT_SECONDS = 2.0
# The route's fields (route.go, conversationRoute).
ROUTE_PLATFORM = "platform"
ROUTE_CONVERSATION = "conversation"
ROUTE_CONTEXT = "context_id"
# The bus CLI in the agent image (a2a/cmd/a2a), on PATH.
A2A_CLI = "a2a"
# The Hermes CLI a platform the gateway does not hold posts through.
HERMES_CLI = "hermes"
# The exit status `a2a notify` uses when the gateway did not answer in time: the
# post may or may not have landed, so a caller must not post it again.
NOTIFY_OUTCOME_UNKNOWN = 3
# The exit status `a2a notify` uses when the route is not there right now: no
# gateway subscribed (a roll, or its bind retry), the bus unreachable, or a
# refusal the gateway marks retry (stopping, a record it couldn't read in time).
# Nothing was posted, and waiting may help where retrying a refusal would not.
NOTIFY_ROUTE_UNAVAILABLE = 4
# `a2a notify`'s exit when the gateway refused a home post for want of a home
# channel and kept it for the digest it posts once one is set: nothing posted
# now, nothing lost, so a sender that re-sends on failure treats it as handled.
NOTIFY_KEPT = 5
# The waits before each retry of a send that found the route unavailable, for
# a caller with one shot at the post. They sum past the gateway's longest wait
# between attempts to bind the route (a2a/gateway/notify.go,
# notifyStartRetryMax, 30s), so a gateway that is up again is heard from.
NOTIFY_ROUTE_RETRY_DELAYS_SECONDS = (5, 10, 20)
# How long `a2a notify` waits for the gateway by default (a2a/cmd/a2a/notify.go),
# its own bound on connecting, and a margin: a caller that kills the child
# sooner than their sum turns a post that may have landed into a failure.
NOTIFY_WAIT_SECONDS = 60
NOTIFY_CONNECT_SECONDS = 30
NOTIFY_MARGIN_SECONDS = 15
NOTIFY_SUBPROCESS_TIMEOUT_SECONDS = NOTIFY_WAIT_SECONDS + NOTIFY_CONNECT_SECONDS + NOTIFY_MARGIN_SECONDS
# The `a2a notify --update` key an event alert is posted under, one per alert
# (its event session's id): the gateway edits the message it posted with that
# key, which is how the alert's triage replaces the alert in place through
# the gateway (slack_ux_incident's chat route, which finds the session by the
# alert's thread). Hermes's send has no such key, so a platform the gateway
# does not hold posts as before.
ALERT_UPDATE_FORMAT = "alert-{session}"
# A Google Chat message name and the thread it starts: spaces/S/messages/M.M is
# in thread spaces/S/threads/M when Hermes posted it.
GCHAT_PLATFORM = "google_chat"
# Each platform whose home the gateway can learn, with its projected file, in
# the order learned homes are listed: Chat before Slack (home_platforms).
LEARNED_HOME_FILES = ((GCHAT_PLATFORM, GCHAT_HOME_FILE_KEY), (SLACK_PLATFORM, HOME_FILE_KEY))
GCHAT_MESSAGES_TOKEN = "/messages/"
GCHAT_THREADS_TOKEN = "/threads/"


def alert_update_key(session_id: str) -> str:
    """The ``--update`` key of the alert an event session posted, or "" for no session."""
    return ALERT_UPDATE_FORMAT.format(session=session_id) if session_id else ""


def home_file(key: str = HOME_FILE_KEY) -> tuple[str, bool]:
    """A projected home channel, trimmed, and whether the projection is mounted.

    ``key`` names the platform's file: Slack's by default, ``GCHAT_HOME_FILE_KEY``
    for the Chat space.

    Read on every call: the kubelet refreshes the file in place when the
    operator's projection changes, within about a minute, and no process
    restarts for it. Mounted means the directory is there: the Optional
    volume gives an empty directory until the operator writes the ConfigMap,
    and in that gap the home is still the operator's to say. No directory at
    all is an install where the gateway holds neither Slack nor Chat, or an
    operator older than the projection: ("", False).
    """
    try:
        with open(os.path.join(HOME_FILE_DIR, key), encoding="utf-8") as handle:
            try:
                return handle.read().strip(), True
            except ValueError:
                # Not text: mounted, but no channel to read, as the gateway reads it.
                return "", True
    except OSError:
        return "", os.path.isdir(HOME_FILE_DIR)


def home_file_value(key: str = HOME_FILE_KEY) -> str:
    """The home channel the operator projected into the pod for ``key``'s platform, or "" when none."""
    return home_file(key)[0]


def any_home_file_value() -> bool:
    """Whether the operator projected a home channel into the pod for any platform."""
    return any(home_file_value(key) for key in HOME_FILE_KEYS)


def platform_list(raw: str) -> list[str]:
    """The platform names in a comma-separated env value: stripped, empties dropped, first of a duplicate kept, in order."""
    names: list[str] = []
    for part in raw.split(PLATFORM_LIST_SEPARATOR):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return names


def home_platforms() -> list[str]:
    """The platforms with a home channel the agent can see, or [] when none has one.

    The operator lists every armed route whose home channel the CR sets
    (``A2A_NOTIFY_PLATFORM``, Chat first), and this adds Slack or Chat when the
    gateway holds it and its projected file names a channel the gateway
    learned. A learned home never outranks a configured one: the configured
    platforms come first, then the learned ones, Chat before Slack in each
    group. The enabled-platform resolvers return the routed platforms in this
    order (:func:`in_routed_order`), so a caller that takes one platform stays
    on the configured home.
    """
    listed = platform_list(os.environ.get(NOTIFY_PLATFORM_ENV, ""))
    armed = gateway_platforms()
    learned = [
        platform
        for platform, key in LEARNED_HOME_FILES
        if platform in armed and platform not in listed and home_file_value(key)
    ]
    return [*listed, *learned]


def routed_platforms() -> list[str]:
    """The platforms that get home posts through the gateway, or [] when none does.

    Those are the platforms with a home channel (:func:`home_platforms`). With
    none, home posts go to every armed route (``A2A_NOTIFY_CONVERSATIONS``),
    whose posts the gateway keeps for the digest it posts once a channel is set.
    The rule reads only those two variables and the projected files, so
    every process computes the same list and a learned channel restarts no pod.
    """
    return home_platforms() or [p for p in gateway_platforms() if p not in CONVERSATION_ONLY_PLATFORMS]


def in_routed_order(platforms: list[str]) -> list[str]:
    """``platforms`` with its routed members in :func:`routed_platforms` order, the rest where they were.

    The enabled-platform resolvers walk a fixed platform order, and a caller
    that takes one destination (the alert, the drift digest, the data-volume
    warning) takes the first. This puts the routed members in the order the
    routing rule gives them, so a configured home is taken ahead of a learned
    one. With no routed platform, as on an install the gateway does not serve,
    the list comes back unchanged.
    """
    routed = [name for name in routed_platforms() if name in platforms]
    if len(routed) < 2:
        return list(platforms)
    ordered = iter(routed)
    return [next(ordered) if name in routed else name for name in platforms]


def gateway_platforms() -> list[str]:
    """The platforms whose backends the gateway holds, or [] when it holds none.

    It names every armed route, home channel or not: the platforms whose
    conversations :func:`conversation_command` can post into, and the home-post
    fallback of :func:`routed_platforms`.
    """
    return platform_list(os.environ.get(NOTIFY_CONVERSATIONS_ENV, ""))


def routes(platform: str) -> bool:
    """Whether a post to ``platform`` goes through the gateway's chat.notify route."""
    return platform in routed_platforms()


def bus_unreachable_reason() -> str:
    """Why `a2a notify` cannot reach the bus from this process's env, or "" when it can."""
    if not os.environ.get(BUS_URL_ENV, "").strip():
        return f"{BUS_URL_ENV} is not set"
    if not any(os.environ.get(name, "").strip() for name in BUS_USER_ENVS):
        return f"no bus identity ({' or '.join(BUS_USER_ENVS)})"
    return ""


def conversation_route(session_id: str) -> dict:
    """The gateway conversation ``session_id`` answers, as the hermes-bridge recorded it, or {}.

    Only a route naming a platform, a conversation and its context id is
    returned. The read is read-only and bounded; any failure is {}.
    """
    path = os.environ.get(SESSION_KV_DB_ENV) or SESSION_KV_DEFAULT_DB
    if not session_id or not os.path.exists(path):
        return {}
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=SESSION_KV_TIMEOUT_SECONDS)) as conn:
            row = conn.execute("SELECT metadata FROM session_metadata WHERE session_id = ?", (session_id,)).fetchone()
        route = (json.loads(row[0]) if row and row[0] else {}).get(CONVERSATION_ROUTE_KEY)
    except Exception:  # noqa: BLE001 - an unreadable route is no route
        return {}
    if not isinstance(route, dict):
        return {}
    fields = {key: str(route.get(key) or "").strip() for key in (ROUTE_PLATFORM, ROUTE_CONVERSATION, ROUTE_CONTEXT)}
    return fields if all(fields.values()) else {}


def conversation_command(platform: str, conversation: str, context_id: str, text: str, chat_path: str = "",
                         update: str = "", timeout_s: float = 0) -> list[str]:
    """The argv that posts into a gateway conversation, home channel or not.

    The gateway posts it only while the conversation's session record carries
    ``context_id``. ``chat_path`` names a ``kube-agents.chat/v1`` message file,
    with ``text`` as its fallback; ``update`` edits the message an earlier post
    with the same key left in the conversation.
    """
    argv = [A2A_CLI, "notify", "--platform", platform, "--conversation", conversation, "--context", context_id]
    if chat_path:
        argv += ["--chat-file", chat_path]
    if update:
        argv += ["--update", update]
    if timeout_s > 0:
        argv += ["--timeout", f"{max(1, int(timeout_s))}s"]
    return argv + ["--", text]


def subprocess_timeout(target: str, default: float | None) -> float | None:
    """The kill timeout a caller should give the send for ``target``.

    For a routed platform it is at least what `a2a notify` itself may take, so
    the CLI answers (exit 3 on no answer) before the caller kills it. For any
    other platform it is the caller's ``default``, None included.
    """
    platform = target.partition(":")[0]
    if not routes(platform):
        return default
    return max(default or 0, NOTIFY_SUBPROCESS_TIMEOUT_SECONDS)


def command(target: str, message: str, json_output: bool = True, hermes_bin: str = HERMES_CLI,
            wait_seconds: float | None = None, update: str = "") -> list[str]:
    """The argv that posts ``message`` to ``target``.

    ``target`` is a ``hermes send --to`` target. ``json_output`` asks the
    Hermes path for ``--json``; the gateway path always answers in JSON.
    ``wait_seconds`` bounds how long `a2a notify` waits for the gateway, for a
    caller with a deadline shorter than the CLI's default. ``update`` names the
    message on the gateway path (``a2a notify --update``), so a later notify
    with the same key in the same conversation or home thread edits it; the
    Hermes path has no such key and ignores it.
    """
    platform, _, rest = target.partition(":")
    if not routes(platform):
        argv = [hermes_bin, "send"]
        if json_output:
            argv.append("--json")
        return argv + ["--to", target, message]
    if platform == TEAMS_PLATFORM:
        # "teams:<conversation>:<conversation;messageid=…>" or "teams:<conversation>":
        # the thread is the trailing id; a bare conversation is a home post.
        segments = rest.split(":") if rest else []
        chat, thread = "", (":".join(segments[-TEAMS_ID_SEGMENTS:]) if len(segments) > TEAMS_ID_SEGMENTS else "")
    else:
        chat, _, thread = rest.partition(":")
    argv = [A2A_CLI, "notify", "--platform", platform]
    if wait_seconds is not None:
        argv += ["--timeout", f"{max(1, int(wait_seconds))}s"]
    if update:
        argv += ["--update", update]
    if thread:
        # A Slack thread is a bare ts, which names no channel: it goes out
        # qualified by the target's own channel, and the gateway posts it only
        # when that channel is home. A DM or other channel's thread the Hermes
        # Slack adapter opened is then refused rather than followed up in home.
        if platform == SLACK_PLATFORM and chat:
            thread = f"{chat}/{thread}"
        argv += ["--thread", thread]
    # "--" ends the flags: a report that opens with a bullet, a rule or a
    # negative number is text, not an option, and a message that is exactly
    # "--thread=..." must not redirect the post.
    return argv + ["--", message]


def chat_command(platform: str, thread: str, text: str, chat_path: str, timeout_s: float = 0) -> list[str]:
    """The argv that posts a ``kube-agents.chat/v1`` message through the gateway.

    ``chat_path`` names a file holding the chat message's JSON object; ``text``
    is its fallback, which the gateway posts when it does not lay the message
    out. Only for a platform :func:`routes` sends through the gateway; a
    platform the gateway does not hold posts Block Kit through the broker's
    Slack relay (slack_blocks_post.py).
    """
    argv = [A2A_CLI, "notify", "--platform", platform, "--chat-file", chat_path]
    if thread:
        argv += ["--thread", thread]
    if timeout_s > 0:
        # The CLI's own wait, shorter than the caller's subprocess bound, so
        # an answer that does not come in time ends as the CLI's
        # outcome-unknown exit rather than a killed child.
        argv += ["--timeout", f"{int(timeout_s)}s"]
    return argv + ["--", text]


def outcome_unknown(returncode: int) -> bool:
    """Whether a failed send may still have posted (the gateway did not answer in time)."""
    return returncode == NOTIFY_OUTCOME_UNKNOWN


def route_unavailable(returncode: int) -> bool:
    """Whether a failed send found no route (nothing posted; waiting may help)."""
    return returncode == NOTIFY_ROUTE_UNAVAILABLE


def kept(returncode: int) -> bool:
    """Whether a failed send was kept by the gateway for its digest (nothing posted now; do not re-send)."""
    return returncode == NOTIFY_KEPT


def names_thread(platform: str, thread_id: str) -> bool:
    """Whether ``thread_id`` names a thread a later post can reply into.

    False for an empty id, and for a Teams id with no thread in it: a personal
    or group chat, where a post "on that thread" is a post of its own in the
    chat.
    """
    if not thread_id:
        return False
    return platform != TEAMS_PLATFORM or TEAMS_THREAD_TOKEN in thread_id


def thread_from_response(platform: str, response: dict) -> str:
    """The thread a post landed in, from the command's JSON answer.

    The gateway names it outright. Hermes names only the message, and on Google
    Chat the thread is derived from it the way the callers always have.
    """
    thread = (response or {}).get("thread_id") or ""
    if thread:
        return thread
    message_id = (response or {}).get("message_id") or ""
    if not message_id:
        return ""
    if platform == GCHAT_PLATFORM and GCHAT_MESSAGES_TOKEN in message_id:
        space, message = message_id.split(GCHAT_MESSAGES_TOKEN, 1)
        return f"{space}{GCHAT_THREADS_TOKEN}{message.split('.')[0]}"
    return message_id
