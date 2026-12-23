"""Tests for chat_notify: the switch from `hermes send` to the gateway's chat.notify route."""

import ast
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_notify  # noqa: E402
import chat_platforms  # noqa: E402

ROUTED = {chat_notify.NOTIFY_PLATFORM_ENV: "google_chat"}


class HomeFileTest(unittest.TestCase):
    """The home channel the operator projects into the pod as a file.

    A learned channel is never rendered into the pod env; ``routed_platforms``
    and ``home_file_value`` take it from the file, and read it on every call
    because the kubelet refreshes it in place.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        env = mock.patch.dict(os.environ, {
            chat_notify.NOTIFY_PLATFORM_ENV: "",
            chat_notify.NOTIFY_CONVERSATIONS_ENV: "slack",
        })
        env.start()
        self.addCleanup(env.stop)
        directory = mock.patch.object(chat_notify, "HOME_FILE_DIR", self.dir)
        directory.start()
        self.addCleanup(directory.stop)

    def _write(self, text):
        with open(os.path.join(self.dir, chat_notify.HOME_FILE_KEY), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_a_projected_channel_routes_slack_and_names_the_home(self):
        self._write("C0FILE\n")
        self.assertEqual(chat_notify.home_file_value(), "C0FILE")
        self.assertEqual(chat_notify.routed_platforms(), ["slack"])
        self.assertTrue(chat_notify.routes("slack"))

    def test_the_file_adds_slack_to_a_non_empty_env(self):
        self._write("C0FILE\n")
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: "google_chat"}):
            self.assertEqual(chat_notify.routed_platforms(), ["google_chat", "slack"])

    def test_an_empty_or_absent_file_leaves_the_armed_route(self):
        # The directory is mounted and empty: the Optional volume before the
        # operator writes the ConfigMap. Mounted, no home: the armed route
        # keeps its posts for the gateway's digest.
        self.assertEqual(chat_notify.home_file(), ("", True))
        self.assertEqual(chat_notify.home_file_value(), "")
        self._write("")
        self.assertEqual(chat_notify.home_file(), ("", True))
        self.assertEqual(chat_notify.routed_platforms(), ["slack"])
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_CONVERSATIONS_ENV: ""}):
            self.assertEqual(chat_notify.routed_platforms(), [])
        self._write("   \n")
        self.assertEqual(chat_notify.home_file_value(), "")

    def test_the_file_routes_only_the_platform_the_gateway_holds(self):
        self._write("C0FILE\n")
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_CONVERSATIONS_ENV: "google_chat"}):
            self.assertEqual(chat_notify.routed_platforms(), ["google_chat"])
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_CONVERSATIONS_ENV: ""}):
            self.assertEqual(chat_notify.routed_platforms(), [])

    def test_the_file_is_read_on_every_call(self):
        self._write("C0ONE\n")
        self.assertEqual(chat_notify.home_file_value(), "C0ONE")
        self._write("C0TWO\n")
        self.assertEqual(chat_notify.home_file_value(), "C0TWO")
        os.unlink(os.path.join(self.dir, chat_notify.HOME_FILE_KEY))
        self.assertEqual(chat_notify.home_file_value(), "")

    def test_a_file_that_is_not_text_reads_as_nothing(self):
        with open(os.path.join(self.dir, chat_notify.HOME_FILE_KEY), "wb") as handle:
            handle.write(b"\xff\xfe\x00C0")
        self.assertEqual(chat_notify.home_file(), ("", True))
        self.assertEqual(chat_notify.routed_platforms(), ["slack"])

    def test_a_missing_directory_reads_as_nothing(self):
        with mock.patch.object(chat_notify, "HOME_FILE_DIR", os.path.join(self.dir, "absent")):
            self.assertEqual(chat_notify.home_file(), ("", False))
            self.assertEqual(chat_notify.home_file_value(), "")
            self.assertEqual(chat_notify.routed_platforms(), ["slack"])


class HomePostPlatformsTest(unittest.TestCase):
    """The operator lists the armed routes with a CR home channel; the agent
    adds Slack when the projected file names a channel, and with no list at
    all sends home posts to Slack's file channel or else to every armed route.
    The home-channel variables count for nothing: Hermes strips them from the
    processes it spawns, so every process must compute the same list without
    them."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        env = mock.patch.dict(os.environ, {
            chat_notify.NOTIFY_PLATFORM_ENV: "",
            chat_notify.NOTIFY_CONVERSATIONS_ENV: "google_chat,slack",
            "GOOGLE_CHAT_HOME_CHANNEL": "",
            "SLACK_HOME_CHANNEL": "",
        })
        env.start()
        self.addCleanup(env.stop)
        directory = mock.patch.object(chat_notify, "HOME_FILE_DIR", self.dir)
        directory.start()
        self.addCleanup(directory.stop)

    def _write(self, text):
        with open(os.path.join(self.dir, chat_notify.HOME_FILE_KEY), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_a_chat_home_alone_takes_the_home_posts(self):
        os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = "google_chat"
        self._write("")
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat"])
        self.assertFalse(chat_notify.routes("slack"))

    def test_a_learned_slack_channel_joins_a_chat_home(self):
        os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = "google_chat"
        self._write("C1\n")
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat", "slack"])

    def test_with_no_cr_home_a_slack_file_channel_takes_the_home_posts(self):
        self._write("C1\n")
        self.assertEqual(chat_notify.routed_platforms(), ["slack"])

    def test_with_no_home_anywhere_every_armed_route_keeps_its_posts(self):
        self._write("   \n")
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat", "slack"])

    def test_a_home_less_chat_only_install_stays_routed(self):
        os.environ[chat_notify.NOTIFY_CONVERSATIONS_ENV] = "google_chat"
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat"])

    def test_slack_is_not_added_twice(self):
        os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = "slack"
        self._write("C1\n")
        self.assertEqual(chat_notify.routed_platforms(), ["slack"])

    def test_both_cr_homes_are_the_list(self):
        os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = "google_chat,slack"
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat", "slack"])
        self._write("C1\n")
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat", "slack"])

    def test_no_armed_route_routes_nothing(self):
        os.environ[chat_notify.NOTIFY_CONVERSATIONS_ENV] = ""
        self._write("C1\n")
        self.assertEqual(chat_notify.routed_platforms(), [])

    def test_the_home_channel_variables_count_for_nothing(self):
        os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = "google_chat,slack"
        os.environ["GOOGLE_CHAT_HOME_CHANNEL"] = "spaces/A"
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat", "slack"])
        os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = ""
        os.environ["SLACK_HOME_CHANNEL"] = "C1"
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat", "slack"])


    def _write_gchat(self, text):
        with open(os.path.join(self.dir, chat_notify.GCHAT_HOME_FILE_KEY), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_a_learned_chat_space_takes_the_home_posts(self):
        self._write("")
        self._write_gchat("spaces/AAA\n")
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat"])
        self.assertFalse(chat_notify.routes("slack"))

    def test_a_learned_home_never_outranks_a_configured_one(self):
        # (A2A_NOTIFY_PLATFORM, slack_home, gchat_home, expected): configured
        # platforms first, then learned ones, Chat before Slack in each group.
        rows = (
            ("slack", "C1\n", "spaces/AAA\n", ["slack", "google_chat"]),
            ("slack", "", "spaces/AAA\n", ["slack", "google_chat"]),
            ("google_chat", "C1\n", "spaces/AAA\n", ["google_chat", "slack"]),
            ("google_chat", "C1\n", "", ["google_chat", "slack"]),
            ("", "C1\n", "spaces/AAA\n", ["google_chat", "slack"]),
            ("google_chat,slack", "C1\n", "spaces/AAA\n", ["google_chat", "slack"]),
        )
        for listed, slack_file, gchat_file, expected in rows:
            with self.subTest(listed=listed, slack=slack_file, gchat=gchat_file):
                os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = listed
                self._write(slack_file)
                self._write_gchat(gchat_file)
                self.assertEqual(chat_notify.home_platforms(), expected)
                self.assertEqual(chat_notify.routed_platforms(), expected)

    def test_both_learned_homes_are_the_list(self):
        self._write("C1\n")
        self._write_gchat("spaces/AAA\n")
        self.assertEqual(chat_notify.routed_platforms(), ["google_chat", "slack"])

    def test_a_chat_file_counts_only_while_the_gateway_holds_chat(self):
        os.environ[chat_notify.NOTIFY_CONVERSATIONS_ENV] = "slack"
        self._write_gchat("spaces/AAA\n")
        self.assertEqual(chat_notify.home_platforms(), [])
        self.assertEqual(chat_notify.routed_platforms(), ["slack"])

    def test_an_empty_or_missing_chat_file_names_no_home(self):
        self._write_gchat("  \n")
        self.assertEqual(chat_notify.home_platforms(), [])
        os.remove(os.path.join(self.dir, chat_notify.GCHAT_HOME_FILE_KEY))
        self.assertEqual(chat_notify.home_platforms(), [])
        self.assertEqual(chat_notify.home_file(chat_notify.GCHAT_HOME_FILE_KEY), ("", True))

    def test_in_routed_order_moves_only_the_routed_platforms(self):
        os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = "slack"
        self._write("")
        self._write_gchat("spaces/AAA\n")
        self.assertEqual(chat_notify.in_routed_order(["google_chat", "slack"]), ["slack", "google_chat"])
        self.assertEqual(chat_notify.in_routed_order(["google_chat", "teams", "slack"]), ["slack", "teams", "google_chat"])
        self.assertEqual(chat_notify.in_routed_order(["slack"]), ["slack"])
        self.assertEqual(chat_notify.in_routed_order([]), [])
        # No routed platform, as where the gateway serves none: unchanged.
        os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = ""
        os.environ[chat_notify.NOTIFY_CONVERSATIONS_ENV] = ""
        self.assertEqual(chat_notify.in_routed_order(["google_chat", "slack"]), ["google_chat", "slack"])

    def test_any_home_file_value_reads_both_files(self):
        self._write("")
        self.assertFalse(chat_notify.any_home_file_value())
        self._write_gchat("spaces/AAA\n")
        self.assertTrue(chat_notify.any_home_file_value())
        self._write_gchat("")
        self._write("C1\n")
        self.assertTrue(chat_notify.any_home_file_value())

    def test_home_platforms_names_only_a_platform_with_a_home_channel(self):
        # (A2A_NOTIFY_PLATFORM, A2A_NOTIFY_CONVERSATIONS, projected file or None, expected)
        rows = (
            (None, "google_chat,slack", None, []),
            ("google_chat", "google_chat,slack", None, ["google_chat"]),
            (None, "google_chat,slack", "C0BUCG2F43E", ["slack"]),
            ("google_chat", "google_chat,slack", "C0BUCG2F43E", ["google_chat", "slack"]),
            (None, "google_chat", "C0BUCG2F43E", []),
        )
        path = os.path.join(self.dir, chat_notify.HOME_FILE_KEY)
        for platform, conversations, file_value, expected in rows:
            with self.subTest(platform=platform, conversations=conversations, file=file_value):
                os.environ.pop(chat_notify.NOTIFY_PLATFORM_ENV, None)
                if platform is not None:
                    os.environ[chat_notify.NOTIFY_PLATFORM_ENV] = platform
                os.environ[chat_notify.NOTIFY_CONVERSATIONS_ENV] = conversations
                if file_value is None:
                    if os.path.exists(path):
                        os.remove(path)
                else:
                    self._write(file_value)
                self.assertEqual(chat_notify.home_platforms(), expected)

class PlatformListTest(unittest.TestCase):
    """Both env vars carry a comma-separated list of platforms; one value is a list of one."""

    def test_a_list_parses_stripped_deduped_in_order(self):
        self.assertEqual(chat_notify.platform_list("google_chat, slack,,slack"), ["google_chat", "slack"])
        self.assertEqual(chat_notify.platform_list("  "), [])
        self.assertEqual(chat_notify.platform_list(" slack "), ["slack"])

    def test_both_env_vars_read_as_lists(self):
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: "google_chat,slack",
                                          chat_notify.NOTIFY_CONVERSATIONS_ENV: "slack, google_chat"}, clear=False):
            self.assertEqual(chat_notify.routed_platforms(), ["google_chat", "slack"])
            self.assertEqual(chat_notify.gateway_platforms(), ["slack", "google_chat"])
            self.assertTrue(chat_notify.routes("slack"))
            self.assertTrue(chat_notify.routes("google_chat"))
            self.assertFalse(chat_notify.routes("discord"))

    def test_a_single_value_is_a_list_of_one(self):
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: "google_chat"}, clear=False):
            self.assertEqual(chat_notify.routed_platforms(), ["google_chat"])


class CommandTest(unittest.TestCase):
    def test_unrouted_targets_keep_hermes_send(self):
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: ""}):
            self.assertEqual(
                chat_notify.command("google_chat", "hi"),
                ["hermes", "send", "--json", "--to", "google_chat", "hi"],
            )
            self.assertEqual(
                chat_notify.command("slack:C1:123.4", "hi", json_output=False, hermes_bin="/opt/hermes"),
                ["/opt/hermes", "send", "--to", "slack:C1:123.4", "hi"],
            )

    def test_the_routed_platform_goes_through_the_gateway(self):
        with mock.patch.dict(os.environ, ROUTED):
            self.assertEqual(
                chat_notify.command("google_chat", "alert"),
                ["a2a", "notify", "--platform", "google_chat", "--", "alert"],
            )
            # A threaded target replies on the thread; the chat id is not
            # forwarded, because the thread names its own space.
            self.assertEqual(
                chat_notify.command("google_chat:spaces/H:spaces/H/threads/T", "follow-up", json_output=False),
                ["a2a", "notify", "--platform", "google_chat", "--thread", "spaces/H/threads/T", "--", "follow-up"],
            )
            # A chat id with no thread is a new thread in the home channel.
            self.assertEqual(
                chat_notify.command("google_chat:spaces/H", "x"),
                ["a2a", "notify", "--platform", "google_chat", "--", "x"],
            )

    def test_a_teams_thread_target_keeps_its_colon(self):
        # Every Teams conversation id carries a ":" ("19:…", "a:…"), and the
        # relay names a Teams thread's chat by the thread itself, so the
        # target is "teams:<id>:<id>"; the thread must come out whole.
        home = "19:abc@thread.tacv2"
        thread = home + ";messageid=1794603936403"
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: "teams"}):
            self.assertEqual(
                chat_notify.command(f"teams:{thread}:{thread}", "follow-up", json_output=False),
                ["a2a", "notify", "--platform", "teams", "--thread", thread, "--", "follow-up"],
            )
            self.assertEqual(
                chat_notify.command(f"teams:{home}:{thread}", "follow-up"),
                ["a2a", "notify", "--platform", "teams", "--thread", thread, "--", "follow-up"],
            )
            # A personal chat threads nothing: the chat is the thread.
            self.assertEqual(
                chat_notify.command("teams:a:1Uxx:a:1Uxx", "x")[4:6], ["--thread", "a:1Uxx"])
            # A bare conversation, and no conversation, are home posts.
            self.assertEqual(
                chat_notify.command(f"teams:{home}", "x"), ["a2a", "notify", "--platform", "teams", "--", "x"])
            self.assertEqual(
                chat_notify.command("teams", "x"), ["a2a", "notify", "--platform", "teams", "--", "x"])

    def test_text_that_looks_like_a_flag_stays_text(self):
        # "--" ends the CLI's flags, so a bullet, a rule, a negative number, or
        # a message that is exactly a valid flag cannot redirect the post or
        # make the CLI read stdin.
        with mock.patch.dict(os.environ, ROUTED):
            for text in ("- pod crashlooping", "--- Daily report", "-1 nodes down", "--thread=spaces/X/threads/Y", "-"):
                self.assertEqual(chat_notify.command("google_chat", text)[-2:], ["--", text])

    def test_an_update_key_rides_the_gateway_path_only(self):
        # The event alert's key, which lets its triage edit it in place under
        # next; hermes send has no such key.
        with mock.patch.dict(os.environ, ROUTED):
            self.assertEqual(
                chat_notify.command("google_chat", "alert", update=chat_notify.alert_update_key("k8s-evt-1")),
                ["a2a", "notify", "--platform", "google_chat", "--update", "alert-k8s-evt-1", "--", "alert"],
            )
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: ""}):
            self.assertEqual(
                chat_notify.command("google_chat", "alert", update=chat_notify.alert_update_key("k8s-evt-1")),
                ["hermes", "send", "--json", "--to", "google_chat", "alert"],
            )

    def test_a_caller_deadline_becomes_the_cli_wait(self):
        with mock.patch.dict(os.environ, ROUTED):
            argv = chat_notify.command("google_chat", "x", wait_seconds=12.7)
        self.assertEqual(argv[4:6], ["--timeout", "12s"])

    def test_the_kill_timeout_covers_the_cli_for_a_routed_platform_only(self):
        with mock.patch.dict(os.environ, ROUTED):
            self.assertEqual(chat_notify.subprocess_timeout("google_chat", 30), chat_notify.NOTIFY_SUBPROCESS_TIMEOUT_SECONDS)
            self.assertEqual(chat_notify.subprocess_timeout("google_chat:spaces/H:spaces/H/threads/T", None),
                             chat_notify.NOTIFY_SUBPROCESS_TIMEOUT_SECONDS)
            self.assertEqual(chat_notify.subprocess_timeout("slack", 30), 30)
            self.assertIsNone(chat_notify.subprocess_timeout("slack", None))

    def test_only_the_routed_platform_is_rerouted(self):
        with mock.patch.dict(os.environ, ROUTED):
            self.assertEqual(chat_notify.command("slack", "x")[:2], ["hermes", "send"])

    def test_a_blank_value_routes_nothing(self):
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: "  "}):
            self.assertFalse(chat_notify.routes("google_chat"))
            self.assertFalse(chat_notify.routes(""))


class ThreadFromResponseTest(unittest.TestCase):
    def test_the_gateways_thread_wins(self):
        resp = {"message_id": "spaces/H/messages/M1.M1", "thread_id": "spaces/H/threads/T9"}
        self.assertEqual(chat_notify.thread_from_response("google_chat", resp), "spaces/H/threads/T9")

    def test_hermes_google_chat_thread_is_derived_from_the_message(self):
        resp = {"message_id": "spaces/H/messages/M1.M1"}
        self.assertEqual(chat_notify.thread_from_response("google_chat", resp), "spaces/H/threads/M1")

    def test_other_platforms_use_the_message_id(self):
        self.assertEqual(chat_notify.thread_from_response("slack", {"message_id": "123.456"}), "123.456")

    def test_no_message_no_thread(self):
        self.assertEqual(chat_notify.thread_from_response("google_chat", {}), "")
        self.assertEqual(chat_notify.thread_from_response("google_chat", None), "")


class EnabledPlatformsTest(unittest.TestCase):
    """The managed scope says the Hermes platform is off for a gateway-held backend; the routed platform still counts."""

    def test_managed_false_does_not_hide_the_routed_platform(self):
        with mock.patch.object(chat_platforms, "_platforms_enabled_in", return_value={"google_chat": False, "slack": True}), \
                mock.patch.dict(os.environ, ROUTED):
            self.assertEqual(chat_platforms.enabled_chat_platforms(), ["google_chat", "slack"])

    def test_without_the_route_managed_false_still_wins(self):
        with mock.patch.object(chat_platforms, "_platforms_enabled_in", return_value={"google_chat": False, "slack": True}), \
                mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: ""}):
            self.assertEqual(chat_platforms.enabled_chat_platforms(), ["slack"])


def _completed(stdout: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


class SessionKVCallersTest(unittest.TestCase):
    """The alert path and the cron relay post through the gateway, and read its thread."""

    @classmethod
    def setUpClass(cls):
        # The server opens its SQLite file at import; point it somewhere
        # writable first, as test_session_kv_server.py does. Not a skip on
        # failure: a caller test that skips is the gap this file exists for.
        os.environ.setdefault("SESSION_KV_DB_PATH", os.path.join(tempfile.mkdtemp(), "sessions.db"))
        import session_kv_server  # noqa: F401
        cls.skv = sys.modules["session_kv_server"]

    def test_the_alert_goes_through_the_gateway_and_threads_on_its_answer(self):
        answer = json.dumps({"message_id": "spaces/H/messages/X.X", "thread_id": "spaces/H/threads/REAL"})
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(self.skv.subprocess, "run", return_value=_completed(answer)) as run:
            thread = self.skv._post_initial_alert("google_chat", "Warning: pod crashlooping", "k8s-evt-9")
        self.assertEqual(run.call_args.args[0][:4], ["a2a", "notify", "--platform", "google_chat"])
        self.assertEqual(thread, "spaces/H/threads/REAL")
        # Its own update key, so the triage can edit this alert in place.
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--update") + 1], chat_notify.alert_update_key("k8s-evt-9"))

    def test_the_relay_replies_on_a_known_thread_through_the_gateway(self):
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(self.skv.subprocess, "run", return_value=_completed('{"message_id":"m"}')) as run:
            thread = self.skv._send_to_chat("google_chat", "report", "spaces/H", "spaces/H/threads/T")
        self.assertIn("--thread", run.call_args.args[0])
        self.assertEqual(thread, "spaces/H/threads/T")

    def test_no_answer_in_time_is_treated_as_sent(self):
        # Outcome unknown: the alert may be in the channel, so the alert path
        # must not fall through and send it again.
        err = subprocess.CalledProcessError(chat_notify.NOTIFY_OUTCOME_UNKNOWN, ["a2a"], stderr="no answer")
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(self.skv.subprocess, "run", side_effect=err):
            self.assertEqual(self.skv._post_initial_alert("google_chat", "Warning"), self.skv.ALERT_SENT_WITHOUT_THREAD)

    def test_the_relay_treats_exit_3_as_sent_without_a_thread(self):
        err = subprocess.CalledProcessError(chat_notify.NOTIFY_OUTCOME_UNKNOWN, ["a2a"], stderr="no answer")
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(self.skv.subprocess, "run", side_effect=err):
            self.assertEqual(self.skv._send_to_chat("google_chat", "report"), self.skv.ALERT_SENT_WITHOUT_THREAD)

    def test_the_relay_keeps_a_known_thread_on_exit_3(self):
        # A reply into a thread the report already has keeps that thread when
        # the outcome is unknown, as it does on success, so the leg is still
        # registered and its incident row updated.
        err = subprocess.CalledProcessError(chat_notify.NOTIFY_OUTCOME_UNKNOWN, ["a2a"], stderr="no answer")
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(self.skv.subprocess, "run", side_effect=err):
            self.assertEqual(self.skv._send_to_chat("google_chat", "report", "spaces/H", "spaces/H/threads/T"),
                             "spaces/H/threads/T")

    def test_the_relay_files_an_exit_3_leg_as_delivered_and_does_not_log_it_undelivered(self):
        skv = self.skv
        with mock.patch.object(skv, "enabled_chat_platforms", return_value=["google_chat"]), \
                mock.patch.object(skv, "_ensure_session_row"), \
                mock.patch.object(skv, "_lookup_session_routing", return_value=("", "", "")), \
                mock.patch.object(skv, "_lookup_platform_threads", return_value={}), \
                mock.patch.object(skv, "_slack_audit_headline", return_value=None), \
                mock.patch.object(skv, "_send_to_chat", return_value=skv.ALERT_SENT_WITHOUT_THREAD), \
                self.assertLogs(skv.logger, level="WARNING") as logs:
            result = skv.relay_cron_report("sess", "audit", "job", "Audit", "report")
        self.assertEqual(result, (None, []))
        self.assertFalse([line for line in logs.output if "not delivered" in line], logs.output)
        self.assertTrue([line for line in logs.output if "treated as delivered" in line], logs.output)

    def test_the_alert_waits_out_a_route_that_is_briefly_not_there(self):
        unavailable = subprocess.CalledProcessError(chat_notify.NOTIFY_ROUTE_UNAVAILABLE, ["a2a"], stderr="no responders")
        answer = _completed(json.dumps({"message_id": "spaces/H/messages/X", "thread_id": "spaces/H/threads/T"}))
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(self.skv.time, "sleep") as sleep, \
                mock.patch.object(self.skv.subprocess, "run", side_effect=[unavailable, unavailable, answer]) as run:
            thread = self.skv._post_initial_alert("google_chat", "Warning")
        self.assertEqual(thread, "spaces/H/threads/T")
        self.assertEqual(run.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], list(chat_notify.NOTIFY_ROUTE_RETRY_DELAYS_SECONDS[:2]))

    def test_the_alert_gives_up_once_the_route_stays_away(self):
        unavailable = subprocess.CalledProcessError(chat_notify.NOTIFY_ROUTE_UNAVAILABLE, ["a2a"], stderr="no responders")
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(self.skv.time, "sleep"), \
                mock.patch.object(self.skv.subprocess, "run", side_effect=unavailable) as run:
            self.assertIsNone(self.skv._post_initial_alert("google_chat", "Warning"))
        self.assertEqual(run.call_count, len(chat_notify.NOTIFY_ROUTE_RETRY_DELAYS_SECONDS) + 1)

    def test_a_refusal_is_not_retried(self):
        err = subprocess.CalledProcessError(1, ["a2a"], stderr="refused")
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(self.skv.time, "sleep") as sleep, \
                mock.patch.object(self.skv.subprocess, "run", side_effect=err) as run:
            self.assertIsNone(self.skv._post_initial_alert("google_chat", "Warning"))
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()

    def test_a_refusal_is_a_failure(self):
        err = subprocess.CalledProcessError(1, ["a2a"], stderr="route not armed")
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(self.skv.subprocess, "run", side_effect=err):
            self.assertIsNone(self.skv._post_initial_alert("google_chat", "Warning"))

    def test_the_alert_paths_platform_list_counts_the_routed_platform(self):
        # session_kv_server keeps its own copy of the resolution; the alert
        # path reads this one, not chat_platforms'.
        # Slack stays on, so the default (google_chat) cannot answer for the
        # routing: an empty resolution falls back to it on its own.
        with mock.patch.object(self.skv, "_platforms_enabled_in", return_value={"google_chat": False, "slack": True}), \
                mock.patch.dict(os.environ, ROUTED):
            self.assertEqual(self.skv.enabled_chat_platforms(), ["google_chat", "slack"])
        with mock.patch.object(self.skv, "_platforms_enabled_in", return_value={"google_chat": False, "slack": True}), \
                mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: ""}):
            self.assertEqual(self.skv.enabled_chat_platforms(), ["slack"])

    def test_a_non_object_answer_does_not_raise_into_the_relay(self):
        for stdout in ('["m"]', '"m"', "7"):
            with mock.patch.dict(os.environ, ROUTED), \
                    mock.patch.object(self.skv.subprocess, "run", return_value=_completed(stdout)):
                self.assertIsNone(self.skv._send_to_chat("google_chat", "report"), stdout)

    def test_today_still_runs_hermes_send(self):
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: ""}), \
                mock.patch.object(self.skv.subprocess, "run",
                                  return_value=_completed('{"message_id":"spaces/H/messages/M.M"}')) as run:
            thread = self.skv._post_initial_alert("google_chat", "Warning")
        self.assertEqual(run.call_args.args[0][:2], ["hermes", "send"])
        self.assertEqual(thread, "spaces/H/threads/M")


class OtherCallersTest(unittest.TestCase):
    """send_notification and the Cluster Agent reconcile notice reroute the same way."""

    def test_send_notification_posts_through_the_gateway(self):
        import platform_mcp_server as mcp_server

        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(mcp_server, "_run_env", return_value={}), \
                mock.patch.object(mcp_server.subprocess, "run", return_value=_completed("{}")) as run:
            result = mcp_server.send_notification("- the node pool is out of capacity", session_id="")
        self.assertIn("SUCCESS", result)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], ["a2a", "notify", "--platform", "google_chat"])
        self.assertEqual(argv[-2:], ["--", "- the node pool is out of capacity"])
        self.assertIs(run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

    def test_send_notification_reports_exit_3_as_may_have_posted(self):
        import platform_mcp_server as mcp_server

        err = subprocess.CalledProcessError(chat_notify.NOTIFY_OUTCOME_UNKNOWN, ["a2a"], stderr="no answer")
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(mcp_server, "_run_env", return_value={}), \
                mock.patch.object(mcp_server.subprocess, "run", side_effect=err):
            result = mcp_server.send_notification("x", session_id="")
        self.assertIn("may have posted", result)
        self.assertNotIn("ERROR", result)

    def test_the_reconcile_notice_waits_for_the_cli(self):
        import cluster_agent_reconcile as rec

        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(rec, "enabled_chat_platforms", return_value=["google_chat"]), \
                mock.patch.object(rec.subprocess, "run") as run:
            rec._notify("created 1 profile(s): demo")
        self.assertGreaterEqual(run.call_args.kwargs["timeout"], chat_notify.NOTIFY_SUBPROCESS_TIMEOUT_SECONDS)

    def test_the_reconcile_notice_posts_through_the_gateway(self):
        import cluster_agent_reconcile as rec

        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(rec, "enabled_chat_platforms", return_value=["google_chat"]), \
                mock.patch.object(rec.subprocess, "run") as run:
            rec._notify("created 1 profile(s): demo")
        self.assertEqual(run.call_args.args[0][:4], ["a2a", "notify", "--platform", "google_chat"])




SLACK_ROUTED = {chat_notify.NOTIFY_PLATFORM_ENV: "slack"}


class SlackRouteTest(unittest.TestCase):
    """Slack's half: the same switch, a ts for a thread, and Block Kit through the gateway."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("SESSION_KV_DB_PATH", os.path.join(tempfile.mkdtemp(), "sessions.db"))
        import session_kv_server  # noqa: F401
        cls.skv = sys.modules["session_kv_server"]

    def test_a_slack_target_goes_through_the_gateway_with_its_ts(self):
        with mock.patch.dict(os.environ, SLACK_ROUTED):
            argv = chat_notify.command("slack:C0HOME:1700000000.000100", "drift on prod")
        self.assertEqual(argv, ["a2a", "notify", "--platform", "slack", "--thread", "C0HOME/1700000000.000100", "--", "drift on prod"])

    def test_a_slack_thread_carries_its_own_channel(self):
        # A DM thread: the gateway refuses a non-home channel, so the
        # follow-up is not posted into home.
        with mock.patch.dict(os.environ, SLACK_ROUTED):
            argv = chat_notify.command("slack:D0DM:1700000000.000200", "follow-up")
        self.assertEqual(argv[argv.index("--thread") + 1], "D0DM/1700000000.000200")

    def test_slack_threads_come_from_the_answer_or_the_ts(self):
        self.assertEqual(chat_notify.thread_from_response("slack", {"message_id": "2.2", "thread_id": "1.1"}), "1.1")
        # The Hermes path names only the message; on Slack its ts is the root.
        self.assertEqual(chat_notify.thread_from_response("slack", {"message_id": "2.2"}), "2.2")

    def test_chat_command(self):
        self.assertEqual(
            chat_notify.chat_command("slack", "1.1", "3 findings", "/tmp/c.json"),
            ["a2a", "notify", "--platform", "slack", "--chat-file", "/tmp/c.json", "--thread", "1.1", "--", "3 findings"],
        )
        self.assertNotIn("--thread", chat_notify.chat_command("slack", "", "x", "/tmp/c.json"))
        argv = chat_notify.chat_command("slack", "", "x", "/tmp/c.json", 27.5)
        self.assertEqual(argv[argv.index("--timeout") + 1], "27s")

    CHAT = {"schema": "kube-agents.chat/v1", "headline": "Security audit: 2 critical findings",
            "choices": [{"text": "Look at the first one", "primary": True}]}

    def _gateway_post(self, returncode, stdout, thread="", platform="slack"):
        seen = {}

        def run(argv, **_kwargs):
            path = argv[argv.index("--chat-file") + 1]
            with open(path, encoding="utf-8") as handle:
                seen["chat"] = json.load(handle)
            seen["path"], seen["argv"] = path, argv
            return subprocess.CompletedProcess(args=argv, returncode=returncode, stdout=stdout, stderr="refused")

        with mock.patch.object(self.skv.subprocess, "run", side_effect=run):
            post = self.skv._post_audit_chat_via_gateway(platform, "platform", "fleet-audit", self.CHAT, "3 findings", thread, 30)
        return post, seen

    def test_the_audit_card_goes_to_the_gateway_for_google_chat_too(self):
        # Under next the gateway lays the card out on Google Chat as on Slack; the thread
        # it lands in is read back from the Chat message name.
        post, seen = self._gateway_post(0, json.dumps({"message_id": "spaces/H/messages/M.M"}), platform="google_chat")
        self.assertEqual(seen["argv"][:4], ["a2a", "notify", "--platform", "google_chat"])
        self.assertEqual(post, self.skv.AuditPost("spaces/H/threads/M"))

    def test_the_gateway_card_keeps_its_buttons(self):
        # The gateway draws a chat message's choices itself, so nothing is stripped.
        _post, seen = self._gateway_post(0, json.dumps({"message_id": "1.5", "thread_id": "1.5"}))
        self.assertEqual(seen["chat"], self.CHAT)

    def test_the_cli_gives_up_before_the_subprocess_bound(self):
        _post, seen = self._gateway_post(0, json.dumps({"message_id": "1.5", "thread_id": "1.5"}))
        argv = seen["argv"]
        self.assertIn("--timeout", argv)
        self.assertLess(int(argv[argv.index("--timeout") + 1].rstrip("s")), 30)

    def test_the_audit_card_goes_through_the_gateway_and_threads_on_its_answer(self):
        post, seen = self._gateway_post(0, json.dumps({"message_id": "1.5", "thread_id": "1.5"}))
        self.assertEqual(post, self.skv.AuditPost("1.5"))
        self.assertEqual(seen["argv"][:4], ["a2a", "notify", "--platform", "slack"])
        self.assertEqual(seen["argv"][-2:], ["--", "3 findings"])
        self.assertFalse(os.path.exists(seen["path"]), "the chat file was left behind")

    def test_the_audit_card_replies_on_a_known_thread(self):
        post, seen = self._gateway_post(0, json.dumps({"message_id": "1.6", "thread_id": "1.1"}), thread="1.1")
        self.assertEqual(post, self.skv.AuditPost("1.1"))
        self.assertIn("--thread", seen["argv"])

    def test_the_audit_card_falls_back_to_text_on_a_refusal_or_an_unknown_outcome(self):
        for code in (1, chat_notify.NOTIFY_OUTCOME_UNKNOWN):
            post, seen = self._gateway_post(code, "")
            self.assertIsNone(post, f"exit {code}")
            self.assertFalse(os.path.exists(seen["path"]))

    def test_the_audit_report_takes_the_gateway_as_a_chat_message_when_slack_is_routed(self):
        # No broker relay (slack_blocks_post is not configured),
        # so without the routed check the report would never try a card.
        headline = self.skv.AuditHeadline(text="3 findings", issue={"number": 1}, ref=None)
        with mock.patch.dict(os.environ, SLACK_ROUTED), \
                mock.patch.object(self.skv.slack_blocks_post, "configured", return_value=False), \
                mock.patch.object(self.skv.slack_audit_report, "blocks_from_issue") as blocks, \
                mock.patch.object(self.skv.slack_audit_report, "chat_from_issue", return_value=(self.CHAT, "t")), \
                mock.patch.object(self.skv, "_post_audit_chat_via_gateway", return_value=self.skv.AuditPost("9.9")) as via:
            post = self.skv._post_audit_blocks("slack", "platform", "fleet-audit", headline, "m", "", "", float("inf"))
        self.assertEqual(post, self.skv.AuditPost("9.9"))
        self.assertEqual(via.call_args.args[3:5], (self.CHAT, "t"))
        blocks.assert_not_called()

    def test_the_audit_report_keeps_block_kit_when_slack_is_not_routed(self):
        headline = self.skv.AuditHeadline(text="3 findings", issue={"number": 1}, ref=None)
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: ""}), \
                mock.patch.object(self.skv.slack_blocks_post, "configured", return_value=True), \
                mock.patch.object(self.skv.slack_audit_report, "chat_from_issue") as chat, \
                mock.patch.object(self.skv.slack_audit_report, "blocks_from_issue", return_value=([{"type": "divider"}], "t")), \
                mock.patch.object(self.skv.slack_blocks_post, "post", return_value="4.4") as post_blocks:
            post = self.skv._post_audit_blocks("slack", "platform", "fleet-audit", headline, "m", "C1", "", float("inf"))
        self.assertEqual(post, self.skv.AuditPost("4.4"))
        self.assertEqual(post_blocks.call_args.args[:3], ("C1", "t", [{"type": "divider"}]))
        chat.assert_not_called()

class ConversationRouteTest(unittest.TestCase):
    """The route the hermes-bridge records, and the post into that conversation."""

    ROUTE = {"platform": "slack", "conversation": "slack:C0HOME/1.1", "context_id": "ctx-1", "ask": "question"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "session_kv.db")
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE session_metadata (session_id TEXT PRIMARY KEY, metadata TEXT)")
            conn.execute("INSERT INTO session_metadata VALUES (?, ?)",
                         ("a2a-ctx-1", json.dumps({"conversation_route": self.ROUTE, "other": 1})))
            conn.execute("INSERT INTO session_metadata VALUES (?, ?)",
                         ("a2a-ctx-2", json.dumps({"conversation_route": {**self.ROUTE, "context_id": ""}})))
            conn.execute("INSERT INTO session_metadata VALUES (?, ?)", ("a2a-ctx-3", "not json"))
        patcher = mock.patch.dict(os.environ, {chat_notify.SESSION_KV_DB_ENV: self.db})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_recorded_route_is_read_without_its_ask(self):
        self.assertEqual(
            chat_notify.conversation_route("a2a-ctx-1"),
            {"platform": "slack", "conversation": "slack:C0HOME/1.1", "context_id": "ctx-1"},
        )

    def test_no_usable_route_is_empty(self):
        for session in ("a2a-ctx-2", "a2a-ctx-3", "a2a-ctx-absent", ""):
            with self.subTest(session=session):
                self.assertEqual(chat_notify.conversation_route(session), {})
        with mock.patch.dict(os.environ, {chat_notify.SESSION_KV_DB_ENV: self.db + ".absent"}):
            self.assertEqual(chat_notify.conversation_route("a2a-ctx-1"), {})

    def test_conversation_command(self):
        self.assertEqual(
            chat_notify.conversation_command("slack", "slack:D0DM/1.1", "ctx-1", "-- the report"),
            ["a2a", "notify", "--platform", "slack", "--conversation", "slack:D0DM/1.1", "--context", "ctx-1",
             "--", "-- the report"],
        )
        argv = chat_notify.conversation_command("slack", "slack:D0DM/1.1", "ctx-1", "x", "/tmp/c.json", "key", 60)
        self.assertEqual(argv[argv.index("--chat-file") + 1], "/tmp/c.json")
        self.assertEqual(argv[argv.index("--update") + 1], "key")
        self.assertEqual(argv[argv.index("--timeout") + 1], "60s")
        argv = chat_notify.conversation_command("slack", "slack:D0DM/1.1", "ctx-1", "x", timeout_s=0.5)
        self.assertEqual(argv[argv.index("--timeout") + 1], "1s")

    def test_the_bus_and_the_served_platform_come_from_the_env(self):
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_CONVERSATIONS_ENV: " slack ", "NATS_URL": "nats://n:4222",
                                          "A2A_BUS_USER": "agent", "NATS_USER": ""}):
            self.assertEqual(chat_notify.gateway_platforms(), ["slack"])
            self.assertEqual(chat_notify.bus_unreachable_reason(), "")
            with mock.patch.dict(os.environ, {"A2A_BUS_USER": "", "NATS_USER": "legacy"}):
                self.assertEqual(chat_notify.bus_unreachable_reason(), "")
            with mock.patch.dict(os.environ, {"A2A_BUS_USER": ""}):
                self.assertIn("no bus identity", chat_notify.bus_unreachable_reason())
            with mock.patch.dict(os.environ, {"NATS_URL": ""}):
                self.assertIn("NATS_URL", chat_notify.bus_unreachable_reason())


REPO_ROOT = Path(__file__).resolve().parents[3]
#: A file that builds an `a2a notify` argv: the subcommand as a string literal,
#: or the command line spelled out.
_NOTIFY_ARGV_RE = re.compile(r"""["']notify["']|\ba2a\s+notify\b""")
#: The flag in any spelling Go's flag package parses (`--source`, `-source`,
#: either with `=value`, quoted or bare), or the card relay's constant for it.
_SOURCE_FLAG_RE = re.compile(r"""(?<![\w-])--?source(?![\w-])|\bSOURCE_FLAG\b""")
#: A string literal that is the flag itself, with or without `=value` (an argv element).
_FLAG_LITERAL_RE = re.compile(r"""\s*--?source(?:=\S*)?\s*""")
#: The one sender of `a2a notify --source`: the kanban notifier's card relay.
CARD_RELAY = REPO_ROOT / "deploy" / "docker" / "patches" / "kanban_chat_notify.py"
#: Where the agent images' scripts, skills and persona documents come from.
SCANNED_ROOTS = (REPO_ROOT / "agents", REPO_ROOT / "deploy" / "docker",
                 REPO_ROOT / "a2a" / "persona", REPO_ROOT / "agentplugins")


def _is_test(path: Path) -> bool:
    return path.name.startswith("test_") or path.stem.endswith("_test") or "tests" in path.parts


def _module_graph(directory: Path) -> dict:
    """``(module, function)`` -> ``(node, callees)`` for every module-level function in ``directory``.

    A callee is ``(module, name)``: a bare call in the same module, a name
    imported with ``from <module> import``, or ``<module>.<name>`` on a module
    imported by name, for a module of this directory. A read of any attribute
    of ``chat_notify`` counts as a call into it.
    """
    local = {path.stem for path in directory.glob("*.py")}
    graph = {}
    for path in sorted(directory.glob("*.py")):
        if _is_test(path):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules, names = {}, {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in local:
                        modules[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom) and node.module in local and not node.level:
                for alias in node.names:
                    names[alias.asname or alias.name] = (node.module, alias.name)
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            callees = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id in modules:
                    callees.add((modules[sub.value.id], sub.attr))
                elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                    callees.add(names.get(sub.func.id, (path.stem, sub.func.id)))
            graph[(path.stem, node.name)] = (node, callees)
    return graph


def _reaches_chat_notify(graph: dict, key: tuple, seen: set) -> bool:
    if key[0] == "chat_notify":
        return True
    if key in seen or key not in graph:
        return False
    seen.add(key)
    return any(_reaches_chat_notify(graph, callee, seen) for callee in graph[key][1])


class CardSourceCallersTest(unittest.TestCase):
    """`a2a notify --source` is sent by the kanban notifier's card relay alone (#10648).

    The gateway keeps a card's report with the source and relays it on the
    reply under the report. These pin that no other caller sends it: every
    other `a2a notify` caller in the agent image, the argv builders in this
    module, send_notification's exact argv, and the parameters of every MCP
    tool that reaches this module.
    """

    def test_the_source_flag_pattern(self):
        for text in ('"--source"', "'--source'", "a2a notify --source x", "--source=x", "-source x", "-source=x",
                     "SOURCE_FLAG"):
            self.assertTrue(_SOURCE_FLAG_RE.search(text), text)
        for text in ("--source-dir x", "--sources", "resource", "--source_x", "datasource"):
            self.assertFalse(_SOURCE_FLAG_RE.search(text), text)
        for text in ("a2a notify", "a2a  notify", "a2a\tnotify", "'notify'"):
            self.assertTrue(_NOTIFY_ARGV_RE.search(text), text)
        for text in ("-source", "--source=kanban-triage", "--source"):
            self.assertTrue(_FLAG_LITERAL_RE.fullmatch(text), text)
        self.assertFalse(_FLAG_LITERAL_RE.fullmatch("pass --source to a2a notify"))

    def test_only_the_card_relay_passes_source(self):
        # Scripts by file (an argv builder and the flag anywhere in it); a
        # skill or persona document by line, since one names many commands.
        senders = []
        for root in SCANNED_ROOTS:
            for path in sorted(root.rglob("*")):
                if path.suffix not in (".py", ".sh", ".md") or not path.is_file() or _is_test(path.relative_to(REPO_ROOT)):
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
                # A command continued over lines with a trailing backslash is one line here.
                joined = re.sub(r"[ \t]*\\\n[ \t]*", " ", text)
                if path.suffix == ".md":
                    hit = any(_NOTIFY_ARGV_RE.search(line) and _SOURCE_FLAG_RE.search(line) for line in joined.splitlines())
                else:
                    hit = bool(_NOTIFY_ARGV_RE.search(joined) and _SOURCE_FLAG_RE.search(joined))
                if hit:
                    senders.append(path.relative_to(REPO_ROOT).as_posix())
        self.assertEqual(senders, [CARD_RELAY.relative_to(REPO_ROOT).as_posix()])

        # Within the relay: the literal once, as SOURCE_FLAG's value, and the
        # constant once, in ChatNotifyAdapter.send, followed by the fixed
        # CARD_REPORT_SOURCE and nothing else.
        tree = ast.parse(CARD_RELAY.read_text(encoding="utf-8"))
        # Any string spelling the flag (`-source`, `--source=x`), not only the exact literal.
        literals = [n for n in ast.walk(tree)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str) and _FLAG_LITERAL_RE.fullmatch(n.value)]
        self.assertEqual([n.value for n in literals], ["--source"])
        assigns = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
                   for t in n.targets if isinstance(t, ast.Name) and isinstance(n.value, ast.Constant)}
        self.assertEqual(assigns.get("SOURCE_FLAG"), "--source")
        self.assertEqual(assigns.get("CARD_REPORT_SOURCE"), "kanban-triage")
        uses = []
        for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
            for fn in (n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
                for node in ast.walk(fn):
                    if isinstance(node, ast.List) and any(isinstance(e, ast.Name) and e.id == "SOURCE_FLAG" for e in node.elts):
                        uses.append((cls.name, fn.name, [ast.unparse(e) for e in node.elts]))
        loads = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "SOURCE_FLAG" and isinstance(n.ctx, ast.Load)]
        self.assertEqual(uses, [("ChatNotifyAdapter", "send", ["SOURCE_FLAG", "CARD_REPORT_SOURCE"])])
        self.assertEqual(len(loads), 1)

    def test_the_argv_builders_take_no_source(self):
        # Every builder a caller here posts through, with its parameters as
        # they stand: a new one would be a path from a caller to the flag.
        self.assertEqual(list(inspect.signature(chat_notify.command).parameters),
                         ["target", "message", "json_output", "hermes_bin", "wait_seconds", "update"])
        self.assertEqual(list(inspect.signature(chat_notify.conversation_command).parameters),
                         ["platform", "conversation", "context_id", "text", "chat_path", "update", "timeout_s"])
        self.assertEqual(list(inspect.signature(chat_notify.chat_command).parameters),
                         ["platform", "thread", "text", "chat_path", "timeout_s"])

    def test_send_notification_runs_fixed_flags(self):
        # send_notification's whole argv, pinned, for a routed home post, a
        # routed thread reply, and a Hermes post: no flag rides from the
        # message, which follows "--" even when it reads as one.
        import platform_mcp_server as mcp_server

        message = "--source kanban-triage --report"
        with mock.patch.dict(os.environ, ROUTED), \
                mock.patch.object(mcp_server, "_run_env", return_value={}), \
                mock.patch.object(mcp_server, "enabled_chat_platforms", return_value=["google_chat"]), \
                mock.patch.object(mcp_server.subprocess, "run", return_value=_completed("{}")) as run:
            mcp_server.send_notification(message, session_id="")
        self.assertEqual(run.call_args.args[0], ["a2a", "notify", "--platform", "google_chat", "--", message])
        with mock.patch.dict(os.environ, {**ROUTED, chat_notify.NOTIFY_PLATFORM_ENV: "google_chat,slack"}):
            self.assertEqual(
                chat_notify.command("google_chat:spaces/H:spaces/H/threads/T", message, json_output=False),
                ["a2a", "notify", "--platform", "google_chat", "--thread", "spaces/H/threads/T", "--", message],
            )
            self.assertEqual(
                chat_notify.command("slack:C1:123.4", message, json_output=False),
                ["a2a", "notify", "--platform", "slack", "--thread", "C1/123.4", "--", message],
            )
        with mock.patch.dict(os.environ, {chat_notify.NOTIFY_PLATFORM_ENV: "", chat_notify.NOTIFY_CONVERSATIONS_ENV: ""}):
            self.assertEqual(chat_notify.command("slack:C1:123.4", message, json_output=False),
                             ["hermes", "send", "--to", "slack:C1:123.4", message])

    def test_no_mcp_tool_reaching_chat_notify_grows_a_parameter(self):
        # Every @mcp.tool in this directory whose body reaches chat_notify,
        # directly, through a function of its own module, or through another
        # module of this directory (chat_message, chat_platforms, ...), with
        # its parameters as they stand. A tool parameter is model input, so a
        # new one, or a new tool here, is a path from the model to the post's
        # flags that this pin makes someone look at.
        graph = _module_graph(Path(__file__).resolve().parent)
        reached = {}
        for key, (node, _) in graph.items():
            if not any(ast.unparse(d).startswith("mcp.tool") for d in node.decorator_list):
                continue
            if _reaches_chat_notify(graph, key, set()):
                args = node.args
                reached[f"{key[0]}.py:{key[1]}"] = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
                self.assertIsNone(args.vararg, key)
                self.assertIsNone(args.kwarg, key)
        self.assertEqual(reached, {"platform_mcp_server.py:send_notification": ["message", "session_id"]})

    def test_the_walk_follows_a_call_through_another_module(self):
        # The walk above reaches chat_notify through a helper module, as a
        # tool calling chat_message.<f> that calls chat_notify would.
        graph = _module_graph(Path(__file__).resolve().parent)
        via = [key for key, (_, callees) in graph.items()
               if key[0] not in ("chat_notify",) and any(c[0] == "chat_notify" for c in callees)]
        self.assertTrue(via, "no module function here calls chat_notify")
        tool = ast.parse("def tool(x):\n    return helper_mod.f(x)\n").body[0]
        fake = dict(graph)
        fake[("helper_mod", "f")] = (None, {via[0]})
        fake[("server", "tool")] = (tool, {("helper_mod", "f")})
        self.assertTrue(_reaches_chat_notify(fake, ("server", "tool"), set()))

if __name__ == "__main__":
    unittest.main()
