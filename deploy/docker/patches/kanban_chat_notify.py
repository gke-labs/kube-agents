"""Deliver kanban card events to a chat platform the A2A gateway holds, through chat.notify.

Installed into the image at ``/opt/hermes/gateway/kanban_chat_notify.py`` and
wired into ``gateway/kanban_watchers_notifier.py`` by
``deploy/docker/patches/apply_kanban_chat_notify.py``.

The gap
-------
The operator does not render the Hermes Google Chat platform: the A2A
gateway consumes the Chat backend. A card an alert's triage
creates still subscribes to the alert's Google Chat thread
(``kanban_event_routing`` resolves the api_server session to it), and the
notifier only collects subscriptions whose platform has a connected adapter
(``_Collector.active_platforms``). So every such subscription is skipped,
silently, on every tick: no claim, no failure count, no unsubscribe, and the
card's report never reaches the thread.

The fix
-------
The operator names the platforms the gateway holds in ``A2A_NOTIFY_PLATFORM``
and ``A2A_NOTIFY_CONVERSATIONS``, comma-separated lists (the same switches
``agents/platform/scripts/chat_notify.py`` reads); :func:`routed_platforms`
picks the ones that get home posts. For each of those platforms, and only
inside the notifier:

1. :func:`active_platforms` counts it as served, so its subscriptions are
   collected.
2. :func:`resolve` hands delivery a :class:`ChatNotifyAdapter` when no live
   adapter answers for a subscription that names a thread. The stand-in posts
   with ``a2a notify``, which asks the gateway to post into that thread over its
   chat.notify route.
3. :func:`fresh_events` drops, from a claim, events that were already older
   than :data:`STALE_EVENT_SECONDS` when routed delivery first went live, so
   the first rollout does not replay the backlog every skipped subscription
   accumulated; the cursor still advances past them. The moment is kept under
   ``$HERMES_HOME`` (the agent's volume), so this is a one-time skip: an
   outage after the rollout delays events, and drops none.

Two kinds of subscription reach it. An alert's triage card names a thread of
the home channel, which is forwarded as ``--thread``; the gateway posts only
into threads of the home channel, so a thread of another space is refused (and
the notifier drops that subscription after its consecutive-failure limit, as
for any destination that cannot be reached). A card filed in a gateway
conversation (the hermes-bridge's ``a2a-*`` session) names that conversation's
key and context id, recorded by the bridge and swapped in by
``kanban_event_routing``; it is forwarded as ``--conversation`` and
``--context``, and the gateway posts it only into the live conversation whose
session record carries that context. A subscription with no thread (a DM,
or a space as a whole) is not delivered at all: posting it as a new thread in
the home channel would move text meant for one space into another.

When the route is not there (the gateway restarting or stopping, its route
unarmed, the bus unreachable, a record it couldn't read in time: ``a2a notify``
exit 4), :func:`resolve` answers no adapter,
which is upstream's disconnected-adapter path: skipped without a claim and
without spending the failure budget. It learns this from a probe (an empty
notify, which an armed gateway refuses at once) that the collector's pre-claim
authorization runs on its worker thread, and from any send that meets exit
4. An up answer is trusted for :data:`ROUTE_PROBE_TTL_SECONDS`; a down one
holds the route down for :data:`ROUTE_DOWN_BACKOFF_SECONDS` and is probed
again after it. So a send that meets an outage inside that window spends one
unit, and marks the route down for the rest. Without this a gateway roll
would unsubscribe every card with a pending event.

The stand-in is never registered in ``runner.adapters``, so nothing else in the
gateway believes the platform is connected, and it is not offered under
``multiplex_profiles``, where upstream's ``None`` can be a deliberate refusal
rather than an absent adapter. It is a full ``BasePlatformAdapter`` so the
notifier's failure wakes re-enter the creator's thread through
``handle_message``; the runner cannot resolve this adapter mid-turn, so typing,
streaming and tool progress are skipped and only the turn's final reply comes
back, through ``send``. ``edit_message`` is left at the base default
(unsupported), which tells the rolling progress line to post each note anew;
attachments are not posted (there is no file route), and say so in the log.

Chat messages
-------------
The gateway lays a card's post out from a
``kube-agents.chat/v1`` object and composes nothing
(``docs/designs/spec-a2a-payloads.md``, "Card work after the task ends"). The
Block Kit presenters' gateway patches (``slack_ux_status``, ``slack_ux_moments``,
``slack_ux_incident``, ``slack_ux_failure``, ``kanban_progress_lines``) reach a
Slack card through this stand-in as well, and :func:`chat_route` tells them
they can: instead of ``chat.postMessage``/``chat.update`` they compose the same
state into a chat message (``agents/platform/scripts/chat_message.py``) and
hand it to :meth:`ChatNotifyAdapter.send_chat`, with an ``update`` key for a
message that is edited in place (the thread's plan, a card's question, the
alert). :meth:`ChatNotifyAdapter.send` forwards both as ``a2a notify
--chat-file`` and ``--update``; the text stays the fallback, and a gateway that
does not read them posts the text. A failure wake's reply with a Try again
offer (``slack_ux_failure.chat_for``) is laid out the same way. The settled
card's report post also carries ``REPORT_METADATA_KEY`` (``--report``), the
mark the gateway keeps a post by for the reply under it. A completed card's
report whose posted text passes ``kanban_notifier.actionable_report`` also
carries ``--source kanban-triage`` (:func:`stored_card_report`), the source the
gateway keeps that report with and relays on the reply under it. The notifier
stores a ``kanban-triage`` row from the same card's result
(``kanban_notifier.store_incident_report``) when the subscription has a
threaded address and the write succeeds. The two can differ at the edges: an
option past the clip limit, which the result has and the posted text does
not, or a failed store. Either way an ``apply`` under the report is refused,
or acts on the report the person read.
:func:`conversation_ask` reads back the kind of ask the hermes-bridge recorded
on the conversation's route, which the plan's ``mark`` keeps while its cards run.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
import os
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from typing import Any, Dict, Optional

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult

logger = logging.getLogger(__name__)

# The operator's switch (written by platformagent_manifests.go, defined as
# a2aNotifyPlatformEnvVar in platformagent_a2a_manifests.go): every armed
# platform whose home channel the CR sets, separated by
# PLATFORM_LIST_SEPARATOR, and absent when none is. routed_platforms() adds a
# learned Slack channel or Chat space after them, and falls back to every
# armed route (the gateway then keeps a refused post for its digest).
NOTIFY_PLATFORM_ENV = "A2A_NOTIFY_PLATFORM"
# The platforms whose gateway conversations a card can report back to
# (a2aNotifyConversationsEnvVar), in the same list form: every armed route,
# home channel or not.
NOTIFY_CONVERSATIONS_ENV = "A2A_NOTIFY_CONVERSATIONS"
# What separates the platform names in either variable
# (chat_notify.PLATFORM_LIST_SEPARATOR).
PLATFORM_LIST_SEPARATOR = ","
# The operator's projection of the home channel, mounted in the agent pod
# (agents/platform/scripts/chat_notify.py keeps the same names): one file per
# platform, Slack's and Google Chat's.
HOME_FILE_DIR = "/etc/kube-agents/chat-home"
HOME_FILE_KEY = "slack_home"
HOME_FILE_PLATFORM = "slack"
GCHAT_HOME_FILE_KEY = "gchat_home"
GCHAT_HOME_FILE_PLATFORM = "google_chat"
# Each platform whose home the gateway can learn, with its projected file, in
# the order learned homes are listed (chat_notify.LEARNED_HOME_FILES).
LEARNED_HOME_FILES = ((GCHAT_HOME_FILE_PLATFORM, GCHAT_HOME_FILE_KEY), (HOME_FILE_PLATFORM, HOME_FILE_KEY))
# The bus CLI in the agent image, on PATH.
A2A_CLI = "a2a"
# `a2a notify` exit statuses (a2a/cmd/a2a/notify.go): the gateway took the
# request and did not answer (the post may still land, so it is not re-sent),
# and the route is not there right now, including a refusal the gateway marks
# retry (nothing posted).
NOTIFY_OUTCOME_UNKNOWN = 3
NOTIFY_ROUTE_UNAVAILABLE = 4
# The gateway refused a home post for want of a home channel and kept it for
# the digest it posts once one is set: nothing posted now, nothing lost, so
# the send is not retried and spends no failure budget.
NOTIFY_KEPT = 5
# How long `a2a notify` waits for the gateway's answer, passed explicitly so
# the send timeout below can be derived from it.
NOTIFY_WAIT_SECONDS = 60
# The CLI's own bound on connecting (cliTimeout in a2a/cmd/a2a/main.go), and a
# margin for process start and exit.
NOTIFY_CONNECT_SECONDS = 30
NOTIFY_MARGIN_SECONDS = 15
SEND_TIMEOUT_SECONDS = NOTIFY_WAIT_SECONDS + NOTIFY_CONNECT_SECONDS + NOTIFY_MARGIN_SECONDS
# How long a route that answered exit 4 is treated as down. A gateway roll
# (Recreate) is tens of seconds; this keeps the notifier from spending a
# subscription's failure budget on it.
ROUTE_DOWN_BACKOFF_SECONDS = 60
# Events already older than this when routed delivery first went live are
# advanced past without posting: they are the backlog of a subscription nobody
# could deliver, and a completion from days ago posted now is noise, a stale
# failure wake worse.
STALE_EVENT_SECONDS = 6 * 3600
# Where the moment routed delivery first went live is kept: a file under
# $HERMES_HOME, which is on the agent's volume, so a pod restart does not move
# it and the stale skip happens once per install.
HERMES_HOME_ENV = "HERMES_HOME"
ROUTED_SINCE_FILE = "kanban_chat_notify.routed_since"
# The sibling the record is written to first, then renamed over it.
ROUTED_SINCE_TMP_SUFFIX = ".tmp"
# How long an up answer from the route probe is trusted, and how long a probe
# may take. The probe is an empty notify: an armed gateway refuses it at once
# ("text is empty"), and no responders (exit 4) means the route is not there.
# The collector authorizes every routed subscription on every tick, work or
# not, so this bounds the probes an idle install makes.
ROUTE_PROBE_TTL_SECONDS = 300
ROUTE_PROBE_TIMEOUT_SECONDS = 5
# The gateway's conversation-key prefixes (gchatConversationID,
# slackConversationID). A subscription whose thread is one of these was routed
# to a gateway conversation by kanban_event_routing (the hermes-bridge records
# the route), and its chat_id is the session that holds the route, whose
# context id conversation_context reads back: the report is sent with
# --conversation and --context rather than --thread. "inject:" is the eval
# harness's inject door (lib.NotifyPlatformInject): its report goes to
# chat.notify.inject, which the operator grants only on an eval install, and
# resolve serves it only when A2A_NOTIFY_CONVERSATIONS names it; anywhere else
# the bus refuses the publish and the send fails as any refused notify does.
CONVERSATION_KEY_PREFIXES = ("gchat:", "slack:", "teams:", "console:", "inject:")
# The console door's platform (lib.NotifyPlatformConsole). The gateway serves
# its chat.notify route whenever the console runs, so it counts as served
# with no environment variable naming it. Hermes has no console platform, and
# its notifier turns a subscription's platform string into its Platform enum
# before anything here runs, so the name is registered with Hermes's platform
# registry when this module loads (_register_console_platform). Kanban-era:
# the registration goes when kanban does.
CONSOLE_PLATFORM = "console"
CONSOLE_PLATFORM_LABEL = "kube-agents console (chat.notify only)"
# Splits a console card's thread_id into the conversation key and the gateway
# task of the turn that filed it (kanban_event_routing.CONSOLE_THREAD_TASK_SEP),
# which the report names with --reply-to.
CONSOLE_THREAD_TASK_SEP = "#"
# The eval inject door's platform (lib.NotifyPlatformInject). Unlike the
# console's it is served only where A2A_NOTIFY_CONVERSATIONS names it, which
# the operator does only under its eval flag, and it is registered with
# Hermes only then (_register_conversation_platforms). An inject card's thread
# is always "inject:<key>#<task>" (kanban_event_routing.INJECT_PLATFORM), split
# on the last '#', since an inject key may contain one. Conversations only:
# never a home-post route (CONVERSATION_ONLY_PLATFORMS).
INJECT_PLATFORM = "inject"
INJECT_PLATFORM_LABEL = "kube-agents eval inject door (chat.notify only)"
# The platforms that serve gateway conversations and never home posts: left
# out of routed_platforms' every-armed-route fallback, as
# chat_notify.CONVERSATION_ONLY_PLATFORMS leaves them out of its copy.
CONVERSATION_ONLY_PLATFORMS = (INJECT_PLATFORM,)
# The attribute the home stand-in is cached under on the runner, which outlives
# the per-tick collector and the per-delivery notification; resolve suffixes
# the platform name, one slot per platform.
RUNNER_ATTR = "_kage_chat_notify_adapter"
# The Slack platform value, whose home threads go out channel-qualified
# (ChatNotifyAdapter.notify_target).
SLACK_PLATFORM = "slack"
RUNNER_CONVERSATION_ATTR = "_kage_chat_notify_conversation_adapter"
# Where a gateway conversation's route is read back: session-kv's routing
# table, the same database and key kanban_event_routing reads
# (session_kv_server.CONVERSATION_ROUTE_KEY).
SESSION_KV_DB_ENV = "SESSION_KV_DB_PATH"
SESSION_KV_DEFAULT_DB = "/var/lib/kube-agents/session/session_kv.db"
CONVERSATION_ROUTE_KEY = "conversation_route"
SESSION_KV_TIMEOUT_SECONDS = 2.0
# The in-pod API server a conversation card's wake self-posts into, as the
# hermes-bridge's api executor posts its turns (a2a/hermes-bridge/api.go,
# DefaultAPIURL and DefaultAPIModel), with the pod's key.
API_SERVER_HOST = "127.0.0.1"
API_SERVER_PORT = 8642
API_SERVER_MODEL = "model-default"
API_SERVER_KEY_ENV = "API_SERVER_KEY"
# The keys a gateway patch puts a chat message and its update key under in
# send()'s metadata (see "Chat messages" above), and the route record's ask.
CHAT_METADATA_KEY = "kage_chat"
UPDATE_METADATA_KEY = "kage_update"
#: Metadata key marking a conversation post as an ask's answer: the delivered
#: report of the card that settles every card of the ask's plan, its value that
#: plan's update key. Sent as ``a2a notify --answer-to <key>``, so the gateway
#: draws its rating controls on it, under the ask the plan is bound to.
ANSWER_METADATA_KEY = "kage_answer"
#: Metadata key marking a conversation post as a card's report: set by
#: ``kanban_progress_lines._with_answer`` on the settled card's report post
#: alone, never on a progress note, heartbeat, queued or plan line. Sent as
#: ``a2a notify --report``; the gateway keeps only such a post for the reply
#: under it (``a2a/gateway/reports.go``). ``--reply-to`` rides every post into
#: a console thread, so it cannot tell a report from a note.
REPORT_METADATA_KEY = "kage_report"
#: Metadata key marking a report post as a completed card's: set by
#: ``kanban_progress_lines._with_answer`` beside ``REPORT_METADATA_KEY`` when the
#: event is ``completed`` (not a hard-wall block's reason, which is laid out as
#: a report too). ``kanban_notifier.store_incident_report`` stores a row for a
#: completed card's report alone, so only such a post can name the row's source.
COMPLETED_REPORT_METADATA_KEY = "kage_completed_report"
#: The incident source a completed card's actionable report is stored under
#: (``kanban_notifier.store_incident_report``) and the value the card relay
#: sends as ``a2a notify --source`` with ``--report``: the gateway's
#: ``lib.IncidentSourceKanbanTriage`` (a2a/lib/cardsource.go), the one value it
#: keeps a card's report with. A fixed value, never one read from the post or
#: its metadata.
CARD_REPORT_SOURCE = "kanban-triage"
#: The ``a2a notify`` flags a conversation post and its answer ride on.
CONVERSATION_FLAG = "--conversation"
ANSWER_FLAG = "--answer-to"
UPDATE_FLAG = "--update"
REPORT_FLAG = "--report"
#: Sent only by :meth:`ChatNotifyAdapter.send`, with ``REPORT_FLAG``, for a
#: completed card's actionable report (:func:`stored_card_report`); no other
#: ``a2a notify`` caller sends it.
SOURCE_FLAG = "--source"
CONVERSATION_ASK_KEY = "ask"
# The chat message's file for `a2a notify --chat-file`: written mode 0600 by
# tempfile, removed once the command returns.
CHAT_FILE_PREFIX = "kage-chat-"
CHAT_FILE_SUFFIX = ".json"

# routed_since's answer, read or written once per process.
_routed_since: Optional[float] = None


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _chat_ux_platforms() -> tuple:
    """The platforms whose cards the stand-in lays out (kanban_notifier.CHAT_UX_PLATFORMS).

    A stand-in exists only where the gateway serves the platform, so a Google
    Chat one always posts a message the gateway renders. Read when a send
    runs, as the notifier module is elsewhere; an
    image without it lays out Slack's alone, as before.
    """
    try:
        try:
            from gateway import kanban_notifier
        except ImportError:  # Unit tests import the patch modules flat.
            import kanban_notifier
        return tuple(kanban_notifier.CHAT_UX_PLATFORMS)
    except Exception:  # noqa: BLE001 - presentation must not fail a delivery
        return (SLACK_PLATFORM,)


def platform_list(raw: str) -> list:
    """The platform names in a comma-separated env value: stripped, empties dropped, first of a duplicate kept, in order.

    A copy of chat_notify.platform_list, which this patch cannot import.
    """
    names: list = []
    for part in raw.split(PLATFORM_LIST_SEPARATOR):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return names


def _home_file_value(key: str = HOME_FILE_KEY) -> str:
    """The projected home channel in ``key``'s file, trimmed, or "" when there is none."""
    try:
        with open(os.path.join(HOME_FILE_DIR, key), encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, ValueError):
        return ""


def routed_platforms() -> list:
    """The platforms whose home posts the gateway holds, or [] when none.

    The operator lists every armed route whose home channel the CR sets, Chat
    first, and this adds Slack or Chat when the gateway holds it and its
    projected file names a channel the gateway learned. A learned home never
    outranks a configured one: configured platforms first, then learned ones,
    Chat before Slack in each group. With no platform left with a home, home
    posts go to every armed route, whose posts the gateway keeps for its
    digest. The rule reads only the two variables and the files, so it gives
    the same list as chat_notify.routed_platforms, which this patch cannot
    import.
    """
    listed = platform_list(os.environ.get(NOTIFY_PLATFORM_ENV, ""))
    armed = conversation_platforms()
    learned = [
        platform
        for platform, key in LEARNED_HOME_FILES
        if platform in armed and platform not in listed and _home_file_value(key)
    ]
    return [*listed, *learned] or [p for p in armed if p not in CONVERSATION_ONLY_PLATFORMS]


def routes(platform: Any) -> bool:
    """Whether ``platform`` (an enum or a string) is one whose home posts the gateway holds."""
    name = str(getattr(platform, "value", platform) or "").lower()
    return bool(name) and name in routed_platforms()


def conversation_platforms() -> list:
    """The platforms whose gateway conversations cards report back to, or [] when none."""
    return platform_list(os.environ.get(NOTIFY_CONVERSATIONS_ENV, ""))


def is_conversation(sub: Optional[dict]) -> bool:
    """Whether ``sub`` is addressed to a gateway conversation (its thread is a conversation key)."""
    return str((sub or {}).get("thread_id") or "").strip().startswith(CONVERSATION_KEY_PREFIXES)


def chat_route(adapter: Any) -> bool:
    """Whether ``adapter`` is a stand-in that carries chat messages (:meth:`ChatNotifyAdapter.send_chat`)."""
    return callable(getattr(adapter, "send_chat", None))


def served_platforms() -> set:
    """The platforms whose deliveries go through the gateway's chat.notify route."""
    return {*routed_platforms(), *conversation_platforms(), CONSOLE_PLATFORM}


def active_platforms(names: set) -> set:
    """``names`` plus the platforms the gateway's route serves."""
    return names | served_platforms()


def _register_conversation_platforms() -> None:
    """Register the console platform always, and the inject platform when A2A_NOTIFY_CONVERSATIONS names it."""
    _register_console_platform()
    if INJECT_PLATFORM in conversation_platforms():
        _register_platform(INJECT_PLATFORM, INJECT_PLATFORM_LABEL)


def _register_platform(name: str, label: str) -> None:
    """Register ``name`` with Hermes's platform registry as a send-only, adapterless platform. Fails open, logged."""
    try:
        from gateway.platform_registry import PlatformEntry, platform_registry

        if not platform_registry.is_registered(name):
            platform_registry.register(PlatformEntry(
                name=name,
                label=label,
                adapter_factory=lambda _config: None,
                check_fn=lambda: True,
                source="builtin",
            ))
    except Exception as exc:  # not inside Hermes (tests), or a registry without this shape
        logger.warning("chat.notify: %s platform not registered; its cards will not report: %s", name, exc)


def _register_console_platform() -> None:
    """Make ``Platform("console")`` resolve in Hermes, so a console card's subscription is read at all.

    Process-global (source "builtin"), so every profile scope sees it. The
    factory makes no adapter: nothing enables or connects a console platform,
    and deliveries go through the conversation stand-in (resolve). Fails open,
    logged: without it a console card's report is skipped, as it is today.
    """
    try:
        from gateway.platform_registry import PlatformEntry, platform_registry

        if not platform_registry.is_registered(CONSOLE_PLATFORM):
            platform_registry.register(PlatformEntry(
                name=CONSOLE_PLATFORM,
                label=CONSOLE_PLATFORM_LABEL,
                adapter_factory=lambda _config: None,
                check_fn=lambda: True,
                source="builtin",
            ))
    except Exception as exc:  # not inside Hermes (tests), or a registry without this shape
        logger.warning("chat.notify: console platform not registered; console cards will not report: %s", exc)


def resolve(runner: Any, platform: Any, adapter: Any, sub: Optional[dict] = None) -> Any:
    """The adapter to deliver ``sub`` with: ``adapter`` when there is one, else a stand-in, or None.

    A subscription addressed to a gateway conversation gets the conversation
    stand-in, armed by A2A_NOTIFY_CONVERSATIONS; any other gets the home stand-in,
    armed when :func:`routed_platforms` names the platform, which it can do with
    A2A_NOTIFY_PLATFORM absent.
    """
    if adapter is not None:
        return adapter
    conversation = is_conversation(sub)
    name = str(getattr(platform, "value", platform) or "").lower()
    if conversation:
        if not name or name not in (*conversation_platforms(), CONSOLE_PLATFORM):
            return None
    elif not routes(platform):
        return adapter
    if getattr(getattr(runner, "config", None), "multiplex_profiles", False):
        return None
    if sub is not None and not str(sub.get("thread_id") or "").strip():
        return None
    attr, cls = ((RUNNER_CONVERSATION_ATTR, ConversationNotifyAdapter) if conversation
                 else (RUNNER_ATTR, ChatNotifyAdapter))
    # The stand-ins are kept one per platform: two routed platforms' home
    # stand-ins, or a chat platform's conversation stand-in and the console's,
    # are served side by side, and one shared slot would rebuild the stand-in,
    # and re-probe the route, on every switch between them.
    attr = f"{attr}_{name}"
    stand_in = getattr(runner, attr, None)
    if stand_in is None or stand_in.platform != platform:
        stand_in = cls(platform, runner)
        setattr(runner, attr, stand_in)
    if not stand_in.route_up():
        return None
    return stand_in


def _write_routed_since(path: str, value: float) -> None:
    """Write the go-live record whole or not at all: a sibling file, then a rename over it."""
    tmp = path + ROUTED_SINCE_TMP_SUFFIX
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(f"{value}\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def routed_since(now: float) -> float:
    """When routed delivery first went live on this install: read, or recorded as ``now``.

    Kept under $HERMES_HOME so it survives a restart. When it cannot be kept,
    this process's first call stands in, and the log says a restart moves it.
    """
    global _routed_since
    if _routed_since is not None:
        return _routed_since
    home = os.environ.get(HERMES_HOME_ENV, "").strip()
    path = os.path.join(home, ROUTED_SINCE_FILE) if home else ""
    value = None
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                value = float(handle.read().strip())
            if not math.isfinite(value) or value > now:
                raise ValueError(f"{value} is not a past time")
        except FileNotFoundError:
            value = None
        except (OSError, ValueError) as exc:
            # The record exists but cannot be read back: a write cut short, or
            # a value no clock produces. It was written once, when routing went
            # live, so its mtime is that moment; recording now instead would
            # move the cutoff forward and drop events that are not stale.
            try:
                value = min(os.path.getmtime(path), now)
            except OSError:
                value = None
            logger.warning("kanban notifier: %s unreadable (%s); using %s", path, exc,
                           "its mtime" if value is not None else "now")
            if value is not None:
                try:
                    _write_routed_since(path, value)
                except OSError as write_exc:
                    # A full or read-only volume, the likeliest cause of the
                    # short write: the mtime still stands for this process.
                    logger.warning("kanban notifier: cannot rewrite %s (%s); "
                                   "a restart will read its mtime again", path, write_exc)
    if value is None:
        value = now
        try:
            if not path:
                raise OSError(f"{HERMES_HOME_ENV} is not set")
            _write_routed_since(path, value)
        except OSError as exc:
            logger.warning("kanban notifier: cannot record when routed delivery went live (%s); "
                           "a restart will skip stale events again", exc)
    _routed_since = value
    return value


def fresh_events(claim: Optional[dict], now: Optional[float] = None) -> Optional[dict]:
    """``claim`` minus events already STALE_EVENT_SECONDS old when routing went live, for the routed platform only."""
    if not claim or not routes((claim.get("sub") or {}).get("platform")):
        return claim
    cutoff = routed_since(time.time() if now is None else now) - STALE_EVENT_SECONDS
    events = claim.get("events") or []
    kept = [ev for ev in events if (getattr(ev, "created_at", 0) or 0) >= cutoff]
    if len(kept) != len(events):
        logger.info("kanban notifier: skipping %d event(s) from before routed delivery went live, "
                    "older than %ds then, for %s on %s (cursor still advances)",
                    len(events) - len(kept), STALE_EVENT_SECONDS,
                    claim["sub"].get("task_id"), claim["sub"].get("platform"))
        claim = dict(claim, events=kept)
    return claim


#: How long a fanned-out child's answer waits for its parent's answer to post
#: before it is posted anyway: the parent's answer is the one the thread
#: wants, but a parent whose answer never posts must not swallow what its
#: child found. Measured from the child's completion, and long enough for a
#: fleet-wide fan-out whose children finish far apart (the parent completes
#: only after its last child settles).
FOLD_HOLD_SECONDS = 2 * 3600
#: Parent statuses that mean it is still working toward its answer. A blocked
#: parent (failed, gave up, or waiting on the user) releases the child's
#: answer at once.
FOLD_WAITING_STATUSES = frozenset({"triage", "todo", "scheduled", "ready", "running", "review"})
#: Parent statuses that mean it has completed (kanban_children_settled's
#: settled set).
FOLD_DONE_STATUSES = frozenset({"done", "archived"})
#: kanban_children_settled's record of the card each worker's card was
#: created by.
WORKER_CHILDREN_TABLE = "kanban_worker_children"
#: (task id, event id, message) already logged, so a hold re-read on every
#: tick logs once, and a later drop of the same event logs once too.
#: Bounded: cleared when it grows past this.
_FOLD_LOGGED: set = set()
_FOLD_LOGGED_MAX = 4096

_SUB_WHERE = "task_id = ? AND platform = ? AND chat_id = ? AND thread_id = ?"


def _sub_args(task_id: str, sub: dict) -> tuple:
    return (task_id, sub.get("platform") or "", sub.get("chat_id") or "", sub.get("thread_id") or "")


def _sub_cursor(conn: Any, task_id: str, sub: dict) -> Optional[int]:
    """How far ``task_id``'s subscription on ``sub``'s thread has delivered, or
    None when it has none: the durable cursor, or a sent ping past it."""
    try:
        row = conn.execute(
            f"SELECT last_event_id, last_ping_event_id FROM kanban_notify_subs WHERE {_SUB_WHERE}",
            _sub_args(task_id, sub),
        ).fetchone()
    except sqlite3.OperationalError:  # a base without the ping column
        row = conn.execute(f"SELECT last_event_id, 0 FROM kanban_notify_subs WHERE {_SUB_WHERE}",
                           _sub_args(task_id, sub)).fetchone()
    return None if row is None else max(int(row[0] or 0), int(row[1] or 0))


def _durable_cursor(conn: Any, task_id: str, sub: dict) -> Optional[int]:
    """The subscription's durable cursor alone (``last_event_id``), or None.
    Not ping-inclusive: a ping that posted before its wake failed leaves this
    behind, and that is exactly the case where the cursor did not move."""
    row = conn.execute(f"SELECT last_event_id FROM kanban_notify_subs WHERE {_SUB_WHERE}",
                       _sub_args(task_id, sub)).fetchone()
    return None if row is None else int(row[0] or 0)


def _fold_parent(conn: Any, child_id: str, sub: dict) -> Optional[tuple]:
    """``(status, completed_event_id, delivered_cursor)`` for the card that
    created ``child_id``, when that card is subscribed to the same thread; else
    None. ``completed_event_id`` is the id of the parent's latest ``completed``
    event (0 when it has none), ``delivered_cursor`` how far the parent's own
    subscription has delivered.

    A child its parent gates (a ``task_links`` edge from the parent, the
    continuation kanban_children_settled exempts) is never folded: it runs
    after its parent completes, so its answer is the answer.
    """
    try:
        row = conn.execute(
            f"SELECT c.creator_id FROM {WORKER_CHILDREN_TABLE} c WHERE c.child_id = ?"
            " AND NOT EXISTS (SELECT 1 FROM task_links l WHERE l.parent_id = c.creator_id AND l.child_id = c.child_id)",
            (child_id,),
        ).fetchone()
        if not row:
            return None
        parent = row[0]
        task = conn.execute("SELECT status FROM tasks WHERE id = ?", (parent,)).fetchone()
        if not task:
            return None
        delivered = _sub_cursor(conn, parent, sub)
        if delivered is None:
            # No subscription: the notifier drops one after delivering an
            # archived card's last events, and also after repeated send
            # failures, and the row does not say which. Nothing proves the
            # parent's answer posted, so the child's does not fold.
            return None
        done = conn.execute(
            "SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = 'completed'", (parent,),
        ).fetchone()
        return task[0], int((done[0] if done else 0) or 0), delivered
    except sqlite3.Error as exc:
        # No children table on an install without kanban_children_settled,
        # or a schema change: deliver as upstream would.
        logger.debug("kanban notifier: fan-out fold skipped for %s: %s", child_id, exc)
        return None


def _rewind(conn: Any, sub: dict, claimed: int, to: int) -> bool:
    """Move the subscription's cursor back from ``claimed`` to ``to`` (CAS)."""
    from hermes_cli import kanban_db_notify
    return kanban_db_notify.rewind_notify_cursor(
        conn, task_id=sub["task_id"], platform=sub["platform"], chat_id=sub["chat_id"],
        thread_id=sub.get("thread_id") or "", claimed_cursor=claimed, old_cursor=to,
    )


def _advance(conn: Any, sub: dict, frm: int, to: int) -> bool:
    """Advance the subscription's durable cursor from ``frm`` to ``to`` (CAS:
    only if no other writer moved it, so it never goes backwards)."""
    from hermes_cli import kanban_db_notify
    return kanban_db_notify.rewind_notify_cursor(
        conn, task_id=sub["task_id"], platform=sub["platform"], chat_id=sub["chat_id"],
        thread_id=sub.get("thread_id") or "", claimed_cursor=frm, old_cursor=to,
    )


def _log_once(task_id: str, event_id: int, message: str, *args: Any) -> None:
    key = (task_id, event_id, message)
    if key in _FOLD_LOGGED:
        logger.debug(message, *args)
        return
    if len(_FOLD_LOGGED) >= _FOLD_LOGGED_MAX:
        _FOLD_LOGGED.clear()
    _FOLD_LOGGED.add(key)
    logger.info(message, *args)


#: The line a child's answer opens with when it arrives after its parent's has
#: posted, so it reads as a late finding and not a duplicate.
LATE_RESULT_LEAD = "Late result from {title}:"
#: The line a child's answer opens with when the hold runs out while its
#: parent is still working: the parent's fuller answer may still follow.
INTERIM_RESULT_LEAD = "Interim result from {title} (the full answer is still being put together):"


def _late(ev: Any, claim: dict, title: str, template: str = LATE_RESULT_LEAD) -> tuple:
    """``(event, claim)`` with the answer led by ``template``. The completion
    text is the event's run summary, or the card's result when the event has
    none (upstream's ``_fmt_completed``), so both are led."""
    lead = template.format(title=title or "a subtask")
    payload = dict(getattr(ev, "payload", None) or {})
    if payload.get("summary"):
        payload["summary"] = f"{lead}\n{payload['summary']}"
        ev = dataclasses.replace(ev, payload=payload) if dataclasses.is_dataclass(ev) else ev
    task = claim.get("task")
    if task is not None and getattr(task, "result", None) and dataclasses.is_dataclass(task):
        claim = dict(claim, task=dataclasses.replace(task, result=f"{lead}\n{task.result}"))
    return ev, claim


def _title(conn: Any, child: str, claim: dict) -> str:
    """The child card's title: from the claim's task, else the board."""
    title = getattr(claim.get("task"), "title", None)
    if title:
        return str(title)
    try:
        row = conn.execute("SELECT title FROM tasks WHERE id = ?", (child,)).fetchone()
    except sqlite3.Error:
        row = None
    return (row[0] if row else "") or ""


def _folds_into_row(conn: Any, sub: dict) -> bool:
    """Whether ``kanban_progress_lines.deliver`` folds this card's completion into its plan row.

    True when ``KAGE_SLACK_UX`` is on for the subscription's platform and the
    card's nearest fanned-out ancestor is still open on the same thread, the
    two things that delivery reads (its ``_slack_quiet`` and
    ``FANNED_OUT_ANCESTOR_SQL``). Delivered then, the completion settles the
    card's row and posts nothing, so it needs no hold; held, its row would
    stay running after the answer posts, since the drop that follows never
    reaches the plan. Anything that goes wrong reads as no, which holds as
    before.
    """
    try:
        try:
            from gateway import kanban_notifier, kanban_progress_lines
        except ImportError:  # Unit tests import the patch modules flat.
            import kanban_notifier
            import kanban_progress_lines
        if not kanban_notifier.chat_ux_on(sub.get("platform")):
            return False
        params = (
            sub["task_id"], kanban_progress_lines.FOLD_ANCESTOR_DEPTH,
            str(sub.get("platform") or "").lower(), sub["chat_id"], sub.get("thread_id") or "",
        )
        return conn.execute(kanban_progress_lines.FANNED_OUT_ANCESTOR_SQL, params).fetchone() is not None
    except Exception as exc:  # noqa: BLE001 — fail towards the hold
        logger.debug("kanban notifier: reading %s's plan fold failed: %s", sub.get("task_id"), exc)
        return False


def fold_fanout(conn: Any, claim: Optional[dict], now: Optional[float] = None) -> Optional[dict]:
    """``claim`` with a fanned-out child's answer folded into its parent's.

    A worker that fans a question out to child cards completes its own card
    with the synthesis, and kanban_children_settled holds that completion until
    the children settle. Each child inherited the thread's subscription
    (kanban_auto_subscribe), so without this the thread gets every child's
    answer and then the parent's: the same answer, two or more times. Routed
    delivery only (the A2A gateway's platforms); the Hermes path and its own
    Slack fold are untouched.

    For a child's ``completed`` event whose parent is subscribed to the same
    thread:

    - the parent's own ``completed`` (a later event) has been delivered on that
      thread: the child's event is dropped, and its cursor moved past it, so
      neither its post nor its wake runs;
    - the parent is still working and the child's completion folds into its
      plan row (:func:`_folds_into_row`): it delivers, so its row settles, and
      ``kanban_progress_lines`` posts nothing for it;
    - the parent is still working, or has completed but its answer has not
      posted yet, for under FOLD_HOLD_SECONDS: the child's event is held.
      Events before it deliver, and the claim stops just before it, so the
      next tick reads it again;
    - otherwise (the parent blocked, failed or gave up, its answer came before
      the child's, its subscription is gone, or the hold ran out): it delivers
      as upstream would, so nothing a child found is lost when its parent's
      answer does not post. One that arrives after the parent's answer has
      posted opens with "Late result from <card title>:", and one whose hold
      ran out while the parent still works opens with "Interim result from
      <card title> …", so neither reads as a duplicate.

    Every other event kind (blocked, gave_up, crashed, progress) delivers.

    Two claim models are handled: kanban_notify_delivery's read-only claim (the
    durable cursor is still at ``old_cursor``; a hold writes nothing and a drop
    with nothing left to deliver advances the cursor), and upstream's committed
    claim (the cursor already moved; a hold rewinds it and a drop writes
    nothing). Which one ran is read from the subscription's row.
    """
    if not claim:
        return claim
    sub = claim.get("sub") or {}
    if (sub.get("platform") or "").lower() not in served_platforms():
        return claim
    child = sub.get("task_id") or ""
    events = list(claim.get("events") or [])
    now = time.time() if now is None else now
    kept: list = []
    dropped = late = False
    for index, ev in enumerate(events):
        if getattr(ev, "kind", "") != "completed":
            kept.append(ev)
            continue
        parent = _fold_parent(conn, child, sub)
        if parent is None:
            kept.append(ev)
            continue
        status, parent_done, delivered = parent
        event_id = int(getattr(ev, "id"))
        later = parent_done > event_id
        if later and delivered >= parent_done:
            _log_once(child, event_id, "kanban notifier: %s's answer folded into its parent's, already posted; not posted", child)
            dropped = True
            continue
        waiting = status in FOLD_WAITING_STATUSES or (status in FOLD_DONE_STATUSES and later)
        if status in FOLD_WAITING_STATUSES and _folds_into_row(conn, sub):
            kept.append(ev)
            continue
        if waiting and now - (getattr(ev, "created_at", 0) or 0) < FOLD_HOLD_SECONDS:
            committed = _durable_cursor(conn, child, sub) == int(claim.get("cursor") or 0) != int(claim.get("old_cursor") or 0)
            if committed:
                try:
                    rewound = _rewind(conn, sub, int(claim["cursor"]), event_id - 1)
                except Exception as exc:
                    rewound = False
                    logger.warning("kanban notifier: could not hold %s's answer for its parent: %s", child, exc)
                if not rewound:
                    logger.warning("kanban notifier: could not hold %s's answer for its parent; posting it", child)
                    kept.extend(events[index:])
                    break
            _log_once(child, event_id, "kanban notifier: holding %s's answer until its parent's posts (parent %s)",
                      child, status)
            if not kept:
                return None
            return dict(claim, events=kept, cursor=event_id - 1)
        lead = None
        if parent_done and not later and delivered >= parent_done:
            lead = LATE_RESULT_LEAD
        elif waiting:
            # The hold ran out with the parent still working toward its answer.
            lead = INTERIM_RESULT_LEAD
        if lead:
            ev, claim = _late(ev, claim, _title(conn, child, claim), lead)
            late = True
        kept.append(ev)
    if late:
        claim = dict(claim, events=kept)
    if not dropped:
        return claim
    if kept:
        return dict(claim, events=kept)
    # Nothing left to deliver, so deliver() will not run to advance the cursor:
    # under the read-only claim, move it past the dropped answer here, or the
    # next tick reads and drops it again.
    if _durable_cursor(conn, child, sub) != int(claim.get("cursor") or 0):
        try:
            _advance(conn, sub, int(claim.get("old_cursor") or 0), int(claim["cursor"]))
        except Exception as exc:
            logger.warning("kanban notifier: could not move %s's cursor past its folded answer: %s", child, exc)
    return None


class ChatNotifyAdapter(BasePlatformAdapter):
    """Send-only adapter for a platform the A2A gateway holds; posts via ``a2a notify``."""

    def __init__(self, platform: Platform, runner: Any) -> None:
        super().__init__(PlatformConfig(enabled=True), platform)
        self._route_down_until = 0.0
        self._probed_at = float("-inf")
        self._route_ok = True
        handler_factory = getattr(runner, "_primary_message_handler", None)
        if callable(handler_factory):
            self.set_message_handler(handler_factory())

    def notify_target(self, chat_id: str, thread: str) -> list:
        """The argv that addresses the post: a home-channel thread, or none for a new one.

        A Slack thread is a bare ts, which names no channel, so it goes out
        qualified by the card's own channel ("<channel>/<ts>"); the gateway
        posts it only when that channel is home. Without that, a card filed in
        a DM or another channel (on an earlier release's Hermes Slack platform,
        delivered once the gateway held Slack) would report into home. A Slack thread with no channel is not
        sent at all. Chat's thread names its space, which the gateway checks.
        """
        if not thread:
            return []
        if self.platform.value == SLACK_PLATFORM:
            if not chat_id:
                raise LookupError(f"Slack thread {thread} has no channel")
            return ["--thread", f"{chat_id}/{thread}"]
        return ["--thread", thread]

    def route_down(self) -> bool:
        return time.monotonic() < self._route_down_until

    def route_up(self) -> bool:
        """Whether a delivery should be attempted now.

        False while a down answer (a probe's, or a send's exit 4) holds the
        route down. Otherwise the answer of a probe, run only off the event
        loop: the collector authorizes each subscription on a worker thread
        before it claims, so a route seen down there is skipped, unclaimed and
        uncounted. An up answer is trusted for ROUTE_PROBE_TTL_SECONDS; a down
        one is probed again once its backoff ends. Delivery runs on the loop
        and reads the last answer.
        """
        if self.route_down():
            return False
        now = time.monotonic()
        if now - self._probed_at >= ROUTE_PROBE_TTL_SECONDS and not _on_event_loop():
            self._probed_at = now
            self._route_ok = self._probe()
            if not self._route_ok:
                self.mark_route_down()
        return self._route_ok

    def mark_route_down(self) -> None:
        """Hold deliveries for the backoff, then probe again rather than trust an old up answer."""
        self._route_down_until = time.monotonic() + ROUTE_DOWN_BACKOFF_SECONDS
        self._route_ok = False
        self._probed_at = float("-inf")

    def _probe(self) -> bool:
        try:
            done = subprocess.run(
                [A2A_CLI, "notify", "--platform", self.platform.value,
                 "--timeout", f"{ROUTE_PROBE_TIMEOUT_SECONDS}s", "--", ""],
                stdin=subprocess.DEVNULL, capture_output=True,
                timeout=ROUTE_PROBE_TIMEOUT_SECONDS + NOTIFY_CONNECT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - a probe that cannot run says nothing about the route
            logger.warning("chat.notify: route probe could not run: %s", exc)
            return True
        if done.returncode == NOTIFY_ROUTE_UNAVAILABLE:
            logger.warning("chat.notify: route unavailable; holding deliveries for %ds", ROUTE_DOWN_BACKOFF_SECONDS)
            return False
        return True

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "group"}

    async def _send_media_fallback_notice(self, method: str, kind: str, path: str, chat_id: str,
                                          caption: Optional[str], reply_to: Optional[str],
                                          metadata: Optional[Dict[str, Any]], *,
                                          file_name: Optional[str] = None) -> SendResult:
        # There is no file route over chat.notify. The base posts a "couldn't
        # deliver the attachment" line per file; here that would be one post
        # per artifact on every completed card, so it is logged instead.
        logger.info("chat.notify: %s not posted (no file route): %s", kind, file_name or "attachment")
        return SendResult(success=False, error="attachments are not posted over chat.notify")

    async def send_chat(self, chat_id: str, content: str, chat: Optional[dict], update: str = "",
                        metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        """:meth:`send` laid out by ``chat``, a ``kube-agents.chat/v1`` object, with ``content`` its fallback.

        ``update`` names the message: a later send with the same key, in the
        same conversation or home-channel thread, edits it in place.
        """
        extra = {CHAT_METADATA_KEY: chat, UPDATE_METADATA_KEY: update}
        return await self.send(chat_id, content, metadata={**(metadata or {}), **extra})

    def _chat_args(self, content: str, metadata: Optional[Dict[str, Any]]) -> tuple:
        """``(argv, chat file)`` for the metadata's chat message and update key; the file is the caller's to remove.

        The chat message rides only with a text fallback. A failure wake's reply
        that carries none of its own is laid out by ``slack_ux_failure.chat_for``.
        """
        meta = metadata or {}
        chat = meta.get(CHAT_METADATA_KEY)
        update = str(meta.get(UPDATE_METADATA_KEY) or "").strip()
        if chat is None and self.platform.value in _chat_ux_platforms():
            chat = _failure_chat(content)
        argv, path = [], ""
        if isinstance(chat, dict) and str(content or "").strip():
            # Serialized before the file exists, so a value JSON cannot hold leaves no file behind.
            body = json.dumps(chat, ensure_ascii=False)
            fd, path = tempfile.mkstemp(prefix=CHAT_FILE_PREFIX, suffix=CHAT_FILE_SUFFIX)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(body)
            except OSError:
                os.unlink(path)
                raise
            argv += ["--chat-file", path]
        if update:
            argv += [UPDATE_FLAG, update]
        return argv, path

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[Dict[str, Any]] = None) -> SendResult:
        thread = str((metadata or {}).get("thread_id") or "").strip()
        argv = [A2A_CLI, "notify", "--platform", self.platform.value, "--timeout", f"{NOTIFY_WAIT_SECONDS}s"]
        try:
            argv += self.notify_target(str(chat_id or "").strip(), thread)
        except LookupError as exc:
            logger.warning("chat.notify: %s; the card's report is not posted", exc)
            return SendResult(success=False, error=str(exc))
        try:
            chat_argv, chat_file = self._chat_args(content, metadata)
        except (OSError, TypeError, ValueError) as exc:
            # The text is the deliverable: a chat message that cannot be written posts without it.
            logger.warning("chat.notify: the chat message is not sent (%s); posting the text", exc)
            chat_argv, chat_file = [], ""
        argv += chat_argv
        # Only a conversation post answers an ask; the CLI refuses the flag on
        # a home channel post, which would lose the report.
        answer_to = str((metadata or {}).get(ANSWER_METADATA_KEY) or "").strip()
        if answer_to and CONVERSATION_FLAG in argv and UPDATE_FLAG not in argv:
            argv += [ANSWER_FLAG, answer_to]
        # The chat message above was laid out from the text as written; what a person reads has no step line.
        text = _visible(content)
        if (metadata or {}).get(REPORT_METADATA_KEY) and CONVERSATION_FLAG in argv:
            argv += [REPORT_FLAG]
            # The source the notifier stores this report's row under, so the
            # gateway keeps the report with it. A gateway from before the
            # field drops it and an `a2a` from before the flag is not in the
            # same image as this module; either way the report is kept with
            # no source, as it is when this sends none.
            if stored_card_report(metadata, text):
                argv += [SOURCE_FLAG, CARD_REPORT_SOURCE]
        argv += ["--", text]
        try:
            return await self._notify(argv, chat_id)
        finally:
            if chat_file:
                try:
                    os.unlink(chat_file)
                except OSError as exc:
                    logger.debug("chat.notify: removing %s failed: %s", chat_file, exc)

    async def _notify(self, argv: list, chat_id: str) -> SendResult:
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=SEND_TIMEOUT_SECONDS)
        except BaseException as exc:
            # A timed-out or cancelled child must not live on and post after
            # the notifier has counted the send as failed and retried it.
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
            if not isinstance(exc, Exception):
                raise
            return SendResult(success=False, error=f"a2a notify: {exc}")
        if proc.returncode == NOTIFY_OUTCOME_UNKNOWN:
            logger.warning("chat.notify: no answer in time for %s; treating as sent", chat_id)
            return SendResult(success=True)
        if proc.returncode == NOTIFY_KEPT:
            logger.warning("chat.notify: kept by the gateway for its digest (no home channel) for %s; treating as sent", chat_id)
            return SendResult(success=True)
        if proc.returncode == NOTIFY_ROUTE_UNAVAILABLE:
            self.mark_route_down()
            logger.warning("chat.notify: route unavailable; holding deliveries for %ds", ROUTE_DOWN_BACKOFF_SECONDS)
        if proc.returncode != 0:
            return SendResult(success=False, error=(err.decode(errors="replace").strip() or f"exit {proc.returncode}"))
        try:
            answer = json.loads(out.decode(errors="replace") or "{}")
        except ValueError:
            answer = {}
        if not isinstance(answer, dict):
            answer = {}
        return SendResult(success=True, message_id=answer.get("message_id") or None, raw_response=answer)


def stored_card_report(metadata: Optional[Dict[str, Any]], text: str) -> bool:
    """Whether the report post ``text`` goes out with ``--source kanban-triage``.

    True for a completed card's report (``COMPLETED_REPORT_METADATA_KEY``)
    whose posted text passes ``kanban_notifier.actionable_report``.
    ``kanban_notifier.store_incident_report`` asks the same of the card's
    result before it stores a ``kanban-triage`` row, and stores it only for a
    threaded address and a write that succeeds; the two can differ on an
    option past the clip limit or a failed store (see the module docstring).
    False when the notifier module is absent or raises: the report is then
    sent with no source.
    """
    if (metadata or {}).get(COMPLETED_REPORT_METADATA_KEY) is not True:
        return False
    try:
        from gateway import kanban_notifier
    except ImportError:
        try:  # Unit tests import the patch modules flat.
            import kanban_notifier
        except ImportError:
            return False
    try:
        return bool(kanban_notifier.actionable_report(text))
    except Exception as exc:  # noqa: BLE001 - the report still posts, with no source
        logger.debug("chat.notify: reading the report for its source failed: %s", exc)
        return False


def _visible(content: str) -> str:
    """``slack_moments.visible_text``: ``content`` without the declared step's line, which no
    surface shows as text; ``content`` as written when nothing else is left or the module is absent."""
    try:
        import slack_moments
    except ImportError:  # the scripts directory is not on PYTHONPATH
        return content
    return slack_moments.visible_text(content) or content


def _failure_chat(content: str) -> Optional[dict]:
    """``slack_ux_failure.chat_for``'s chat message for a marked failure reply, or None."""
    try:
        from gateway import slack_ux_failure
    except ImportError:
        try:  # Unit tests import the patch modules flat.
            import slack_ux_failure
        except ImportError:
            return None
    try:
        return slack_ux_failure.chat_for(content)
    except Exception as exc:  # noqa: BLE001 - the reply still posts as text
        logger.warning("chat.notify: laying out the failure reply failed: %s", exc)
        return None


def _route(session_id: str) -> dict:
    """The conversation route ``session_id`` holds, as the bridge recorded it, or {}."""
    path = os.environ.get(SESSION_KV_DB_ENV) or SESSION_KV_DEFAULT_DB
    if not session_id or not os.path.exists(path):
        return {}
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=SESSION_KV_TIMEOUT_SECONDS)) as conn:
            row = conn.execute("SELECT metadata FROM session_metadata WHERE session_id = ?", (session_id,)).fetchone()
        route = (json.loads(row[0]) if row and row[0] else {}).get(CONVERSATION_ROUTE_KEY)
    except Exception as exc:  # noqa: BLE001 - an unreadable route is a failed send, said in the log
        logger.warning("chat.notify: route for %s unreadable: %s", session_id, exc)
        return {}
    return route if isinstance(route, dict) else {}


def conversation_context(session_id: str) -> str:
    """The context id of the gateway conversation ``session_id`` holds the route for, or ""."""
    return str(_route(session_id).get("context_id") or "")


def conversation_ask(session_id: str) -> str:
    """The kind of ask the conversation ``session_id`` routes was last asked (a ``mark.ask`` token), or ""."""
    return str(_route(session_id).get(CONVERSATION_ASK_KEY) or "")


class ConversationNotifyAdapter(ChatNotifyAdapter):
    """The stand-in for a card filed in a gateway conversation.

    The subscription is (platform, the bridge session holding the route, the
    conversation key). Its report goes out with ``--conversation`` and the
    route's context id. It stays push-capable, because the notifier skips a
    non-push adapter's text pings in notify+wake and the report would never be
    posted. A wake for the card is not run as a turn in a new session that
    posts into the conversation: ``handle_message`` self-posts it into the
    bridge's own session (the source's chat_id) through the in-pod API server,
    where the conversation's history is, and its reply goes nowhere, as a wake
    for the bridge's session did before.
    """

    def __init__(self, platform: Platform, runner: Any) -> None:
        super().__init__(platform, runner)
        self._host, self._port, self._model_name = API_SERVER_HOST, API_SERVER_PORT, API_SERVER_MODEL
        self._api_key = os.environ.get(API_SERVER_KEY_ENV, "")

    def notify_target(self, chat_id: str, thread: str) -> list:
        context = conversation_context(chat_id)
        if not context:
            raise LookupError(f"no conversation route recorded for {chat_id}")
        if thread.startswith(INJECT_PLATFORM + ":"):
            conversation, sep, task = thread.rpartition(CONSOLE_THREAD_TASK_SEP)
            if not sep:
                conversation, task = thread, ""
            target = ["--conversation", conversation, "--context", context]
            if task:
                target += ["--reply-to", task]
            return target
        if not thread.startswith(CONSOLE_PLATFORM + ":"):
            return ["--conversation", thread, "--context", context]
        conversation, _, task = thread.partition(CONSOLE_THREAD_TASK_SEP)
        target = ["--conversation", conversation, "--context", context]
        if task:
            target += ["--reply-to", task]
        return target

    def ask(self, chat_id: str) -> str:
        """The kind of ask the conversation was last asked, which the plan's mark keeps while cards run."""
        return conversation_ask(chat_id)

    async def handle_message(self, event: Any) -> None:
        if not getattr(event, "internal", False):
            # Nothing inbound reaches a send-only stand-in; say so if it does.
            logger.warning("chat.notify: conversation stand-in got a non-internal event; ignored")
            return
        from gateway.wake import _self_post_chat_completion

        session = str(getattr(getattr(event, "source", None), "chat_id", "") or "")
        await _self_post_chat_completion(self, text=event.text, session_id=session)
        event._gateway_accepted = True


# Registered at import, which the notifier's trailer triggers before it reads
# any subscription (apply_kanban_chat_notify.TRAILER).
_register_conversation_platforms()
