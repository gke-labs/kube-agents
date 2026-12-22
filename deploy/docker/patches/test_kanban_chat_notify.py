"""Tests for kanban_chat_notify and its applier, with the Hermes modules stubbed.

The build runs verify_kanban_chat_notify.py against the real patched tree; this
file runs on every pull request, where Hermes is not installed.
"""

import asyncio
import enum
import json
import sqlite3
import os
import subprocess
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _install_hermes_stubs() -> None:
    gateway = types.ModuleType("gateway")
    config = types.ModuleType("gateway.config")
    platforms = types.ModuleType("gateway.platforms")
    base = types.ModuleType("gateway.platforms.base")

    class Platform(enum.Enum):
        API_SERVER = "api_server"
        GOOGLE_CHAT = "google_chat"
        SLACK = "slack"

    @dataclass
    class PlatformConfig:
        enabled: bool = False

    @dataclass
    class SendResult:
        success: bool
        message_id: Optional[str] = None
        error: Optional[str] = None
        raw_response: Any = None

    class BasePlatformAdapter:
        def __init__(self, config, platform):
            self.config, self.platform, self._message_handler = config, platform, None

        def set_message_handler(self, handler):
            self._message_handler = handler

    config.Platform, config.PlatformConfig = Platform, PlatformConfig
    base.BasePlatformAdapter, base.SendResult = BasePlatformAdapter, SendResult
    for name, module in (("gateway", gateway), ("gateway.config", config),
                         ("gateway.platforms", platforms), ("gateway.platforms.base", base)):
        sys.modules.setdefault(name, module)


_install_hermes_stubs()

import apply_kanban_chat_notify  # noqa: E402
import kanban_chat_notify  # noqa: E402
import kanban_notifier  # noqa: E402
from gateway.config import Platform  # noqa: E402

ROUTED = {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "google_chat"}
UNROUTED = {kanban_chat_notify.NOTIFY_PLATFORM_ENV: ""}


class SharedHomeFileContractTest(unittest.TestCase):
    """The patch imports nothing of ours, so it carries its own copy of the
    projected file's mount path and key; the two copies must stay one file.
    Outside the fixture above, which patches the directory per test."""

    def test_the_stand_in_reads_the_same_file_as_chat_notify(self):
        scripts = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "agents", "platform", "scripts")
        sys.path.insert(0, os.path.abspath(scripts))
        try:
            import chat_notify
        finally:
            sys.path.pop(0)
        self.assertEqual(kanban_chat_notify.HOME_FILE_DIR, chat_notify.HOME_FILE_DIR)
        self.assertEqual(kanban_chat_notify.HOME_FILE_KEY, chat_notify.HOME_FILE_KEY)
        self.assertEqual(kanban_chat_notify.GCHAT_HOME_FILE_KEY, chat_notify.GCHAT_HOME_FILE_KEY)
        self.assertEqual(kanban_chat_notify.GCHAT_HOME_FILE_PLATFORM, chat_notify.GCHAT_PLATFORM)


class RoutedPlatformFromTheFileTest(unittest.TestCase):
    """A learned Slack home channel reaches the stand-in through the operator's
    projected file, not the env: routed when the gateway holds Slack and the
    file names a channel, beside any platform the env lists."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.dir], check=False))
        env = mock.patch.dict(os.environ, {
            kanban_chat_notify.NOTIFY_PLATFORM_ENV: "",
            kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "slack",
        })
        env.start()
        self.addCleanup(env.stop)
        directory = mock.patch.object(kanban_chat_notify, "HOME_FILE_DIR", self.dir)
        directory.start()
        self.addCleanup(directory.stop)

    def _write(self, text):
        with open(os.path.join(self.dir, kanban_chat_notify.HOME_FILE_KEY), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_the_file_routes_slack(self):
        # No file and an empty one leave the armed route, for the digest.
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["slack"])
        self._write("")
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["slack"])
        self._write("C0FILE\n")
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["slack"])
        self.assertTrue(kanban_chat_notify.routes("slack"))
        self.assertIn("slack", kanban_chat_notify.served_platforms())

    def test_a_file_that_is_not_text_leaves_the_armed_route(self):
        with open(os.path.join(self.dir, kanban_chat_notify.HOME_FILE_KEY), "wb") as handle:
            handle.write(b"\xff\xfe\x00C0")
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["slack"])

    def test_the_file_adds_slack_to_the_env_and_another_platform_ignores_it(self):
        self._write("C0FILE\n")
        with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "google_chat"}):
            self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat", "slack"])
        with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "google_chat"}):
            self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat"])

    def test_an_absent_directory_leaves_the_armed_route(self):
        with mock.patch.object(kanban_chat_notify, "HOME_FILE_DIR", os.path.join(self.dir, "absent")):
            self.assertEqual(kanban_chat_notify.routed_platforms(), ["slack"])
        with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: ""}):
            self.assertEqual(kanban_chat_notify.routed_platforms(), [])


class HomePostPlatformsTest(unittest.TestCase):
    """The stand-in computes the home-post list as chat_notify does: the CR
    list, plus Slack when the projected file names a channel; with no CR list,
    Slack's file channel alone or else every armed route. The home-channel
    variables count for nothing."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.dir], check=False))
        env = mock.patch.dict(os.environ, {
            kanban_chat_notify.NOTIFY_PLATFORM_ENV: "",
            kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "google_chat,slack",
            "GOOGLE_CHAT_HOME_CHANNEL": "",
            "SLACK_HOME_CHANNEL": "",
        })
        env.start()
        self.addCleanup(env.stop)
        directory = mock.patch.object(kanban_chat_notify, "HOME_FILE_DIR", self.dir)
        directory.start()
        self.addCleanup(directory.stop)

    def _write(self, text):
        with open(os.path.join(self.dir, kanban_chat_notify.HOME_FILE_KEY), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_a_chat_home_alone_takes_the_home_posts(self):
        os.environ[kanban_chat_notify.NOTIFY_PLATFORM_ENV] = "google_chat"
        self._write("")
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat"])
        # Conversation reports still reach Slack.
        self.assertIn("slack", kanban_chat_notify.served_platforms())

    def test_a_learned_slack_channel_joins_a_chat_home(self):
        os.environ[kanban_chat_notify.NOTIFY_PLATFORM_ENV] = "google_chat"
        self._write("C1\n")
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat", "slack"])

    def test_with_no_cr_home_a_slack_file_channel_takes_the_home_posts(self):
        self._write("C1\n")
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["slack"])

    def test_with_no_home_anywhere_every_armed_route_keeps_its_posts(self):
        self._write("")
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat", "slack"])

    def test_a_home_less_chat_only_install_stays_routed(self):
        os.environ[kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV] = "google_chat"
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat"])

    def test_slack_is_not_added_twice(self):
        os.environ[kanban_chat_notify.NOTIFY_PLATFORM_ENV] = "slack"
        self._write("C1\n")
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["slack"])

    def test_both_cr_homes_are_the_list(self):
        os.environ[kanban_chat_notify.NOTIFY_PLATFORM_ENV] = "google_chat,slack"
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat", "slack"])
        self._write("C1\n")
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat", "slack"])

    def test_no_armed_route_routes_nothing(self):
        os.environ[kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV] = ""
        self._write("C1\n")
        self.assertEqual(kanban_chat_notify.routed_platforms(), [])

    def test_the_home_channel_variables_count_for_nothing(self):
        os.environ[kanban_chat_notify.NOTIFY_PLATFORM_ENV] = "google_chat,slack"
        os.environ["GOOGLE_CHAT_HOME_CHANNEL"] = "spaces/A"
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat", "slack"])
        os.environ[kanban_chat_notify.NOTIFY_PLATFORM_ENV] = ""
        os.environ["SLACK_HOME_CHANNEL"] = "C1"
        self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat", "slack"])


class RoutedPlatformsCopiesAgreeTest(unittest.TestCase):
    """The patch cannot import chat_notify, so it carries its own
    routed_platforms; over every env and projected-file combination the two
    copies give the same list."""

    PLATFORM_VALUES = (None, "google_chat", "slack", "google_chat,slack")
    CONVERSATIONS_VALUES = (None, "google_chat", "slack", "google_chat,slack")
    FILE_VALUES = (None, "", "C0BUCG2F43E")
    GCHAT_FILE_VALUES = (None, "", "spaces/AAA")

    def setUp(self):
        scripts = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "agents", "platform", "scripts")
        sys.path.insert(0, os.path.abspath(scripts))
        try:
            import chat_notify
        finally:
            sys.path.pop(0)
        self.chat_notify = chat_notify
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.dir], check=False))
        for module in (kanban_chat_notify, chat_notify):
            directory = mock.patch.object(module, "HOME_FILE_DIR", self.dir)
            directory.start()
            self.addCleanup(directory.stop)

    def _set_file(self, value, key=kanban_chat_notify.HOME_FILE_KEY):
        path = os.path.join(self.dir, key)
        if value is None:
            if os.path.exists(path):
                os.remove(path)
            return
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(value)

    def test_the_two_copies_agree_on_every_cell(self):
        for platform in self.PLATFORM_VALUES:
            for conversations in self.CONVERSATIONS_VALUES:
                for file_value in self.FILE_VALUES:
                    for gchat_value in self.GCHAT_FILE_VALUES:
                        env = {
                            kanban_chat_notify.NOTIFY_PLATFORM_ENV: platform,
                            kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: conversations,
                        }
                        with self.subTest(platform=platform, conversations=conversations, file=file_value, gchat=gchat_value):
                            self._set_file(file_value)
                            self._set_file(gchat_value, kanban_chat_notify.GCHAT_HOME_FILE_KEY)
                            with mock.patch.dict(os.environ, {}):
                                for name, value in env.items():
                                    os.environ.pop(name, None)
                                    if value is not None:
                                        os.environ[name] = value
                                self.assertEqual(kanban_chat_notify.routed_platforms(),
                                                 self.chat_notify.routed_platforms())

    def test_a_learned_home_never_outranks_a_configured_one(self):
        # (A2A_NOTIFY_PLATFORM, slack_home, gchat_home, expected): configured
        # platforms first, then learned ones, Chat before Slack in each group.
        rows = (
            ("slack", "C1\n", "spaces/AAA\n", ["slack", "google_chat"]),
            ("slack", "", "spaces/AAA\n", ["slack", "google_chat"]),
            ("google_chat", "C1\n", "spaces/AAA\n", ["google_chat", "slack"]),
            ("google_chat", "C1\n", "", ["google_chat", "slack"]),
            ("", "C1\n", "spaces/AAA\n", ["google_chat", "slack"]),
            ("", "", "spaces/AAA\n", ["google_chat"]),
            ("google_chat,slack", "C1\n", "spaces/AAA\n", ["google_chat", "slack"]),
        )
        for listed, slack_file, gchat_file, expected in rows:
            with self.subTest(listed=listed, slack=slack_file, gchat=gchat_file):
                self._set_file(slack_file, kanban_chat_notify.HOME_FILE_KEY)
                self._set_file(gchat_file, kanban_chat_notify.GCHAT_HOME_FILE_KEY)
                with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_PLATFORM_ENV: listed,
                                                  kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "google_chat,slack"}):
                    self.assertEqual(kanban_chat_notify.routed_platforms(), expected)
                    self.assertEqual(self.chat_notify.routed_platforms(), expected)


class _Runner:
    config = types.SimpleNamespace(multiplex_profiles=False)

    def _primary_message_handler(self):
        async def handler(event):
            return None
        return handler


class ResolveTest(unittest.TestCase):
    def setUp(self):
        # Pin the route probe up, so no test here runs whatever `a2a` is on the
        # developer's PATH. The probe's own tests stop this and patch the child.
        self.probe = mock.patch.object(kanban_chat_notify.ChatNotifyAdapter, "_probe", return_value=True)
        self.probe.start()
        self.addCleanup(mock.patch.stopall)

    def test_a_live_adapter_always_wins(self):
        live = object()
        with mock.patch.dict(os.environ, ROUTED):
            self.assertIs(kanban_chat_notify.resolve(_Runner(), Platform.GOOGLE_CHAT, live), live)

    def test_the_routed_platform_gets_the_stand_in(self):
        runner = _Runner()
        with mock.patch.dict(os.environ, ROUTED):
            first = kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)
            again = kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)
        self.assertIsInstance(first, kanban_chat_notify.ChatNotifyAdapter)
        self.assertIs(first, again)
        self.assertIsNotNone(first._message_handler)

    def test_nothing_else_gets_one(self):
        with mock.patch.dict(os.environ, ROUTED):
            self.assertIsNone(kanban_chat_notify.resolve(_Runner(), Platform.SLACK, None))
        with mock.patch.dict(os.environ, UNROUTED):
            self.assertIsNone(kanban_chat_notify.resolve(_Runner(), Platform.GOOGLE_CHAT, None))

    def test_a_subscription_without_a_thread_gets_none(self):
        with mock.patch.dict(os.environ, ROUTED):
            self.assertIsNone(kanban_chat_notify.resolve(_Runner(), Platform.GOOGLE_CHAT, None, {"thread_id": ""}))
            self.assertIsNotNone(kanban_chat_notify.resolve(_Runner(), Platform.GOOGLE_CHAT, None, {"thread_id": "spaces/H/threads/T"}))

    def test_no_stand_in_under_multiplex(self):
        runner = _Runner()
        runner.config = types.SimpleNamespace(multiplex_profiles=True)
        with mock.patch.dict(os.environ, ROUTED):
            self.assertIsNone(kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None, {"thread_id": "t"}))

    def test_a_route_marked_down_resolves_to_none_until_the_backoff_ends(self):
        runner = _Runner()
        with mock.patch.dict(os.environ, ROUTED):
            stand_in = kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)
            stand_in._route_down_until = kanban_chat_notify.time.monotonic() + 30
            self.assertIsNone(kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None))
            stand_in._route_down_until = 0.0
            self.assertIs(kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None), stand_in)

    def test_the_probe_decides_whether_a_routed_subscription_is_offered(self):
        self.probe.stop()
        runner = _Runner()
        refused = subprocess.CompletedProcess([], 1, b"", b"")
        with mock.patch.dict(os.environ, ROUTED):
            with mock.patch.object(kanban_chat_notify.subprocess, "run", return_value=refused):
                stand_in = kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)  # an armed gateway's refusal: up
            for returncode, offered in ((kanban_chat_notify.NOTIFY_ROUTE_UNAVAILABLE, False), (1, True)):
                stand_in._route_down_until = 0.0
                stand_in._probed_at = float("-inf")
                done = subprocess.CompletedProcess([], returncode, b"", b"")
                with mock.patch.object(kanban_chat_notify.subprocess, "run", return_value=done) as run:
                    got = kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)
                self.assertEqual(got is stand_in, offered, returncode)
                self.assertEqual(run.call_args.args[0][-2:], ["--", ""])

    def test_the_probe_is_cached_and_never_runs_on_the_event_loop(self):
        self.probe.stop()
        runner = _Runner()
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(kanban_chat_notify.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 1, b"", b"")) as run:
            stand_in = kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)
            kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)
            self.assertEqual(run.call_count, 1, "a second resolve inside the TTL must not probe again")
            stand_in._probed_at = float("-inf")

            async def on_loop():
                return kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)

            self.assertIs(asyncio.run(on_loop()), stand_in)
            self.assertEqual(run.call_count, 1, "delivery on the event loop must use the cached answer")

    def test_an_up_answer_is_trusted_for_the_ttl_and_a_down_one_is_reprobed_after_its_backoff(self):
        self.probe.stop()
        runner = _Runner()
        clock = [1000.0]
        up = subprocess.CompletedProcess([], 1, b"", b"")
        down = subprocess.CompletedProcess([], kanban_chat_notify.NOTIFY_ROUTE_UNAVAILABLE, b"", b"")
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(kanban_chat_notify.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(kanban_chat_notify.subprocess, "run", return_value=up) as run:
            stand_in = kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)
            clock[0] += kanban_chat_notify.ROUTE_PROBE_TTL_SECONDS - 1
            kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)
            self.assertEqual(run.call_count, 1, "an up answer is trusted for the TTL")
            # A send meets an outage: the route is held down, then probed again
            # at once rather than trusting the old up answer for the rest of the TTL.
            stand_in.mark_route_down()
            self.assertIsNone(kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None))
            clock[0] += kanban_chat_notify.ROUTE_DOWN_BACKOFF_SECONDS + 1
            run.return_value = down
            self.assertIsNone(kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None))
            self.assertEqual(run.call_count, 2, "the backoff's end is probed")
            clock[0] += kanban_chat_notify.ROUTE_DOWN_BACKOFF_SECONDS + 1
            run.return_value = up
            self.assertIs(kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None), stand_in)
            self.assertEqual(run.call_count, 3)

    def test_a_conversation_subscription_gets_the_conversation_stand_in(self):
        sub = {"thread_id": "gchat:spaces/A/threads/B", "chat_id": "a2a-ctx-1"}
        conv_only = {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "", kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "google_chat"}
        with mock.patch.dict(os.environ, conv_only):
            got = kanban_chat_notify.resolve(_Runner(), Platform.GOOGLE_CHAT, None, sub)
            self.assertIsInstance(got, kanban_chat_notify.ConversationNotifyAdapter)
            # A home-thread subscription is served by the home stand-in: with
            # no CR home anywhere, every armed route keeps its home posts.
            self.assertIsInstance(kanban_chat_notify.resolve(_Runner(), Platform.GOOGLE_CHAT, None, {"thread_id": "spaces/H/threads/T"}),
                                  kanban_chat_notify.ChatNotifyAdapter)
            self.assertEqual(kanban_chat_notify.active_platforms(set()), {"google_chat", "console"})
        with mock.patch.dict(os.environ, ROUTED):
            # A2A_NOTIFY_PLATFORM alone does not route conversations.
            self.assertIsNone(kanban_chat_notify.resolve(_Runner(), Platform.GOOGLE_CHAT, None, sub))

    def test_active_platforms(self):
        # The console's route is served whenever the console runs, with no
        # variable naming it.
        with mock.patch.dict(os.environ, ROUTED):
            self.assertEqual(kanban_chat_notify.active_platforms({"api_server"}), {"api_server", "google_chat", "console"})
        with mock.patch.dict(os.environ, UNROUTED):
            self.assertEqual(kanban_chat_notify.active_platforms({"api_server"}), {"api_server", "console"})

    def test_a_console_subscription_gets_the_conversation_stand_in_whatever_the_env_names(self):
        console = types.SimpleNamespace(value="console")
        sub = {"thread_id": "console:mcp0123456789abcdef01234567#task-1", "chat_id": "a2a-ctx-1"}
        with mock.patch.dict(os.environ, UNROUTED):
            got = kanban_chat_notify.resolve(_Runner(), console, None, sub)
            self.assertIsInstance(got, kanban_chat_notify.ConversationNotifyAdapter)
            # Another platform's conversation is still gated by the variable.
            self.assertIsNone(kanban_chat_notify.resolve(_Runner(), Platform.GOOGLE_CHAT, None,
                                                         {"thread_id": "gchat:spaces/A/threads/B", "chat_id": "a2a-ctx-1"}))

    def test_an_inject_conversation_is_served_only_where_the_operator_names_it(self):
        # The eval inject door's key is a conversation key, so its card is a
        # conversation post. Unlike the console's, its route is not served by
        # default: only an A2A_NOTIFY_CONVERSATIONS naming it arms the stand-in.
        inject = types.SimpleNamespace(value="inject")
        sub = {"thread_id": "inject:eval-1", "chat_id": "a2a-ctx-1"}
        self.assertTrue(kanban_chat_notify.is_conversation(sub))
        conv_only = {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "", kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "google_chat"}
        for env in (UNROUTED, ROUTED, conv_only):
            with mock.patch.dict(os.environ, env):
                self.assertIsNone(kanban_chat_notify.resolve(_Runner(), inject, None, sub), env)
                self.assertNotIn("inject", kanban_chat_notify.active_platforms(set()), env)
        with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "",
                                          kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "inject"}):
            got = kanban_chat_notify.resolve(_Runner(), inject, None, sub)
            self.assertIsInstance(got, kanban_chat_notify.ConversationNotifyAdapter)

    def test_a_list_routes_every_named_platform(self):
        with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "google_chat,slack",
                                          kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "slack"}, clear=False):
            self.assertEqual(kanban_chat_notify.routed_platforms(), ["google_chat", "slack"])
            self.assertTrue(kanban_chat_notify.routes("slack"))
            self.assertEqual(kanban_chat_notify.served_platforms(), {"google_chat", "slack", kanban_chat_notify.CONSOLE_PLATFORM})

    def test_home_stand_ins_are_kept_one_per_platform(self):
        # Both routed, the two platforms' home stand-ins are cached apart: a
        # Slack resolve between two Google Chat ones does not rebuild Google
        # Chat's (and re-probe its route).
        runner = _Runner()
        both = {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "google_chat,slack"}
        with mock.patch.dict(os.environ, both):
            chat = kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None)
            slack = kanban_chat_notify.resolve(runner, Platform.SLACK, None)
            self.assertIsInstance(chat, kanban_chat_notify.ChatNotifyAdapter)
            self.assertIsInstance(slack, kanban_chat_notify.ChatNotifyAdapter)
            self.assertIsNot(chat, slack)
            self.assertIs(kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None), chat)
            self.assertIs(kanban_chat_notify.resolve(runner, Platform.SLACK, None), slack)

    def test_a_chat_and_a_console_conversation_each_keep_their_stand_in(self):
        # Served side by side, the two platforms' stand-ins are cached apart:
        # alternating between them reuses each, rather than rebuilding (and
        # re-probing the route) on every switch.
        runner = _Runner()
        console = types.SimpleNamespace(value="console")
        chat_sub = {"thread_id": "gchat:spaces/A/threads/B", "chat_id": "a2a-ctx-1"}
        console_sub = {"thread_id": "console:tab-1#task-7", "chat_id": "a2a-ctx-2"}
        conv_only = {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "", kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "google_chat"}
        with mock.patch.dict(os.environ, conv_only):
            chat = kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None, chat_sub)
            cons = kanban_chat_notify.resolve(runner, console, None, console_sub)
            self.assertIsInstance(chat, kanban_chat_notify.ConversationNotifyAdapter)
            self.assertIsInstance(cons, kanban_chat_notify.ConversationNotifyAdapter)
            self.assertIsNot(chat, cons)
            self.assertIs(kanban_chat_notify.resolve(runner, Platform.GOOGLE_CHAT, None, chat_sub), chat)
            self.assertIs(kanban_chat_notify.resolve(runner, console, None, console_sub), cons)

    def test_a_console_report_names_the_turn_it_answers(self):
        adapter = kanban_chat_notify.ConversationNotifyAdapter(types.SimpleNamespace(value="console"), _Runner())
        with mock.patch.object(kanban_chat_notify, "conversation_context", return_value="ctx-1"):
            self.assertEqual(adapter.notify_target("a2a-ctx-1", "console:tab-1#task-7"),
                             ["--conversation", "console:tab-1", "--context", "ctx-1", "--reply-to", "task-7"])
            # A console card filed before the route carried the task has no suffix.
            self.assertEqual(adapter.notify_target("a2a-ctx-1", "console:tab-1"),
                             ["--conversation", "console:tab-1", "--context", "ctx-1"])
            # Only a console conversation passes a task on.
            self.assertEqual(adapter.notify_target("a2a-ctx-1", "gchat:spaces/A/threads/B"),
                             ["--conversation", "gchat:spaces/A/threads/B", "--context", "ctx-1"])

    def test_the_console_platform_is_registered_with_hermes(self):
        registered = {}
        registry = types.SimpleNamespace(
            is_registered=lambda name: name in registered,
            register=lambda entry: registered.__setitem__(entry.name, entry),
        )
        module = types.SimpleNamespace(PlatformEntry=lambda **kw: types.SimpleNamespace(**kw), platform_registry=registry)
        with mock.patch.dict(sys.modules, {"gateway.platform_registry": module}):
            kanban_chat_notify._register_console_platform()
        entry = registered.get("console")
        self.assertIsNotNone(entry, "console was not registered")
        self.assertEqual(entry.source, "builtin", "a plugin-scoped entry is invisible to other profiles")
        self.assertIsNone(entry.adapter_factory(None))


class InjectPlatformTest(unittest.TestCase):
    """The eval inject door's agent side: armed only where A2A_NOTIFY_CONVERSATIONS names inject."""

    def _registry(self):
        registered = {}
        registry = types.SimpleNamespace(
            is_registered=lambda name: name in registered,
            register=lambda entry: registered.__setitem__(entry.name, entry),
        )
        module = types.SimpleNamespace(PlatformEntry=lambda **kw: types.SimpleNamespace(**kw), platform_registry=registry)
        return registered, module

    def test_the_inject_platform_is_registered_only_where_the_list_names_it(self):
        for listed in ("", "google_chat,slack", "console", "injected"):
            registered, module = self._registry()
            with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: listed}), \
                    mock.patch.dict(sys.modules, {"gateway.platform_registry": module}):
                kanban_chat_notify._register_conversation_platforms()
            self.assertIn("console", registered, listed)
            self.assertNotIn("inject", registered, listed)
        registered, module = self._registry()
        with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "slack,inject"}), \
                mock.patch.dict(sys.modules, {"gateway.platform_registry": module}):
            kanban_chat_notify._register_conversation_platforms()
        entry = registered.get("inject")
        self.assertIsNotNone(entry, "inject was not registered")
        self.assertEqual(entry.source, "builtin")
        self.assertIsNone(entry.adapter_factory(None))

    def test_an_inject_report_names_the_turn_it_answers(self):
        adapter = kanban_chat_notify.ConversationNotifyAdapter(types.SimpleNamespace(value="inject"), _Runner())
        with mock.patch.object(kanban_chat_notify, "conversation_context", return_value="ctx-1"):
            self.assertEqual(adapter.notify_target("a2a-ctx-1", "inject:case#3#task-7"),
                             ["--conversation", "inject:case#3", "--context", "ctx-1", "--reply-to", "task-7"])
            self.assertEqual(adapter.notify_target("a2a-ctx-1", "inject:case-8#"),
                             ["--conversation", "inject:case-8", "--context", "ctx-1"])
            self.assertEqual(adapter.notify_target("a2a-ctx-1", "inject:case-9"),
                             ["--conversation", "inject:case-9", "--context", "ctx-1"])

    def test_inject_is_never_a_home_post_route(self):
        # With no home channel anywhere, home posts go to every armed route;
        # the inject door serves conversations only, so it is left out, in
        # both copies of the rule.
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "agents" / "platform" / "scripts"))
        try:
            import chat_notify
        finally:
            sys.path.pop(0)
        self.assertEqual(kanban_chat_notify.CONVERSATION_ONLY_PLATFORMS, chat_notify.CONVERSATION_ONLY_PLATFORMS)
        with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "",
                                          kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "slack,inject"}), \
                mock.patch.object(kanban_chat_notify, "_home_file_value", return_value=""), \
                mock.patch.object(chat_notify, "home_file_value", return_value=""):
            self.assertEqual(kanban_chat_notify.routed_platforms(), ["slack"])
            self.assertEqual(chat_notify.routed_platforms(), ["slack"])
            self.assertFalse(kanban_chat_notify.routes("inject"))
            self.assertIn("inject", kanban_chat_notify.served_platforms())
        with mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "",
                                          kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: "inject"}), \
                mock.patch.object(kanban_chat_notify, "_home_file_value", return_value=""), \
                mock.patch.object(chat_notify, "home_file_value", return_value=""):
            self.assertEqual(kanban_chat_notify.routed_platforms(), [])
            self.assertEqual(chat_notify.routed_platforms(), [])


class _Proc:
    def __init__(self, returncode, out=b"", err=b""):
        self.returncode, self._out, self._err = returncode, out, err

    async def communicate(self):
        return self._out, self._err


class SendTest(unittest.TestCase):
    def _send(self, returncode, out=b"", err=b"", metadata=None, text="- done"):
        adapter = kanban_chat_notify.ChatNotifyAdapter(Platform.GOOGLE_CHAT, _Runner())
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append((argv, kwargs))
            return _Proc(returncode, out, err)

        with mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            result = asyncio.run(adapter.send("spaces/H", text, metadata=metadata))
        return result, calls

    def test_the_posted_text_carries_no_step_line(self):
        # In the image slack_moments sits beside the gateway; here the scripts directory stands in.
        with mock.patch.object(sys, "path", [str(Path(__file__).resolve().parents[3] / "agents" / "platform" / "scripts"), *sys.path]):
            _result, calls = self._send(0, b"{}", text="- done\n\n[next: check seeded-a]")
        self.assertEqual(list(calls[0][0])[-2:], ["--", "- done"])

    def test_a_threaded_send_ends_the_flags_before_the_text(self):
        result, calls = self._send(0, b'{"message_id":"m1","thread_id":"t1"}', metadata={"thread_id": "spaces/H/threads/T"})
        argv, kwargs = calls[0]
        self.assertEqual(list(argv), ["a2a", "notify", "--platform", "google_chat", "--timeout", "60s",
                                      "--thread", "spaces/H/threads/T", "--", "- done"])
        self.assertIs(kwargs["stdin"], asyncio.subprocess.DEVNULL)
        self.assertTrue(result.success)
        self.assertEqual(result.message_id, "m1")

    def test_a_gateway_conversation_is_sent_with_its_context(self):
        # The subscription is (platform, the bridge session holding the route,
        # the conversation key); the context id is read back from the route.
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        db = os.path.join(home.name, "session_kv.db")
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE session_metadata (session_id TEXT PRIMARY KEY, metadata TEXT NOT NULL)")
            conn.execute("INSERT INTO session_metadata VALUES (?, ?)", ("a2a-ctx-1", json.dumps(
                {"conversation_route": {"platform": "google_chat", "conversation": "gchat:spaces/A/threads/B",
                                        "context_id": "ctx-1"}})))
        adapter = kanban_chat_notify.ConversationNotifyAdapter(Platform.GOOGLE_CHAT, _Runner())
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append(argv)
            return _Proc(0, b'{"message_id":"m"}')

        with mock.patch.dict(os.environ, {kanban_chat_notify.SESSION_KV_DB_ENV: db}), \
                mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            result = asyncio.run(adapter.send("a2a-ctx-1", "- 3 nodes", metadata={"thread_id": "gchat:spaces/A/threads/B"}))
            missing = asyncio.run(adapter.send("a2a-ctx-gone", "- 3 nodes", metadata={"thread_id": "gchat:spaces/A/threads/B"}))
        self.assertTrue(result.success)
        self.assertEqual(list(calls[0]), ["a2a", "notify", "--platform", "google_chat", "--timeout", "60s",
                                          "--conversation", "gchat:spaces/A/threads/B", "--context", "ctx-1",
                                          "--", "- 3 nodes"])
        self.assertFalse(missing.success, "a session with no recorded route is a failed send, not a guess")
        self.assertEqual(len(calls), 1)

    def test_the_answer_flag_rides_only_a_conversation_post(self):
        # The report that settles an ask's plan is flagged --answer-to for the
        # gateway's rating controls; a home post never carries it (the CLI
        # would refuse the whole post) and neither does a keyed edit.
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        db = os.path.join(home.name, "session_kv.db")
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE session_metadata (session_id TEXT PRIMARY KEY, metadata TEXT NOT NULL)")
            conn.execute("INSERT INTO session_metadata VALUES (?, ?)", ("a2a-ctx-1", json.dumps(
                {"conversation_route": {"platform": "slack", "conversation": "slack:C1/1.2",
                                        "context_id": "ctx-1"}})))
        conversation = kanban_chat_notify.ConversationNotifyAdapter(Platform.SLACK, _Runner())
        home_route = kanban_chat_notify.ChatNotifyAdapter(Platform.SLACK, _Runner())
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append(list(argv))
            return _Proc(0, b'{"message_id":"m"}')

        flagged = {"thread_id": "slack:C1/1.2", kanban_chat_notify.ANSWER_METADATA_KEY: "plan-t_1-1"}
        with mock.patch.dict(os.environ, {kanban_chat_notify.SESSION_KV_DB_ENV: db}), \
                mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            asyncio.run(conversation.send("a2a-ctx-1", "the answer", metadata=flagged))
            asyncio.run(conversation.send("a2a-ctx-1", "a step", metadata={"thread_id": "slack:C1/1.2"}))
            asyncio.run(conversation.send("a2a-ctx-1", "plan", metadata={
                **flagged, kanban_chat_notify.UPDATE_METADATA_KEY: "plan"}))
            asyncio.run(home_route.send("C1", "home", metadata={"thread_id": "1.2",
                                                               kanban_chat_notify.ANSWER_METADATA_KEY: "plan-t_1-1"}))
        self.assertEqual(calls[0][-4:], ["--answer-to", "plan-t_1-1", "--", "the answer"])
        for argv in calls[1:]:
            self.assertNotIn("--answer-to", argv)

    def test_a_conversation_cards_wake_self_posts_into_the_bridge_session(self):
        # Push-capable, so the notifier still sends the report; but a wake is
        # self-posted into the bridge session (the source's chat_id) through
        # the API server, never run as a fresh-session turn.
        with mock.patch.dict(os.environ, {kanban_chat_notify.API_SERVER_KEY_ENV: "k"}):
            adapter = kanban_chat_notify.ConversationNotifyAdapter(Platform.GOOGLE_CHAT, _Runner())
        self.assertTrue(getattr(adapter, "supports_async_delivery", True), "push-capable, or the report is skipped")
        self.assertEqual((adapter._host, adapter._port, adapter._api_key), ("127.0.0.1", 8642, "k"))
        posted = []

        async def self_post(a, *, text, session_id):
            posted.append((a, text, session_id))

        wake_mod = types.ModuleType("gateway.wake")
        wake_mod._self_post_chat_completion = self_post
        event = types.SimpleNamespace(internal=True, text="[kanban] t_1 blocked",
                                      source=types.SimpleNamespace(chat_id="a2a-ctx-1"))
        with mock.patch.dict(sys.modules, {"gateway.wake": wake_mod}):
            asyncio.run(adapter.handle_message(event))
        self.assertEqual(posted, [(adapter, "[kanban] t_1 blocked", "a2a-ctx-1")])
        self.assertTrue(event._gateway_accepted)

    def test_a_slack_thread_goes_out_qualified_by_its_channel(self):
        # A Slack ts names no channel; the card's own channel rides with it so
        # the gateway can refuse a DM's or another channel's thread rather than
        # post it into home.
        adapter = kanban_chat_notify.ChatNotifyAdapter(Platform.SLACK, _Runner())
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append(argv)
            return _Proc(0, b'{"message_id":"m1","thread_id":"1.2"}', b"")

        with mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            sent = asyncio.run(adapter.send("D0DM", "- done", metadata={"thread_id": "1700000000.000100"}))
            unsent = asyncio.run(adapter.send("", "- done", metadata={"thread_id": "1700000000.000100"}))
        self.assertTrue(sent.success)
        argv = list(calls[0])
        self.assertEqual(argv[argv.index("--thread") + 1], "D0DM/1700000000.000100")
        self.assertFalse(unsent.success)
        self.assertEqual(len(calls), 1, "a Slack thread with no channel was sent")

    def test_a_chat_message_rides_as_a_file_with_its_update_key(self):
        # The gateway patches compose a kube-agents.chat/v1 object and hand it
        # to send_chat; it goes out as --chat-file (removed after the send) and
        # --update, the text still its fallback after "--".
        adapter = kanban_chat_notify.ChatNotifyAdapter(Platform.SLACK, _Runner())
        seen = {}

        async def fake_exec(*argv, **kwargs):
            argv = list(argv)
            path = argv[argv.index("--chat-file") + 1]
            seen["argv"], seen["path"] = argv, path
            seen["chat"] = json.loads(Path(path).read_text(encoding="utf-8"))
            seen["mode"] = os.stat(path).st_mode & 0o777
            return _Proc(0, b'{"message_id":"m1"}')

        chat = {"schema": "kube-agents.chat/v1", "headline": "3 nodes"}
        self.assertTrue(kanban_chat_notify.chat_route(adapter))
        with mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            result = asyncio.run(adapter.send_chat("C1", "3 nodes", chat, "plan", metadata={"thread_id": "1.2"}))
        self.assertTrue(result.success)
        self.assertEqual(seen["chat"], chat)
        self.assertEqual(seen["mode"], 0o600)
        argv = seen["argv"]
        self.assertEqual(argv[argv.index("--update") + 1], "plan")
        self.assertEqual(argv[argv.index("--thread") + 1], "C1/1.2")
        self.assertEqual(argv[-2:], ["--", "3 nodes"])
        self.assertFalse(Path(seen["path"]).exists(), "the chat file outlived the send")

    def test_the_report_post_carries_the_report_flag_and_a_note_does_not(self):
        # kanban_progress_lines marks the settled card's report post; a rolling
        # note on a console card shares the thread and the --reply-to task but
        # not the mark, so the gateway can tell them apart.
        adapter = kanban_chat_notify.ConversationNotifyAdapter(types.SimpleNamespace(value="console"), _Runner())
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append(list(argv))
            return _Proc(0, b'{"message_id":"n-1"}')

        thread = {"thread_id": "console:tab-1#task-7"}
        with mock.patch.object(kanban_chat_notify, "conversation_context", return_value="ctx-1"), \
                mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            asyncio.run(adapter.send("a2a-ctx-1", "np-quartz-7 is at 92%",
                                     metadata={**thread, kanban_chat_notify.REPORT_METADATA_KEY: True}))
            asyncio.run(adapter.send("a2a-ctx-1", "⏳ reading pod state", metadata=thread))
        report, note = calls
        self.assertIn("--report", report)
        self.assertEqual(report[report.index("--reply-to") + 1], "task-7")
        self.assertNotIn("--report", note)
        self.assertEqual(note[note.index("--reply-to") + 1], "task-7")

    def _report_argv(self, adapter, chat_id, content, metadata):
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append(list(argv))
            return _Proc(0, b'{"message_id":"n-1"}')

        with mock.patch.object(kanban_chat_notify, "conversation_context", return_value="ctx-1"), \
                mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            asyncio.run(adapter.send(chat_id, content, metadata=metadata))
        return calls[0]

    def test_a_completed_cards_actionable_report_carries_the_card_source(self):
        # The report kanban_notifier.store_incident_report stores a row for: a
        # completed card's, offering an option. --source kanban-triage rides
        # with --report and before the "--" that ends the flags, on every
        # conversation route.
        actionable = "@platform completed\n\n## What to do\n- **Option A**: roll back\n**To authorize:** reply `apply`."
        self.assertTrue(kanban_notifier.actionable_report(actionable))
        marks = {kanban_chat_notify.REPORT_METADATA_KEY: True, kanban_chat_notify.COMPLETED_REPORT_METADATA_KEY: True}
        for platform, thread in (("console", "console:tab-1#task-7"), ("slack", "slack:C1/1.2"), ("inject", "inject:eval-1")):
            adapter = kanban_chat_notify.ConversationNotifyAdapter(types.SimpleNamespace(value=platform), _Runner())
            argv = self._report_argv(adapter, "a2a-ctx-1", actionable, {"thread_id": thread, **marks})
            flags = argv[:argv.index("--")]
            self.assertEqual(flags.count("--source"), 1, platform)
            self.assertEqual(flags[flags.index("--source") + 1], "kanban-triage", platform)
            self.assertIn("--report", flags, platform)
            self.assertEqual(argv[-1], actionable, platform)

    def test_no_other_post_carries_a_source(self):
        # Each half of store_incident_report's condition is needed: a report
        # mark, the completed mark (a hard-wall block's reason has the report
        # mark alone) and an actionable text; a home-thread post never carries
        # --report, so never --source. A value in the metadata is never sent.
        actionable = "## What to do\n- Option A: roll back\n- Option B: scale up"
        plain = "Both pods are up. Seeded-a runs two."
        report = kanban_chat_notify.REPORT_METADATA_KEY
        completed = kanban_chat_notify.COMPLETED_REPORT_METADATA_KEY
        conversation = kanban_chat_notify.ConversationNotifyAdapter(types.SimpleNamespace(value="console"), _Runner())
        thread = {"thread_id": "console:tab-1#task-7"}
        for name, content, metadata in (
            ("a hard-wall reason", actionable, {**thread, report: True}),
            ("a completed report offering nothing", plain, {**thread, report: True, completed: True}),
            ("a progress note", actionable, {**thread, completed: True}),
            ("a completed mark that is not True", actionable, {**thread, report: True, completed: "yes"}),
            ("a value in the metadata", plain, {**thread, report: True, "source": "kanban-triage", "kage_source": "x"}),
        ):
            argv = self._report_argv(conversation, "a2a-ctx-1", content, metadata)
            self.assertNotIn("--source", argv[:argv.index("--")], name)
        home = kanban_chat_notify.ChatNotifyAdapter(Platform.SLACK, _Runner())
        argv = self._report_argv(home, "C1", actionable, {"thread_id": "1.2", report: True, completed: True})
        self.assertNotIn("--report", argv[:argv.index("--")])
        self.assertNotIn("--source", argv[:argv.index("--")])

    def test_without_the_notifier_module_the_report_carries_no_source(self):
        actionable = "## What to do\n- Option A: roll back"
        marks = {kanban_chat_notify.REPORT_METADATA_KEY: True, kanban_chat_notify.COMPLETED_REPORT_METADATA_KEY: True}
        with mock.patch.dict(sys.modules, {"kanban_notifier": None, "gateway.kanban_notifier": None}):
            self.assertFalse(kanban_chat_notify.stored_card_report(marks, actionable))
        with mock.patch.object(kanban_notifier, "actionable_report", side_effect=RuntimeError("boom")):
            self.assertFalse(kanban_chat_notify.stored_card_report(marks, actionable))
        self.assertTrue(kanban_chat_notify.stored_card_report(marks, actionable))

    def test_the_card_source_is_the_gateways_listed_one(self):
        # a2a/lib/cardsource.go spells the one value the gateway keeps a card's
        # report with; the notifier's row source, where it names one, is the
        # same word.
        go = (Path(__file__).resolve().parents[3] / "a2a" / "lib" / "cardsource.go").read_text(encoding="utf-8")
        self.assertIn(f'const IncidentSourceKanbanTriage = "{kanban_chat_notify.CARD_REPORT_SOURCE}"', go)
        self.assertIn("cardReportSources = []string{IncidentSourceKanbanTriage}", go)
        stored = getattr(kanban_notifier, "INCIDENT_SOURCE", kanban_chat_notify.CARD_REPORT_SOURCE)
        self.assertEqual(stored, kanban_chat_notify.CARD_REPORT_SOURCE)

    def test_a_chat_message_never_rides_without_its_text(self):
        adapter = kanban_chat_notify.ChatNotifyAdapter(Platform.SLACK, _Runner())
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append(list(argv))
            return _Proc(0, b"{}")

        with mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            asyncio.run(adapter.send_chat("C1", " ", {"schema": "kube-agents.chat/v1"}, metadata={"thread_id": "1.2"}))
        self.assertNotIn("--chat-file", calls[0])

    def test_a_marked_failure_reply_is_laid_out(self):
        # slack_ux_failure marks the reply to a failure wake for the length of
        # its send; the stand-in asks it for the chat message then.
        adapter = kanban_chat_notify.ChatNotifyAdapter(Platform.SLACK, _Runner())
        failure = types.ModuleType("slack_ux_failure")
        failure.chat_for = lambda content: {"schema": "kube-agents.chat/v1", "headline": content.split(".")[0] + "."}
        seen = []

        async def fake_exec(*argv, **kwargs):
            argv = list(argv)
            seen.append(json.loads(Path(argv[argv.index("--chat-file") + 1]).read_text()) if "--chat-file" in argv else None)
            return _Proc(0, b"{}")

        with mock.patch.dict(sys.modules, {"slack_ux_failure": failure}), \
                mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            asyncio.run(adapter.send("C1", "I couldn't find it. Try there?", metadata={"thread_id": "1.2"}))
        self.assertEqual(seen, [{"schema": "kube-agents.chat/v1", "headline": "I couldn't find it."}])

    def test_the_conversation_ask_is_read_back_from_the_route(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        db = os.path.join(home.name, "session_kv.db")
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE session_metadata (session_id TEXT PRIMARY KEY, metadata TEXT)")
            route = {"conversation_route": {"platform": "slack", "conversation": "slack:C1/1.2",
                                            "context_id": "ctx-1", "ask": "fleet"}}
            conn.execute("INSERT INTO session_metadata VALUES (?, ?)", ("a2a-ctx-1", json.dumps(route)))
        with mock.patch.dict(os.environ, {kanban_chat_notify.SESSION_KV_DB_ENV: db}):
            adapter = kanban_chat_notify.ConversationNotifyAdapter(Platform.SLACK, _Runner())
            self.assertEqual(adapter.ask("a2a-ctx-1"), "fleet")
            self.assertEqual(kanban_chat_notify.conversation_context("a2a-ctx-1"), "ctx-1")
            self.assertEqual(adapter.ask("a2a-ctx-gone"), "")

    def test_no_thread_is_a_new_thread(self):
        _, calls = self._send(0, b"{}")
        self.assertNotIn("--thread", calls[0][0])

    def test_a_refusal_is_a_failed_send(self):
        result, _ = self._send(1, err=b"a2a: notify: the gateway posted nothing")
        self.assertFalse(result.success)
        self.assertIn("posted nothing", result.error)

    def test_an_inject_report_goes_to_the_inject_route_and_a_bus_refusal_fails_it(self):
        # A card on an inject conversation is sent with --platform inject,
        # which the CLI publishes on chat.notify.inject. With no grant there
        # (any install rendered without the operator's eval flag) the bus
        # refuses it; the CLI exits 1 saying so, and the send fails as any
        # refused notify does: counted against the destination, the route
        # not marked down, and not read as "may have posted".
        adapter = kanban_chat_notify.ConversationNotifyAdapter(types.SimpleNamespace(value="inject"), _Runner())
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append(list(argv))
            return _Proc(1, err=b"a2a: notify: the bus refused it, so nothing was posted: permissions violation")

        with mock.patch.object(kanban_chat_notify, "conversation_context", return_value="ctx-1"), \
                mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            result = asyncio.run(adapter.send("a2a-ctx-1", "np-quartz-7 is at 92%",
                                              metadata={"thread_id": "inject:eval-1",
                                                        kanban_chat_notify.REPORT_METADATA_KEY: True}))
        self.assertFalse(result.success)
        self.assertIn("refused", result.error)
        self.assertFalse(adapter.route_down())
        argv = calls[0]
        self.assertEqual(argv[argv.index("--platform") + 1], "inject")
        self.assertEqual(argv[argv.index("--conversation") + 1], "inject:eval-1")
        self.assertEqual(argv[argv.index("--context") + 1], "ctx-1")
        self.assertIn("--report", argv)
        self.assertNotIn("--thread", argv)

    def test_outcome_unknown_is_not_a_failure(self):
        result, _ = self._send(kanban_chat_notify.NOTIFY_OUTCOME_UNKNOWN)
        self.assertTrue(result.success)

    def test_kept_by_the_gateway_is_not_a_failure(self):
        result, _ = self._send(kanban_chat_notify.NOTIFY_KEPT, err=b"kept for the digest")
        self.assertTrue(result.success)

    def test_route_unavailable_fails_and_marks_the_route_down(self):
        adapter = kanban_chat_notify.ChatNotifyAdapter(Platform.GOOGLE_CHAT, _Runner())

        async def fake_exec(*argv, **kwargs):
            return _Proc(kanban_chat_notify.NOTIFY_ROUTE_UNAVAILABLE, err=b"not armed")

        with mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec):
            result = asyncio.run(adapter.send("spaces/H", "x"))
        self.assertFalse(result.success)
        self.assertTrue(adapter.route_down())

    def test_a_timed_out_child_is_killed(self):
        adapter = kanban_chat_notify.ChatNotifyAdapter(Platform.GOOGLE_CHAT, _Runner())
        proc = mock.MagicMock()
        proc.returncode = None

        async def hang():
            await asyncio.sleep(10)

        async def wait():
            return 0

        proc.communicate = hang
        proc.wait = wait

        async def fake_exec(*argv, **kwargs):
            return proc

        with mock.patch.object(kanban_chat_notify.asyncio, "create_subprocess_exec", fake_exec), \
                mock.patch.object(kanban_chat_notify, "SEND_TIMEOUT_SECONDS", 0.05):
            result = asyncio.run(adapter.send("spaces/H", "x"))
        self.assertFalse(result.success)
        proc.kill.assert_called_once()

    def test_attachments_are_not_posted(self):
        adapter = kanban_chat_notify.ChatNotifyAdapter(Platform.GOOGLE_CHAT, _Runner())
        with mock.patch.object(adapter, "send") as send:
            result = asyncio.run(adapter._send_media_fallback_notice(
                "send_document", "document", "/opt/data/r.pdf", "spaces/H", None, None, None, file_name="r.pdf"))
        self.assertFalse(result.success)
        send.assert_not_called()


@dataclass
class _Event:
    id: int
    created_at: int


class FreshEventsTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = home.name
        patcher = mock.patch.dict(os.environ, {kanban_chat_notify.HERMES_HOME_ENV: self.home})
        patcher.start()
        self.addCleanup(patcher.stop)
        kanban_chat_notify._routed_since = None
        self.addCleanup(setattr, kanban_chat_notify, "_routed_since", None)

    def test_the_skip_is_once_per_install_not_a_standing_deadline(self):
        live = 1_000_000.0
        claim = {"sub": {"platform": "google_chat", "task_id": "t"}, "cursor": 9}
        backlog = _Event(1, int(live - kanban_chat_notify.STALE_EVENT_SECONDS - 1))
        with mock.patch.dict(os.environ, ROUTED):
            self.assertEqual(kanban_chat_notify.fresh_events(dict(claim, events=[backlog]), now=live)["events"], [])
            # A day later, after an outage: an event raised after routing went
            # live is delivered however old it is now.
            later = live + 24 * 3600
            held = _Event(2, int(live + 60))
            kept = kanban_chat_notify.fresh_events(dict(claim, events=[held]), now=later)
            self.assertEqual([ev.id for ev in kept["events"]], [2])
            # And a restart reads the recorded moment rather than starting over.
            kanban_chat_notify._routed_since = None
            kept = kanban_chat_notify.fresh_events(dict(claim, events=[held]), now=later)
            self.assertEqual([ev.id for ev in kept["events"]], [2])
        recorded = Path(self.home, kanban_chat_notify.ROUTED_SINCE_FILE).read_text().strip()
        self.assertEqual(float(recorded), live)

    def test_an_unreadable_record_falls_back_to_when_it_was_written(self):
        # A write cut short leaves an empty file, and nan, inf or a future time
        # is no go-live moment. Recording "now" instead would move the cutoff
        # forward and drop events that were not stale, so the record's mtime,
        # when it was written, stands in and is written back whole.
        path = Path(self.home, kanban_chat_notify.ROUTED_SINCE_FILE)
        live, now = 1_000_000.0, 1_000_000.0 + 24 * 3600
        for body in ("", "nan", "inf", "-inf", "1e400", str(now + 60), "garbage"):
            with self.subTest(body=body):
                path.write_text(body)
                os.utime(path, (live, live))
                kanban_chat_notify._routed_since = None
                self.assertEqual(kanban_chat_notify.routed_since(now), live)
                self.assertEqual(float(path.read_text().strip()), live)
                self.assertEqual(sorted(os.listdir(self.home)), [kanban_chat_notify.ROUTED_SINCE_FILE])

    def test_a_record_that_cannot_be_rewritten_still_yields_its_mtime(self):
        # The volume that cut the first write short may still be full or
        # read-only: the rewrite fails, and the mtime stands for this process
        # rather than the error escaping and halting routed delivery.
        path = Path(self.home, kanban_chat_notify.ROUTED_SINCE_FILE)
        live, now = 1_000_000.0, 1_000_000.0 + 3600
        path.write_text("")
        os.utime(path, (live, live))
        os.chmod(self.home, 0o500)
        self.addCleanup(os.chmod, self.home, 0o700)
        self.assertEqual(kanban_chat_notify.routed_since(now), live)

    def test_an_absent_record_is_written_whole_as_now(self):
        now = 1_000_000.0
        self.assertEqual(kanban_chat_notify.routed_since(now), now)
        self.assertEqual(os.listdir(self.home), [kanban_chat_notify.ROUTED_SINCE_FILE])
        self.assertEqual(float(Path(self.home, kanban_chat_notify.ROUTED_SINCE_FILE).read_text()), now)

    def test_stale_events_are_dropped_for_the_routed_platform_only(self):
        now = 1_000_000.0
        old, new = _Event(1, int(now - kanban_chat_notify.STALE_EVENT_SECONDS - 1)), _Event(2, int(now - 60))
        claim = {"sub": {"platform": "google_chat", "task_id": "t"}, "events": [old, new], "cursor": 2}
        with mock.patch.dict(os.environ, ROUTED):
            kept = kanban_chat_notify.fresh_events(claim, now=now)
            self.assertEqual([ev.id for ev in kept["events"]], [2])
            self.assertEqual(kept["cursor"], 2)
            other = dict(claim, sub={"platform": "slack", "task_id": "t"})
            self.assertEqual(len(kanban_chat_notify.fresh_events(other, now=now)["events"]), 2)
        self.assertIsNone(kanban_chat_notify.fresh_events(None))


class ContractTest(unittest.TestCase):
    """The notify contract has three spellings (Go, chat_notify.py, this module); hold the Python two together."""

    def test_the_python_copies_agree(self):
        scripts = Path(__file__).resolve().parents[3] / "agents" / "platform" / "scripts"
        sys.path.insert(0, str(scripts))
        try:
            import chat_notify
        finally:
            sys.path.remove(str(scripts))
        self.assertEqual(kanban_chat_notify.NOTIFY_PLATFORM_ENV, chat_notify.NOTIFY_PLATFORM_ENV)
        self.assertEqual(kanban_chat_notify.A2A_CLI, chat_notify.A2A_CLI)
        self.assertEqual(kanban_chat_notify.NOTIFY_OUTCOME_UNKNOWN, chat_notify.NOTIFY_OUTCOME_UNKNOWN)
        self.assertEqual(kanban_chat_notify.NOTIFY_ROUTE_UNAVAILABLE, chat_notify.NOTIFY_ROUTE_UNAVAILABLE)
        self.assertEqual(kanban_chat_notify.NOTIFY_KEPT, chat_notify.NOTIFY_KEPT)
        self.assertEqual(kanban_chat_notify.NOTIFY_WAIT_SECONDS, chat_notify.NOTIFY_WAIT_SECONDS)
        self.assertEqual(kanban_chat_notify.NOTIFY_CONNECT_SECONDS, chat_notify.NOTIFY_CONNECT_SECONDS)
        self.assertEqual(kanban_chat_notify.NOTIFY_MARGIN_SECONDS, chat_notify.NOTIFY_MARGIN_SECONDS)
        self.assertEqual(kanban_chat_notify.SEND_TIMEOUT_SECONDS, chat_notify.NOTIFY_SUBPROCESS_TIMEOUT_SECONDS)
        self.assertEqual(kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV, chat_notify.NOTIFY_CONVERSATIONS_ENV)
        self.assertEqual(kanban_chat_notify.PLATFORM_LIST_SEPARATOR, chat_notify.PLATFORM_LIST_SEPARATOR)
        self.assertEqual(kanban_chat_notify.platform_list("a, b,,a"), ["a", "b"])
        self.assertEqual(kanban_chat_notify.platform_list("a, b,,a"), chat_notify.platform_list("a, b,,a"))
        import kanban_event_routing
        listed = "google_chat, slack,,slack"
        with mock.patch.dict(os.environ, {kanban_event_routing.NOTIFY_CONVERSATIONS_ENV: listed}):
            self.assertEqual(kanban_event_routing._served_conversation_platforms(), ["google_chat", "slack"])
        self.assertEqual(chat_notify.platform_list(listed), ["google_chat", "slack"])

    def test_the_conversation_route_is_spelled_alike_where_it_is_written_and_read(self):
        # session_kv_server writes it, kanban_event_routing addresses the card
        # by it, and this module reads the context id back from it.
        import ast
        import kanban_event_routing
        scripts = Path(__file__).resolve().parents[3] / "agents" / "platform" / "scripts"
        tree = ast.parse((scripts / "session_kv_server.py").read_text())
        consts = {t.id: node.value for node in tree.body if isinstance(node, ast.Assign)
                  for t in node.targets if isinstance(t, ast.Name)}
        self.assertEqual(ast.literal_eval(consts["CONVERSATION_ROUTE_KEY"]), kanban_chat_notify.CONVERSATION_ROUTE_KEY)
        self.assertEqual(kanban_event_routing.CONVERSATION_ROUTE_KEY, kanban_chat_notify.CONVERSATION_ROUTE_KEY)
        self.assertEqual(kanban_event_routing.PLATFORM_LIST_SEPARATOR, kanban_chat_notify.PLATFORM_LIST_SEPARATOR)
        self.assertEqual(kanban_notifier.GATEWAY_PLATFORM_SEPARATOR, kanban_chat_notify.PLATFORM_LIST_SEPARATOR)
        self.assertEqual(sorted(ast.literal_eval(consts["CONVERSATION_KEY_PREFIXES"]).values()),
                         sorted(kanban_chat_notify.CONVERSATION_KEY_PREFIXES))
        self.assertEqual(ast.literal_eval(consts["SESSION_KV_DB_PATH"].args[1]) if isinstance(consts["SESSION_KV_DB_PATH"], ast.Call)
                         else None, kanban_chat_notify.SESSION_KV_DEFAULT_DB)


# The upstream shapes the applier anchors on and wraps, as in v2026.9.14.
_NOTIFIER_SOURCE = '''
def _adapter_for_subscription(runner, platform, sub, owner_profile):
    return runner.adapters.get(platform)


class _Collector:
    def _claim_for_sub(self, conn, slug, sub):
        return None

    def __init__(self, runner):
        self.profile_adapters = {}
        self.active_platforms = _platform_names(runner.adapters).union(
            *(_platform_names(m) for m in self.profile_adapters.values()))
'''


class ApplierTest(unittest.TestCase):
    def test_it_wraps_the_resolver_and_the_filter_once(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / apply_kanban_chat_notify.NOTIFIER_RELATIVE
            target.parent.mkdir(parents=True)
            target.write_text(_NOTIFIER_SOURCE)
            apply_kanban_chat_notify.apply(Path(root))
            patched = target.read_text()
            self.assertIn("self.active_platforms = _kage_chat_notify_active(", patched)
            self.assertIn("_kage_upstream_adapter_for_subscription = _adapter_for_subscription", patched)
            compile(patched, str(target), "exec")
            with self.assertRaises(SystemExit):
                apply_kanban_chat_notify.apply(Path(root))

    def test_a_drifted_anchor_fails_the_build(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / apply_kanban_chat_notify.NOTIFIER_RELATIVE
            target.parent.mkdir(parents=True)
            target.write_text(_NOTIFIER_SOURCE.replace("self.active_platforms =", "self.served ="))
            with self.assertRaises(SystemExit):
                apply_kanban_chat_notify.apply(Path(root))



@dataclass
class _Ev:
    id: int
    kind: str
    created_at: int
    payload: Optional[dict] = None


@dataclass
class _Task:
    result: str


class FoldsIntoRowTest(unittest.TestCase):
    """``_folds_into_row`` through its own query, against a board with the ``payload`` column it reads."""

    SUB = {"platform": "slack", "chat_id": "a2a-ctx-1", "thread_id": "slack:C1/1.2", "task_id": "t_c1"}

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(
            "CREATE TABLE tasks (id TEXT, status TEXT);"
            "CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, payload TEXT);"
            "CREATE TABLE kanban_notify_subs (task_id TEXT, platform TEXT, chat_id TEXT, thread_id TEXT);"
            "INSERT INTO tasks VALUES ('t_parent', 'running'), ('t_c1', 'done'), ('t_c2', 'running');"
            "INSERT INTO task_events (task_id, kind, payload) VALUES ('t_c1', 'created', '{\"creator_task_id\": \"t_parent\"}');"
            "INSERT INTO task_events (task_id, kind, payload) VALUES ('t_c2', 'created', '{\"creator_task_id\": \"t_parent\"}');"
        )
        self.conn.execute("INSERT INTO kanban_notify_subs VALUES ('t_parent', 'slack', ?, ?)",
                          (self.SUB["chat_id"], self.SUB["thread_id"]))
        flag = mock.patch.object(kanban_notifier, "slack_ux_on", side_effect=lambda p: str(p).lower() == "slack")
        flag.start()
        self.addCleanup(flag.stop)

    def test_a_child_beneath_an_open_fan_out_on_slack_folds(self):
        self.assertTrue(kanban_chat_notify._folds_into_row(self.conn, self.SUB))

    def test_not_once_the_parent_is_done(self):
        self.conn.execute("UPDATE tasks SET status = 'done' WHERE id = 't_parent'")
        self.assertFalse(kanban_chat_notify._folds_into_row(self.conn, self.SUB))

    def test_not_on_another_thread(self):
        self.assertFalse(kanban_chat_notify._folds_into_row(self.conn, dict(self.SUB, thread_id="slack:C1/9.9")))

    def test_not_with_the_flag_off(self):
        with mock.patch.object(kanban_notifier, "slack_ux_on", return_value=False):
            self.assertFalse(kanban_chat_notify._folds_into_row(self.conn, self.SUB))

    def test_a_child_beneath_an_open_fan_out_on_google_chat_folds_under_next(self):
        # The gateway draws the plan on Google Chat under next (kanban_notifier.chat_ux_on),
        # so a child's answer folds into its row there as on Slack; under today it does not.
        gsub = {"platform": "google_chat", "chat_id": "spaces/H", "thread_id": "spaces/H/threads/T", "task_id": "t_c1"}
        self.conn.execute("INSERT INTO kanban_notify_subs VALUES ('t_parent', 'google_chat', ?, ?)", (gsub["chat_id"], gsub["thread_id"]))
        fake = SimpleNamespace(enabled=lambda: True)
        modules = {"gateway": SimpleNamespace(slack_ux_reactions=fake), "gateway.slack_ux_reactions": fake}
        with mock.patch.dict(sys.modules, modules), mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "google_chat", "A2A_NOTIFY_CONVERSATIONS": "google_chat"}):
            self.assertTrue(kanban_chat_notify._folds_into_row(self.conn, gsub))
        with mock.patch.dict(sys.modules, modules), mock.patch.dict(os.environ, {"A2A_NOTIFY_PLATFORM": "", "A2A_NOTIFY_CONVERSATIONS": ""}):
            self.assertFalse(kanban_chat_notify._folds_into_row(self.conn, gsub))


class FoldFanoutTest(unittest.TestCase):
    """A fanned-out child's answer folds into its parent's on the routed path.

    The board is real SQLite with the columns the fold reads; the cursor
    writes (_rewind, _advance) are SQL against the same table, so a hold or a
    drop is judged by what the cursor really does. verify_kanban_chat_notify's
    check_fold runs the same through real Hermes."""

    THREAD = {"platform": "google_chat", "chat_id": "spaces/H", "thread_id": "spaces/H/threads/T"}

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, title TEXT);"
            "CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT);"
            "CREATE TABLE kanban_worker_children (child_id TEXT PRIMARY KEY, creator_id TEXT, created_at INTEGER);"
            "CREATE TABLE task_links (parent_id TEXT, child_id TEXT);"
            "CREATE TABLE kanban_notify_subs (task_id TEXT, platform TEXT, chat_id TEXT, thread_id TEXT,"
            " last_event_id INTEGER, last_ping_event_id INTEGER DEFAULT 0);"
        )
        self.conn.execute("INSERT INTO kanban_worker_children VALUES ('t_child', 't_parent', 1)")
        for task in ("t_child", "t_parent"):
            self.conn.execute("INSERT INTO kanban_notify_subs (task_id, platform, chat_id, thread_id, last_event_id) VALUES (?, ?, ?, ?, 0)",
                              (task, self.THREAD["platform"], self.THREAD["chat_id"], self.THREAD["thread_id"]))
        self.parent("running")
        for name, fake in (("_rewind", self._rewind), ("_advance", self._advance)):
            patcher = mock.patch.object(kanban_chat_notify, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, ROUTED)
        env.start()
        self.addCleanup(env.stop)
        kanban_chat_notify._FOLD_LOGGED.clear()

    def _rewind(self, conn, sub, claimed, to):
        cur = conn.execute("UPDATE kanban_notify_subs SET last_event_id = ? WHERE task_id = ? AND last_event_id = ?",
                           (to, sub["task_id"], claimed))
        return cur.rowcount > 0

    def _advance(self, conn, sub, frm, to):
        return self._rewind(conn, sub, frm, to)

    def cursor(self, task="t_child"):
        return self.conn.execute("SELECT last_event_id FROM kanban_notify_subs WHERE task_id = ?", (task,)).fetchone()[0]

    def parent(self, status, completed_event=None, delivered=None):
        self.conn.execute("INSERT OR REPLACE INTO tasks (id, status) VALUES ('t_parent', ?)", (status,))
        if completed_event is not None:
            self.conn.execute("INSERT INTO task_events VALUES (?, 't_parent', 'completed')", (completed_event,))
        if delivered is not None:
            self.conn.execute("UPDATE kanban_notify_subs SET last_event_id = ? WHERE task_id = 't_parent'", (delivered,))

    def claim(self, *events, committed=False):
        """A claim as kanban_notify_delivery reads it (cursor untouched), or,
        ``committed``, as upstream's claim commits it (cursor moved)."""
        old = events[0].id - 1
        self.conn.execute("UPDATE kanban_notify_subs SET last_event_id = ? WHERE task_id = 't_child'",
                          (events[-1].id if committed else old,))
        return {"sub": dict(self.THREAD, task_id="t_child"), "old_cursor": old, "cursor": events[-1].id, "events": list(events)}

    def fold(self, claim, now=2000):
        return kanban_chat_notify.fold_fanout(self.conn, claim, now=now)

    def test_the_answer_is_dropped_once_the_parents_answer_is_delivered(self):
        self.parent("done", completed_event=9, delivered=9)
        self.assertIsNone(self.fold(self.claim(_Ev(7, "completed", 1900))))
        self.assertEqual(self.cursor(), 7, "a dropped answer's cursor moves past it, or it is read again every tick")

    def test_a_drop_under_the_committed_claim_writes_nothing(self):
        self.parent("done", completed_event=9, delivered=9)
        self.assertIsNone(self.fold(self.claim(_Ev(7, "completed", 1900), committed=True)))
        self.assertEqual(self.cursor(), 7)

    def test_the_answer_is_held_while_the_parent_works(self):
        self.assertIsNone(self.fold(self.claim(_Ev(7, "completed", 1900))))
        self.assertEqual(self.cursor(), 6, "a hold under the read-only claim writes nothing")

    def test_an_answer_that_folds_into_its_plan_row_delivers_while_the_parent_works(self):
        # kanban_progress_lines settles the row and posts nothing; a hold would leave the row
        # running after the parent's answer, since the drop that follows never reaches the plan.
        claim = self.claim(_Ev(7, "completed", 1900))
        with mock.patch.object(kanban_chat_notify, "_folds_into_row", return_value=True):
            self.assertIs(self.fold(claim), claim)
        self.assertEqual(self.cursor(), 6, "delivered as claimed: the fold writes nothing")

    def test_an_answer_that_folds_into_its_row_is_still_dropped_after_the_parents_posted(self):
        self.parent("done", completed_event=9, delivered=9)
        with mock.patch.object(kanban_chat_notify, "_folds_into_row", return_value=True):
            self.assertIsNone(self.fold(self.claim(_Ev(7, "completed", 1900))))

    def test_no_plan_fold_without_the_slack_flag(self):
        # This class's thread is Google Chat; with the flag off, or under today where
        # the gateway serves nothing, it has no plan: the hold stands.
        self.assertFalse(kanban_chat_notify._folds_into_row(self.conn, dict(self.THREAD, task_id="t_child")))
        fake = SimpleNamespace(enabled=lambda: True)
        with mock.patch.dict(sys.modules, {"gateway": SimpleNamespace(slack_ux_reactions=fake), "gateway.slack_ux_reactions": fake}), \
                mock.patch.dict(os.environ, {kanban_chat_notify.NOTIFY_PLATFORM_ENV: "", kanban_chat_notify.NOTIFY_CONVERSATIONS_ENV: ""}):
            self.assertFalse(kanban_chat_notify._folds_into_row(self.conn, dict(self.THREAD, task_id="t_child")))

    def test_a_hold_under_the_committed_claim_rewinds(self):
        self.assertIsNone(self.fold(self.claim(_Ev(7, "completed", 1900), committed=True)))
        self.assertEqual(self.cursor(), 6, "a hold under the committed claim rewinds to just before the answer")

    def test_held_while_the_parents_answer_has_not_been_delivered(self):
        self.parent("done", completed_event=9, delivered=0)
        self.assertIsNone(self.fold(self.claim(_Ev(7, "completed", 1900))))
        self.assertEqual(self.cursor(), 6, "held, not dropped: the cursor stays before the answer")

    def test_events_before_a_held_answer_still_deliver(self):
        got = self.fold(self.claim(_Ev(5, "blocked", 1800), _Ev(7, "completed", 1900)))
        self.assertEqual([e.id for e in got["events"]], [5])
        self.assertEqual(got["cursor"], 6)

    def test_a_parent_that_blocks_releases_its_childs_answer(self):
        # Blocked is where a failed, gave_up, crashed or timed-out card lands.
        self.parent("blocked")
        claim = self.claim(_Ev(7, "completed", 1900))
        self.assertIs(self.fold(claim), claim)

    def test_a_hold_that_runs_out_posts_the_answer_as_interim(self):
        # A fan-out whose children finish far apart: the parent still works,
        # so the child's answer posts, led so it does not read as the answer.
        self.conn.execute("INSERT INTO tasks (id, status, title) VALUES ('t_child', 'done', 'prod-eu')")
        claim = self.claim(_Ev(7, "completed", 2000 - kanban_chat_notify.FOLD_HOLD_SECONDS - 1, {"summary": "3 nodes"}))
        got = self.fold(claim)
        self.assertEqual([e.id for e in got["events"]], [7])
        self.assertTrue(got["events"][0].payload["summary"].startswith("Interim result from prod-eu"), got["events"][0].payload)

    def test_the_hold_outlasts_a_slow_fan_out(self):
        # Children of a fleet-wide fan-out can finish an hour apart.
        self.assertIsNone(self.fold(self.claim(_Ev(7, "completed", 2000 - 3600))))

    def test_a_parent_whose_answer_pinged_counts_as_delivered(self):
        # The parent's text posted (ping recorded) but its wake has not
        # advanced the durable cursor yet: its answer is in the thread.
        self.parent("done", completed_event=9, delivered=0)
        self.ping(9, task="t_parent")
        self.assertIsNone(self.fold(self.claim(_Ev(7, "completed", 1900))))
        self.assertEqual(self.cursor(), 7, "dropped, not held")

    def test_a_late_answer_posts_and_says_it_is_late(self):
        # The parent answered first (completed over a live child); the child's
        # answer still posts, led so it does not read as a duplicate.
        self.conn.execute("INSERT INTO tasks VALUES ('t_child', 'done', 'count pods (delegate)')")
        self.parent("done", completed_event=5, delivered=5)
        claim = self.claim(_Ev(7, "completed", 1900, {"summary": "13 pods"}))
        claim["task"] = _Task(result="13 pods, all healthy")
        got = self.fold(claim)
        self.assertEqual([e.id for e in got["events"]], [7])
        self.assertEqual(got["events"][0].payload["summary"], "Late result from count pods (delegate):\n13 pods")
        self.assertEqual(got["task"].result, "Late result from count pods (delegate):\n13 pods, all healthy")

    def test_an_answer_ahead_of_an_undelivered_parent_is_not_called_late(self):
        self.parent("done", completed_event=5, delivered=0)
        claim = self.claim(_Ev(7, "completed", 1900, {"summary": "13 pods"}))
        self.assertIs(self.fold(claim), claim)

    def test_a_parent_whose_subscription_is_gone_does_not_fold(self):
        # The notifier unsubscribes a sub after repeated send failures.
        self.conn.execute("DELETE FROM kanban_notify_subs WHERE task_id = 't_parent'")
        self.parent("done", completed_event=9)
        claim = self.claim(_Ev(7, "completed", 1900))
        self.assertIs(self.fold(claim), claim)

    def test_a_continuation_child_is_never_folded(self):
        self.conn.execute("INSERT INTO task_links VALUES ('t_parent', 't_child')")
        self.parent("done", completed_event=9, delivered=9)
        claim = self.claim(_Ev(7, "completed", 1900))
        self.assertIs(self.fold(claim), claim)

    def test_a_parent_on_another_thread_does_not_fold(self):
        self.conn.execute("UPDATE kanban_notify_subs SET thread_id = 'spaces/H/threads/OTHER' WHERE task_id = 't_parent'")
        self.parent("done", completed_event=9, delivered=9)
        claim = self.claim(_Ev(7, "completed", 1900))
        self.assertIs(self.fold(claim), claim)

    def test_only_completed_events_fold(self):
        self.parent("done", completed_event=9, delivered=9)
        claim = self.claim(_Ev(6, "gave_up", 1900))
        self.assertIs(self.fold(claim), claim)

    def test_a_failed_rewind_delivers_rather_than_loses(self):
        # Another notifier moved the cursor first, so the CAS rewind fails.
        claim = self.claim(_Ev(7, "completed", 1900), committed=True)
        with mock.patch.object(kanban_chat_notify, "_rewind", return_value=False):
            self.assertEqual([e.id for e in self.fold(claim)["events"]], [7])

    def test_the_hermes_path_is_untouched(self):
        self.parent("done", completed_event=9, delivered=9)
        claim = self.claim(_Ev(7, "completed", 1900))
        with mock.patch.dict(os.environ, UNROUTED):
            self.assertIs(self.fold(claim), claim)

    def test_no_children_table_delivers_as_upstream(self):
        self.conn.execute("DROP TABLE kanban_worker_children")
        claim = self.claim(_Ev(7, "completed", 1900))
        self.assertIs(self.fold(claim), claim)

    def ping(self, event_id, task="t_child"):
        self.conn.execute("UPDATE kanban_notify_subs SET last_ping_event_id = ? WHERE task_id = ?", (event_id, task))

    def test_a_dropped_answer_whose_ping_landed_still_moves_the_cursor(self):
        # The child's ping posted, its wake failed, so the durable cursor
        # stayed behind; the drop must still move it past the answer.
        self.parent("done", completed_event=9, delivered=9)
        claim = self.claim(_Ev(7, "completed", 1900))
        self.ping(7)
        self.assertIsNone(self.fold(claim))
        self.assertEqual(self.cursor(), 7)

    def test_a_ping_does_not_make_a_read_only_claim_look_committed(self):
        claim = self.claim(_Ev(7, "completed", 1900))
        self.ping(7)
        self.assertIsNone(self.fold(claim), "held, not released: the ping is not a committed claim")
        self.assertEqual(self.cursor(), 6)

    def test_an_archived_parent_with_no_subscription_releases_the_answer(self):
        # The notifier drops a sub both after an archived card's last events
        # and after repeated send failures; the row cannot tell which, so the
        # child's answer is not risked.
        self.parent("archived", completed_event=9)
        self.conn.execute("DELETE FROM kanban_notify_subs WHERE task_id = 't_parent'")
        claim = self.claim(_Ev(7, "completed", 1900))
        self.assertIs(self.fold(claim), claim)

    def test_a_drop_after_a_hold_is_logged(self):
        with self.assertLogs(kanban_chat_notify.logger, level="DEBUG") as logs:
            self.fold(self.claim(_Ev(7, "completed", 1900)))
            self.parent("done", completed_event=9, delivered=9)
            self.fold(self.claim(_Ev(7, "completed", 1900)))
        infos = [r.getMessage() for r in logs.records if r.levelname == "INFO"]
        self.assertTrue(any("holding" in m for m in infos) and any("folded" in m for m in infos), infos)

    def test_a_hold_logs_once(self):
        with self.assertLogs(kanban_chat_notify.logger, level="DEBUG") as logs:
            for _ in range(3):
                self.fold(self.claim(_Ev(7, "completed", 1900)))
        infos = [r for r in logs.records if r.levelname == "INFO" and "holding" in r.getMessage()]
        self.assertEqual(len(infos), 1)

if __name__ == "__main__":
    unittest.main()
