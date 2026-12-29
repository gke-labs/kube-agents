"""Host tests for the KAGE_SLACK_UX button-click patch. No Hermes install required.

Run: python3 -m pytest deploy/docker/patches/test_slack_ux_clicks.py

The fixture carries the shape of upstream's ``_register_bolt_handlers``
(v2026.9.14), for the verifier's read of the adapter members the runtime module
calls. The runtime module is driven with a stub adapter.
"""

import ast
import asyncio
import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[2] / "agents" / "platform" / "scripts"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SCRIPTS))

import slack_presenter as presenter
import slack_ux_clicks as runtime
import slack_ux_incident as incident
import verify_slack_ux_clicks as verifier

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

UPSTREAM = '''\
"""Fixture standing in for plugins/platforms/slack/adapter.py."""
import re


def _slack_mention_detection_text(event):
    return event.get("text", "")


def _flag_getter(key):
    def getter(self):
        return False

    return getter


def _channel_set_getter(key):
    def getter(self):
        return set()

    return getter


class App:
    def __init__(self):
        self.listeners = []

    def action(self, matcher):
        def wire(handler):
            self.listeners.append(matcher)
            return handler

        return wire


class SlackAdapter:
    def __init__(self):
        self._app = App()
        self._bot_user_id: str = ""
        self._team_bot_user_ids, self._other = {}, {}
        self._user_name_cache = {}

    def _handle_clarify_action(self, ack, body, action):
        return None

    def _register_plugin_action_handlers(self) -> None:
        """Wire plugin handlers."""
        self._app.action("plugin_action")(self._handle_clarify_action)

    def _wire_plugin_handlers(self, app):
        return None

    async def _begin_interaction(self, ack, body, action, kind, *, team_scoped=True):
        await ack()
        team_id = action_id = value = msg_ts = channel_id = user_name = user_id = ""
        message = {}
        return team_id, action_id, value, message, msg_ts, channel_id, user_name, user_id

    def _get_client(self, chat_id, team_id=None):
        return None

    def _client_for(self, chat_id, metadata):
        return None

    def _is_ignored_channel(self, channel_id):
        return False

    def _is_interactive_user_authorized(self, user_id, *, channel_id="", user_name=None, team_id=""):
        return True

    def _event_declares_bot_sender(self, event: dict) -> bool:
        return False

    async def _resolve_user_name(self, user_id: str, chat_id: str = "", team_id: str = "") -> str:
        return user_id

    def _slack_message_matches_mention_patterns(self, text: str) -> bool:
        return False

    async def _channel_gate_allows(
        self, *, channel_id: str, routing_text: str, bot_uid: str, is_mentioned: bool,
        is_thread_reply: bool, event_thread_ts, user_id: str, team_id: str, is_dm: bool,
        force_process: bool) -> bool:
        return True

    async def _handle_slack_message(self, event, payload=None):
        return bool(event.get("_hermes_force_process"))

    _slack_disable_dms = _flag_getter("disable_dms")
    _slack_allowed_channels = _channel_set_getter("allowed_channels")

    def _register_bolt_handlers(self) -> None:
        """Wire every Bolt listener onto ``self._app``; must run before Socket Mode starts."""
        self._app.action(re.compile(r"^hermes_clarify_choice_\\d+$"))(self._handle_clarify_action)
        self._register_plugin_action_handlers()
        # ctx.register_platform_handler("slack", ...) factories get the full
        # AsyncApp surface (event/action/command), wired before Socket Mode starts.
        self._wire_plugin_handlers(self._app)
'''

CHANNEL = "C1"
TEAM = "T1"
USER = "U1"
MESSAGE_TS = "222.000"
THREAD = "111.000"
ACTION_TS = "333.000"
#: The longest text Slack keeps in a message; a typed reply cannot be longer.
SLACK_TEXT_LIMIT = 40000
#: How long matching a reply that long may take.
FAST_SECONDS = 0.25


def _run(coro):
    return asyncio.run(coro)


class _Root:
    """A throwaway Hermes root holding the fixture adapter and the runtime module."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp())
        adapter = self.dir / verifier.ADAPTER
        adapter.parent.mkdir(parents=True)
        adapter.write_text(UPSTREAM)
        gateway = self.dir / "gateway"
        gateway.mkdir()
        shutil.copy(HERE / "slack_ux_clicks.py", gateway / "slack_ux_clicks.py")
        (gateway / "__init__.py").write_text("")

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class VerifierTest(unittest.TestCase):
    def setUp(self):
        self.root = _Root()
        self.addCleanup(self.root.cleanup)

    def test_verifier_passes_on_the_adapter_fixture(self):
        verifier.main(self.root.dir)

    def test_verifier_refuses_an_adapter_missing_what_the_runtime_calls(self):
        path = self.root.dir / verifier.ADAPTER
        patched = path.read_text()
        returns = "return team_id, action_id, value, message, msg_ts, channel_id, user_name, user_id"
        for old, new, named in (
            ("def _get_client(", "def _client_for(", "_get_client"),
            ("_slack_disable_dms = ", "_disable_dms = ", "_slack_disable_dms"),
            ('event.get("_hermes_force_process")', 'event.get("force")', "_hermes_force_process"),
            ("_slack_allowed_channels = ", "_allowed_channels = ", "_slack_allowed_channels"),
            ("def _handle_slack_message(", "def _handle_message(", "_handle_slack_message"),
            ("def _begin_interaction(", "def _start_interaction(", "_begin_interaction"),
            ("body, action, kind, *", "body, action, source, kind, *", "_begin_interaction takes"),
            (returns, returns.replace("channel_id, user_name", "user_name, channel_id"), "returns"),
            (returns, returns + ", None", "returns"),
            ("def _get_client(self, chat_id, team_id=None)", "def _get_client(self, chat_id, *, team=None)",
             "_get_client no longer accepts"),
            ("*, team_scoped=True)", "*, team_scoped)", "_begin_interaction requires a keyword"),
            ("def _client_for(", "def _workspace_client(", "_client_for"),
            ("def _client_for(self, chat_id, metadata)", "def _client_for(self, chat_id)",
             "_client_for no longer accepts"),
            ("    def _client_for(", "    async def _client_for(", "_client_for is now async"),
            ("def _is_ignored_channel(", "def _ignored(", "_is_ignored_channel"),
            ("def _is_interactive_user_authorized(", "def _is_user_authorized(", "_is_interactive_user_authorized"),
            ("user_name=None, team_id=\"\")", "user_name=None)", "_is_interactive_user_authorized no longer accepts"),
            ("def _channel_gate_allows(", "def _channel_gate(", "_channel_gate_allows"),
            ("    async def _channel_gate_allows(", "    def _channel_gate_allows(",
             "_channel_gate_allows is no longer async"),
            ("is_dm: bool,\n        force_process: bool)", "is_dm: bool)", "_channel_gate_allows no longer accepts"),
            ("def _slack_message_matches_mention_patterns(", "def _mention_patterns(",
             "_slack_message_matches_mention_patterns"),
            ("def _event_declares_bot_sender(", "def _declares_bot(", "_event_declares_bot_sender"),
            ("def _event_declares_bot_sender(self, event: dict)", "def _event_declares_bot_sender(self)",
             "_event_declares_bot_sender no longer accepts"),
            ("    def _event_declares_bot_sender(", "    async def _event_declares_bot_sender(",
             "_event_declares_bot_sender is now async"),
            ("def _slack_mention_detection_text(", "def _mention_text(", "_slack_mention_detection_text"),
            ("def _slack_mention_detection_text(event)", "def _slack_mention_detection_text(event, bot_uid)",
             "_slack_mention_detection_text no longer accepts"),
            ("def _slack_mention_detection_text(", "async def _slack_mention_detection_text(",
             "_slack_mention_detection_text is now async"),
            ("        self._bot_user_id: str = \"\"\n", "", "no longer sets _bot_user_id"),
            ("self._team_bot_user_ids, self._other = {}, {}", "self._bot_ids, self._other = {}, {}",
             "no longer sets _team_bot_user_ids"),
            ("def _resolve_user_name(", "def _user_name(", "_resolve_user_name"),
            ("    async def _resolve_user_name(", "    def _resolve_user_name(",
             "_resolve_user_name is no longer async"),
            ('chat_id: str = "", team_id: str = "") -> str:', 'chat_id: str = "") -> str:',
             "_resolve_user_name no longer accepts"),
            ("def _is_ignored_channel(self, channel_id)", "def _is_ignored_channel(self)",
             "_is_ignored_channel no longer accepts"),
            ("    def _is_ignored_channel(", "    async def _is_ignored_channel(",
             "_is_ignored_channel is now async"),
            ("async def _handle_slack_message(", "def _handle_slack_message(",
             "_handle_slack_message is no longer async"),
            ("def _get_client(self, chat_id, team_id=None)", "def _get_client(self, chat_id, team_id=None, /)",
             "_get_client no longer accepts 1 positional argument(s) and ('team_id',)"),
            ("    def _get_client(", "    @property\n    def _get_client(", "_get_client is no longer a method"),
            ("def _handle_slack_message(self, event, payload=None)",
             "def _handle_slack_message(self, event, payload)", "_handle_slack_message no longer accepts"),
            ('_slack_disable_dms = _flag_getter("disable_dms")', "_slack_disable_dms = property(bool)",
             "_slack_disable_dms is no longer a method"),
            ("    def getter(self):\n        return False", "    def getter(self, extra):\n        return False",
             "_slack_disable_dms no longer accepts"),
            ("    def getter(self):\n        return False", "    async def getter(self):\n        return False",
             "_slack_disable_dms is now async"),
            ("    def getter(self):\n        return set()", "    async def getter(self):\n        return set()",
             "_slack_allowed_channels is now async"),
        ):
            with self.subTest(named=named, new=new):
                self.assertEqual(patched.count(old), 1, old)
                path.write_text(patched.replace(old, new))
                with self.assertRaises(SystemExit) as caught:
                    verifier.main(self.root.dir)
                self.assertIn(named, str(caught.exception))

    def test_a_required_parameter_the_runtime_passes_by_keyword_is_accepted(self):
        args = ast.parse("def _get_client(self, chat_id, team_id): pass").body[0].args
        self.assertTrue(verifier._accepts(args, 1, ("team_id",)))
        self.assertFalse(verifier._accepts(args, 1, ()))
        posonly = ast.parse("def _get_client(self, chat_id, team_id=None, /): pass").body[0].args
        self.assertFalse(verifier._accepts(posonly, 1, ("team_id",)))
        swapped = ast.parse("def _get_client(self, team_id, chat_id=None, **kwargs): pass").body[0].args
        self.assertFalse(verifier._accepts(swapped, 1, ("team_id",)))
        swallowed = ast.parse("def _get_client(self, chat_id, team_id=None, /, **kwargs): pass").body[0].args
        self.assertFalse(verifier._accepts(swallowed, 1, ("team_id",)))
        annotated = ast.parse("def _get_client(self, chat_id: str, team_id: Opt[str] = UNSET): pass").body[0].args
        self.assertTrue(verifier._accepts(annotated, 1, ("team_id",)))
        self.assertTrue(verifier._accepts(annotated, 1, ()))

    def test_verifier_refuses_an_adapter_whose_bolt_app_is_renamed(self):
        path = self.root.dir / verifier.ADAPTER
        path.write_text(path.read_text().replace("self._app", "self._bolt_app"))
        with self.assertRaises(SystemExit) as caught:
            verifier.main(self.root.dir)
        self.assertIn("self._app", str(caught.exception))

    def test_verifier_refuses_an_adapter_that_only_mentions_its_bolt_app(self):
        path = self.root.dir / verifier.ADAPTER
        path.write_text(path.read_text().replace("self._app.action(", "self._bolt_app.action("))
        with self.assertRaises(SystemExit) as caught:
            verifier.main(self.root.dir)
        self.assertIn("self._app", str(caught.exception))


class BoardActionTest(unittest.TestCase):
    """Retry and Drop on the board-health card: never a turn, the row edited in place."""

    BLOCKS = [
        {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
            {"type": "text", "text": "2 tasks are stuck and need someone to decide.", "style": {"bold": True}}]}]},
        {"type": "rich_text", "block_id": "kage_board.text.0", "elements": []},
        {"type": "actions", "block_id": "kage_board.row.0", "elements": [
            {"type": "button", "action_id": "kage_board.retry", "value": "t_1"},
            {"type": "button", "action_id": "kage_board.drop", "value": "t_1"}]},
        {"type": "rich_text", "block_id": "kage_board.text.1", "elements": []},
        {"type": "actions", "block_id": "kage_board.row.1", "elements": [
            {"type": "button", "action_id": "kage_board.retry", "value": "t_2,t_3"},
            {"type": "button", "action_id": "kage_board.drop", "value": "t_2,t_3"}]},
    ]

    def setUp(self):
        runtime._board_tapped.clear()
        runtime._board_edits.clear()
        self.requests = []
        self.answer = [{"id": "t_1", "outcome": "done"}]

        def request(verb, tasks, by):
            self.requests.append((verb, tasks, by))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        patcher = mock.patch.object(runtime, "_board_request", side_effect=request)
        patcher.start()
        self.addCleanup(patcher.stop)
        clock = mock.patch.object(runtime.time, "time", return_value=1761570000.0)
        clock.start()
        self.addCleanup(clock.stop)

    def tap(self, adapter, action_id="kage_board.retry", row=0, value="t_1"):
        async def ack():
            adapter.acks += 1

        body = {"message": {"ts": MESSAGE_TS, "text": "2 tasks are stuck", "blocks": json.loads(json.dumps(self.BLOCKS))}}
        action = {"action_id": action_id, "block_id": f"kage_board.row.{row}", "value": value}
        _run(runtime.board_action(adapter, ack, body, action))
        return [entry for entry in adapter.log if entry[0] == "chat_update"]

    def ids(self, update):
        return [b.get("block_id") for b in update["blocks"]]

    def test_retry_unblocks_the_row_and_names_who_and_when(self):
        adapter = _Adapter()
        (update,) = self.tap(adapter)
        self.assertEqual(adapter.kind, runtime.BOARD_KIND)
        self.assertEqual(self.requests, [("retry", ["t_1"], "Jayanti")])
        kwargs = update[1]
        self.assertEqual((kwargs["channel"], kwargs["ts"], kwargs["text"]), (CHANNEL, MESSAGE_TS, "2 tasks are stuck"))
        self.assertEqual(self.ids(kwargs), [None, "kage_board.text.0", "kage_board.row.0.note", "kage_board.text.1", "kage_board.row.1"])
        self.assertEqual(kwargs["blocks"][2]["elements"], [
            {"type": "mrkdwn", "text": "✓ Retrying. Jayanti, <!date^1761570000^{time}|13:00 UTC>"}])

    def test_drop_names_who_and_when_and_acts_on_every_card_in_the_row(self):
        adapter = _Adapter()
        (update,) = self.tap(adapter, "kage_board.drop", row=1, value="t_2,t_3")
        self.assertEqual(self.requests, [("drop", ["t_2", "t_3"], "Jayanti")])
        self.assertEqual(update[1]["blocks"][-1]["elements"][0]["text"], "Dropped. Jayanti, <!date^1761570000^{time}|13:00 UTC>")
        self.assertIn("kage_board.row.0", self.ids(update[1]))

    def test_cards_already_moved_say_so_and_lose_the_buttons(self):
        self.answer = [{"id": "t_1", "outcome": "moved"}]
        (update,) = self.tap(_Adapter())
        self.assertNotIn("kage_board.row.0", self.ids(update[1]))
        self.assertTrue(update[1]["blocks"][2]["elements"][0]["text"].startswith("No longer stuck. Jayanti, "))

    def test_a_tap_that_did_not_land_keeps_the_buttons_and_can_be_tapped_again(self):
        self.answer = OSError("connection refused")
        adapter = _Adapter()
        (update,) = self.tap(adapter)
        self.assertEqual(self.ids(update[1])[2:4], ["kage_board.row.0.note", "kage_board.row.0"])
        self.assertEqual(update[1]["blocks"][2]["elements"][0]["text"], "Couldn't retry it just now. Try again.")
        self.answer = [{"id": "t_1", "outcome": "done"}]
        self.tap(adapter)
        self.assertEqual(len(self.requests), 2)

    def test_a_second_tap_on_a_settled_row_does_nothing(self):
        adapter = _Adapter()
        self.tap(adapter)
        self.assertEqual(len(self.tap(adapter)), 1)
        self.assertEqual(len(self.requests), 1)

    def test_an_unauthorized_tap_or_one_in_an_ignored_channel_does_nothing(self):
        for adapter in (_Adapter(authorized=False), _Adapter(ignored={CHANNEL})):
            with self.subTest(adapter=adapter.__dict__.get("authorized")):
                self.assertEqual(self.tap(adapter), [])
        self.assertEqual(self.requests, [])

    def test_a_tap_with_no_cards_or_row_is_dropped(self):
        self.assertEqual(self.tap(_Adapter(), value=""), [])
        self.assertEqual(self.requests, [])

    def test_a_second_rows_tap_keeps_the_first_rows_edit(self):
        """Each tap's payload holds the card as it was when tapped; the second edit builds on the first."""
        adapter = _Adapter()
        self.tap(adapter)
        self.answer = [{"id": "t_2", "outcome": "done"}, {"id": "t_3", "outcome": "done"}]
        updates = self.tap(adapter, "kage_board.drop", row=1, value="t_2,t_3")
        ids = self.ids(updates[1][1])
        self.assertEqual(ids, [None, "kage_board.text.0", "kage_board.row.0.note", "kage_board.text.1", "kage_board.row.1.note"])
    def test_a_row_whose_edit_failed_can_be_tapped_again(self):
        adapter = _Adapter(fail=("chat_update",))
        self.tap(adapter)
        self.answer = [{"id": "t_1", "outcome": "moved"}]
        adapter.fail = ()
        (update,) = self.tap(adapter)
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(update[1]["blocks"][2]["elements"][0]["text"].startswith("No longer stuck. Jayanti, "))
    def test_mixed_outcomes(self):
        # A row is settled only when every card is: a failed one keeps the buttons for a second tap.
        self.assertEqual(runtime.board_outcome([{"outcome": "done"}, {"outcome": "failed"}]), "failed")
        self.assertEqual(runtime.board_outcome([{"outcome": "done"}, {"outcome": "moved"}]), "done")
        self.assertEqual(runtime.board_outcome([{"outcome": "moved"}, {"outcome": "gone"}]), "moved")
        self.assertEqual(runtime.board_outcome([{"outcome": "failed"}, {"outcome": "gone"}]), "failed")
        self.assertEqual(runtime.board_outcome([]), "failed")

    def test_the_pattern_matches_the_cards_buttons_only(self):
        for action_id, matched in (("kage_board.retry", True), ("kage_board.drop", True),
                                   ("kage_board.delete", False), ("kage.choice.0", False)):
            with self.subTest(action_id=action_id):
                self.assertEqual(bool(runtime.BOARD_ACTION_ID_PATTERN.match(action_id)), matched)
class BoardRequestProxyTest(unittest.TestCase):
    """Session KV is on the pod's loopback address. With a proxy variable and no NO_PROXY
    entry for it, urllib hands the request to the proxy."""

    def test_a_proxy_in_the_environment_is_not_used_to_reach_session_kv(self):
        import http.server
        import socket
        import threading
        import urllib.request

        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - the stdlib's name
                sent = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                seen.append((self.path, self.headers.get("Authorization"), sent))
                answer = json.dumps({"results": [{"id": "t_1", "outcome": "done"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            proxy = f"http://127.0.0.1:{closed.getsockname()[1]}"
        # A plain `urlopen` builds its opener at the first call and keeps it. The
        # test drops the kept one, so that a call that went back to `urlopen`
        # reads this environment and goes to the closed port.
        with mock.patch.object(runtime, "SESSION_KV_URL", url), \
                mock.patch.dict(os.environ, {runtime.SESSION_KV_KEY_ENV: "k", "http_proxy": proxy, "HTTP_PROXY": proxy}), \
                mock.patch.object(urllib.request, "_opener", None):
            for name in ("no_proxy", "NO_PROXY"):
                os.environ.pop(name, None)
            results = runtime._board_request("retry", ["t_1"], "U1")
        self.assertEqual(results, [{"id": "t_1", "outcome": "done"}])
        self.assertEqual(
            seen,
            [(runtime.BOARD_ACTIONS_PATH, "Bearer k", {"action": "retry", "tasks": ["t_1"], "by": "U1"})],
        )


class ActionIdTest(unittest.TestCase):
    def test_choice_pattern_matches_the_presenters_choice_buttons_only(self):
        ids = [
            f"triage.{presenter.LINK_ACTION}.0",
            f"triage.{presenter.CHOICE_ACTION}.0",
            f"triage.{presenter.CHOICE_ACTION}.1",
        ]
        self.assertEqual(
            [bool(presenter.CHOICE_ACTION_ID_PATTERN.search(i)) for i in ids], [False, True, True]
        )
        for other in ("hermes_clarify_choice_0", "hermes_approve_once"):
            self.assertIsNone(presenter.CHOICE_ACTION_ID_PATTERN.search(other))


class _Client:
    def __init__(self, log, fail=(), replies=()):
        self.log = log
        self.fail = fail
        self.replies = replies

    async def conversations_replies(self, **kwargs):
        if "conversations_replies" in self.fail:
            raise RuntimeError("read refused")
        self.log.append(("conversations_replies", kwargs))
        await asyncio.sleep(0)  # a real read yields, so a second click can land during it
        return {"ok": True, "messages": list(self.replies)}

    async def chat_update(self, **kwargs):
        if "chat_update" in self.fail:
            raise RuntimeError("update refused")
        self.log.append(("chat_update", kwargs))

    async def chat_postMessage(self, **kwargs):
        if "chat_postMessage" in self.fail:
            raise RuntimeError("post refused")
        self.log.append(("chat_postMessage", kwargs))


def _slack_mention_detection_text(event):
    """Stands in for adapter.py's module function, found through ``_Adapter``'s module: the flat
    text plus a mention only in the blocks."""
    def users(node):
        if isinstance(node, list):
            return [u for n in node for u in users(n)]
        if not isinstance(node, dict):
            return []
        own = [f"<@{node['user_id']}>"] if node.get("type") == "user" else []
        return own + users(node.get("elements", []))

    flat = event.get("text", "") or ""
    extra = [m for m in users(event.get("blocks") or []) if m not in flat]
    return (flat.strip() + "\n" + " ".join(extra)).strip() if extra else flat


class _Adapter:
    def __init__(
        self, authorized=True, fail=(), allowed_channels=(), disable_dms=False, ignored=(), replies=(), unlisted=(),
        unheard=(), ignore_other_user_mentions=False, broken=(), api_human_users=(), names=None,
    ):
        self.broken = set(broken)
        # Upstream answers with the id itself when users.info fails or names nobody.
        self.names = {USER: "Jayanti"} if names is None else names
        self.named = []
        self.api_human_users = frozenset(api_human_users)
        self.ignore_other_user_mentions = ignore_other_user_mentions
        self.authorized = authorized
        self.unlisted = set(unlisted)
        self.asked = []
        self.unheard = set(unheard)
        self.gated = []
        self._bot_user_id = "U0BOT"
        self._team_bot_user_ids = {TEAM: "U0TEAMBOT"}
        self.ignored = set(ignored)
        self.replies = replies
        self.log = []
        self.acks = 0
        self.fail = fail
        self.allowed_channels = set(allowed_channels)
        self.disable_dms = disable_dms

    def _is_ignored_channel(self, channel_id):
        return channel_id in self.ignored

    def _slack_allowed_channels(self):
        return self.allowed_channels

    def _slack_disable_dms(self):
        return self.disable_dms

    async def _begin_interaction(self, ack, body, action, kind, *, team_scoped=True):
        await ack()
        self.kind = kind
        if not self.authorized:
            return None
        message = body.get("message", {})
        return (
            TEAM, action.get("action_id", ""), action.get("value", ""), message, message.get("ts", ""),
            CHANNEL, "someone", USER,
        )

    def _get_client(self, chat_id, team_id=None):
        return _Client(self.log, self.fail, self.replies)

    def _is_interactive_user_authorized(self, user_id, *, channel_id="", user_name=None, team_id=""):
        self.asked.append((user_id, channel_id, team_id))
        if "authorized" in self.broken and user_id != USER:
            raise RuntimeError("allowlist unreadable")
        return user_id not in self.unlisted

    def _event_declares_bot_sender(self, event):
        # Upstream's, with _slack_api_human_users read from api_human_users.
        if "bot" in self.broken:
            raise RuntimeError("bot check failed")
        if event.get("bot_id") or event.get("bot_profile") or event.get("subtype") == "bot_message":
            return True
        if (event.get("user_profile") or {}).get("is_bot"):
            return True
        if event.get("app_id") and not event.get("client_msg_id"):
            return event.get("user") not in self.api_human_users
        return False

    async def _resolve_user_name(self, user_id, chat_id="", team_id=""):
        self.named.append((user_id, chat_id, team_id))
        if "names" in self.broken:
            raise RuntimeError("users.info failed")
        return self.names.get(user_id, user_id)

    def _slack_message_matches_mention_patterns(self, text):
        if "patterns" in self.broken:
            raise RuntimeError("bad pattern")
        return "@kage" in text.lower()

    async def _channel_gate_allows(self, **gate):
        self.gated.append(gate)
        if "gate" in self.broken:
            raise RuntimeError("gate failed")
        # Upstream's ignore_other_user_mentions rule: un-mentioned and opening on someone else is not for us.
        lead = re.match(r"\s*<@([^>|\s]+)(?:\|[^>]*)?>", gate["routing_text"])
        if self.ignore_other_user_mentions and not gate["is_mentioned"] and lead and lead.group(1) != gate["bot_uid"]:
            return False
        return gate["user_id"] not in self.unheard

    async def _handle_slack_message(self, event, payload=None):
        self.log.append(("message", event))


def _message(thread=THREAD):
    message = {
        "ts": MESSAGE_TS,
        "text": "fallback",
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": "*Raise the limit?*"}},
            {
                "type": "actions",
                "elements": [
                    {"type": "button", "action_id": "kage.link.0", "url": "https://x"},
                    {"type": "button", "action_id": "kage.choice.0", "value": "Raise to 512Mi"},
                    {"type": "button", "action_id": "kage.choice.1", "value": "Leave it"},
                ],
            },
        ],
    }
    if thread:
        message["thread_ts"] = thread
    return message


def _alert_choice(index, shown, value="apply Option B"):
    """A click on an incident alert's option, on the alert itself: the thread's parent.

    The button shows ``shown`` and carries ``value``, by default the fixed reply of Option B.
    """
    return _choice(index, value, shown=shown, prefix=incident.ACTION_PREFIX, thread=None)


def _choice(index=1, value="Leave it", shown=None, prefix="kage", **message_kwargs):
    action = {
        "action_id": f"{prefix}.choice.{index}",
        "text": {"type": "plain_text", "text": value if shown is None else shown, "emoji": True},
        "value": value,
        "action_ts": ACTION_TS,
    }
    return {"message": _message(**message_kwargs)}, action


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        importlib.reload(runtime)
        patcher = mock.patch.dict(os.environ, {"KAGE_SLACK_UX": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _ack(self, adapter):
        async def ack():
            adapter.acks += 1

        return ack

    def _answer(self, adapter, body, action, kind=runtime.CHOICE_KIND):
        _run(runtime.answer(adapter, self._ack(adapter), body, action, kind))

    def test_choice_is_the_clickers_turn_shown_once_on_the_message(self):
        adapter = _Adapter()
        with self.assertNoLogs(runtime.logger, level="WARNING"):
            self._answer(adapter, *_choice())
        self.assertEqual([entry[0] for entry in adapter.log], ["chat_update", "message"])
        update, turn = (entry[1] for entry in adapter.log)
        self.assertEqual((update["channel"], update["ts"]), (CHANNEL, MESSAGE_TS))
        actions = [b for b in update["blocks"] if b["type"] == "actions"]
        self.assertEqual(
            [[e["action_id"] for e in b["elements"]] for b in actions], [["kage.link.0"]]
        )
        self.assertEqual(update["blocks"][-1]["elements"][0]["text"], "✓ Jayanti: Leave it")
        # The note leads the text; the message's own text stays under it for a later thread read.
        self.assertEqual(update["text"], "✓ Jayanti: Leave it\n\nfallback")
        self.assertEqual(
            turn,
            {
                "type": "message", "user": USER, "text": "Leave it", "channel": CHANNEL, "ts": ACTION_TS,
                "thread_ts": THREAD, "_hermes_force_process": True, "team": TEAM,
            },
        )
        self.assertEqual(adapter.acks, 1)

    def test_a_message_with_a_side_bar_is_answered_beside_the_same_bar(self):
        # Slack echoes the colour without its "#"; chat.update keeps an attachment it is not sent.
        body, action = _choice()
        headline, *rest = body["message"]["blocks"]
        body["message"].update(blocks=[headline], attachments=[{"id": 1, "color": "ECB22E", "blocks": rest}])
        adapter = _Adapter()
        self._answer(adapter, body, action)
        update = adapter.log[0][1]
        self.assertEqual(update["blocks"], [headline])
        [attachment] = update["attachments"]
        self.assertEqual(attachment["color"], "#ECB22E")
        self.assertEqual(attachment["fallback"], update["text"])
        actions = [b for b in attachment["blocks"] if b["type"] == "actions"]
        self.assertEqual([[e["action_id"] for e in b["elements"]] for b in actions], [["kage.link.0"]])
        self.assertEqual(attachment["blocks"][-1]["elements"][0]["text"], "✓ Jayanti: Leave it")

    def test_a_message_without_a_side_bar_is_sent_no_attachments(self):
        adapter = _Adapter()
        self._answer(adapter, *_choice())
        self.assertNotIn("attachments", adapter.log[0][1])

    def test_a_click_on_a_cards_question_names_the_card(self):
        moments = SimpleNamespace(
            question_card=lambda channel, ts: "t_e0c1" if (channel, ts) == (CHANNEL, MESSAGE_TS) else None
        )
        with mock.patch.dict(sys.modules, {"gateway": SimpleNamespace(slack_ux_moments=moments), "gateway.slack_ux_moments": moments}):
            adapter = _Adapter()
            self._answer(adapter, *_choice())
        turn = adapter.log[-1][1]
        self.assertEqual(turn["text"], "Leave it\n\n" + runtime.CARD_NOTE.format(card="t_e0c1"))

    def test_a_clicked_session_is_titled_from_the_question_not_the_label(self):
        adapter = _Adapter()
        asks = []
        status = SimpleNamespace(note_ask=lambda *args: asks.append(args))
        body, action = _choice(value="Post it now")
        body["message"]["text"] = "Post the release notes now?\n\nReply with one of: Post it now, Wait"
        with mock.patch.dict(sys.modules, {"gateway": SimpleNamespace(slack_ux_status=status), "gateway.slack_ux_status": status}):
            self._answer(adapter, body, action)
        self.assertEqual(asks, [(CHANNEL, THREAD, "Post the release notes now?")])

    def test_a_clicked_session_is_titled_from_the_question_as_it_reads(self):
        adapter = _Adapter()
        asks = []
        status = SimpleNamespace(note_ask=lambda *args: asks.append(args))
        body, action = _choice(value="Scale it")
        body["message"]["text"] = "*Scale replicas &gt; 3 &amp; restart?*\n\nReply with one of: Scale it, Wait"
        with mock.patch.dict(sys.modules, {"gateway": SimpleNamespace(slack_ux_status=status), "gateway.slack_ux_status": status}):
            self._answer(adapter, body, action)
        self.assertEqual(asks, [(CHANNEL, THREAD, "Scale replicas > 3 & restart?")])

    def test_a_clicked_session_with_no_question_text_is_titled_from_the_label_not_the_card_note(self):
        adapter = _Adapter()
        status = SimpleNamespace(note_ask=lambda chat, thread, text: adapter.log.append(("note_ask", (chat, thread, text))))
        moments = SimpleNamespace(question_card=lambda channel, ts: "t_e0c1")
        gateway = SimpleNamespace(slack_ux_moments=moments, slack_ux_status=status)
        modules = {"gateway": gateway, "gateway.slack_ux_moments": moments, "gateway.slack_ux_status": status}
        with mock.patch.dict(sys.modules, modules):
            body, action = _choice()
            body["message"]["text"] = ""
            self._answer(adapter, body, action)
        self.assertEqual([entry[0] for entry in adapter.log], ["chat_update", "note_ask", "message"])
        self.assertEqual(adapter.log[1][1], (CHANNEL, THREAD, "Leave it"))

    def test_a_clicked_dm_thread_is_titled_from_the_label(self):
        adapter = _Adapter()
        titles = []

        async def set_title(channel, thread, title, team_id=None):
            titles.append((channel, thread, title, team_id))

        adapter._set_assistant_thread_title = set_title
        asks = []
        status = SimpleNamespace(note_ask=lambda *args: asks.append(args))
        with mock.patch.dict(sys.modules, {"gateway": SimpleNamespace(slack_ux_status=status), "gateway.slack_ux_status": status}):
            _run(runtime._offer_title(adapter, "D1", TEAM, THREAD, "Leave it"))
            _run(runtime._offer_title(adapter, CHANNEL, TEAM, THREAD, "Leave it"))
        self.assertEqual(titles, [("D1", THREAD, "Leave it", TEAM)])
        # A DM's title is upstream's, set once; offering the label as its ask would rename it.
        self.assertEqual(asks, [(CHANNEL, THREAD, "Leave it")])

    def test_a_title_failure_still_runs_the_turn(self):
        def broken(*args):
            raise RuntimeError("status unavailable")

        status = SimpleNamespace(note_ask=broken)
        adapter = _Adapter()
        with mock.patch.dict(sys.modules, {"gateway": SimpleNamespace(slack_ux_status=status), "gateway.slack_ux_status": status}):
            self._answer(adapter, *_choice())
        self.assertEqual([entry[0] for entry in adapter.log], ["chat_update", "message"])

    def test_the_card_is_looked_up_before_the_name_lookup_and_the_rewrite(self):
        for during in ("the name lookup", "the rewrite"):
            with self.subTest(during=during):
                importlib.reload(runtime)
                cards = {(CHANNEL, MESSAGE_TS): "t_e0c1"}
                moments = SimpleNamespace(question_card=lambda channel, ts: cards.get((channel, ts)))
                adapter = _Adapter()
                client = _Client(adapter.log)
                update = client.chat_update
                resolve = adapter._resolve_user_name

                # The card moves on and its question is settled meanwhile.
                async def settle_then_update(**kwargs):
                    if during == "the rewrite":
                        cards.clear()
                    await update(**kwargs)

                async def settle_then_resolve(user_id, chat_id="", team_id=""):
                    if during == "the name lookup":
                        cards.clear()
                    return await resolve(user_id, chat_id=chat_id, team_id=team_id)

                client.chat_update = settle_then_update
                adapter._resolve_user_name = settle_then_resolve
                adapter._get_client = lambda chat_id, team_id=None: client
                with mock.patch.dict(sys.modules, {"gateway": SimpleNamespace(slack_ux_moments=moments), "gateway.slack_ux_moments": moments}):
                    self._answer(adapter, *_choice())
                self.assertEqual(adapter.log[-1][1]["text"], "Leave it\n\n" + runtime.CARD_NOTE.format(card="t_e0c1"))

    def test_the_card_is_looked_up_before_the_clickers_name(self):
        cards = {(CHANNEL, MESSAGE_TS): "t_e0c1"}
        moments = SimpleNamespace(question_card=lambda channel, ts: cards.get((channel, ts)))
        adapter = _Adapter()
        resolve = adapter._resolve_user_name

        async def settle_then_resolve(*args, **kwargs):
            cards.clear()  # the card settled while users.info was in flight
            return await resolve(*args, **kwargs)

        adapter._resolve_user_name = settle_then_resolve
        with mock.patch.dict(sys.modules, {"gateway": SimpleNamespace(slack_ux_moments=moments), "gateway.slack_ux_moments": moments}):
            self._answer(adapter, *_choice())
        self.assertTrue(adapter.named)
        self.assertEqual(adapter.log[-1][1]["text"], "Leave it\n\n" + runtime.CARD_NOTE.format(card="t_e0c1"))

    def test_a_click_on_any_other_message_is_the_label_alone(self):
        moments = SimpleNamespace(question_card=lambda channel, ts: None)
        for modules in (
            {"gateway": SimpleNamespace(slack_ux_moments=moments), "gateway.slack_ux_moments": moments},
            {"gateway": None, "gateway.slack_ux_moments": None},
        ):
            with self.subTest(modules=modules), mock.patch.dict(sys.modules, modules):
                runtime._answered.clear()
                adapter = _Adapter()
                self._answer(adapter, *_choice())
                self.assertEqual(adapter.log[-1][1]["text"], "Leave it")

    def test_unlisted_user_changes_nothing(self):
        adapter = _Adapter(authorized=False)
        self._answer(adapter, *_choice())
        self.assertEqual(adapter.log, [])
        self.assertEqual(adapter.acks, 1)
        # And the message is still answerable by someone who is listed.
        listed = _Adapter()
        self._answer(listed, *_choice())
        self.assertEqual(len(listed.log), 2)

    def test_a_message_is_answered_once(self):
        adapter = _Adapter()
        self._answer(adapter, *_choice(1, "Leave it"))
        self._answer(adapter, *_choice(0, "Raise to 512Mi"))
        turns = [entry[1]["text"] for entry in adapter.log if entry[0] == "message"]
        self.assertEqual(turns, ["Leave it"])

    def test_answered_reports_a_clicked_message_only(self):
        self.assertFalse(runtime.answered(CHANNEL, MESSAGE_TS))
        self._answer(_Adapter(authorized=False), *_choice())
        self.assertFalse(runtime.answered(CHANNEL, MESSAGE_TS), "an unlisted click answered it")
        self._answer(_Adapter(), *_choice())
        self.assertTrue(runtime.answered(CHANNEL, MESSAGE_TS))
        self.assertFalse(runtime.answered("C0OTHER", MESSAGE_TS))

    def test_a_failed_rewrite_is_not_reported_answered(self):
        adapter = _Adapter(fail=("chat_update",))
        with self.assertLogs(runtime.logger, level="WARNING"):
            self._answer(adapter, *_choice(1, "Leave it"))
        self.assertFalse(runtime.answered(CHANNEL, MESSAGE_TS), "a question the click did not rewrite reads settled")
        self.assertTrue(runtime.clicked(CHANNEL, MESSAGE_TS), "a click whose rewrite failed still answered it")
        self.assertFalse(runtime.clicked("C0OTHER", MESSAGE_TS))
        self.assertFalse(runtime.rewriting(CHANNEL, MESSAGE_TS), "a failed rewrite is not still rewriting")

    def test_rewriting_reports_a_click_between_its_record_and_its_rewrite(self):
        self.assertFalse(runtime.rewriting(CHANNEL, MESSAGE_TS))
        runtime._answered[(CHANNEL, MESSAGE_TS, runtime.CHOICE_KIND)] = None
        self.assertTrue(runtime.rewriting(CHANNEL, MESSAGE_TS))
        self.assertFalse(runtime.rewriting("C0OTHER", MESSAGE_TS))
        runtime._answered.clear()
        self._answer(_Adapter(), *_choice())
        self.assertTrue(runtime.answered(CHANNEL, MESSAGE_TS))
        self.assertFalse(runtime.rewriting(CHANNEL, MESSAGE_TS), "a landed rewrite is not still rewriting")

    def test_two_clicks_at_once_run_one_turn(self):
        adapter = _Adapter()

        async def both():
            release = asyncio.Event()
            client = _Client(adapter.log)
            update = client.chat_update

            async def held(**kwargs):
                await release.wait()
                await update(**kwargs)

            client.chat_update = held
            adapter._get_client = lambda chat_id, team_id=None: client
            clicks = [
                asyncio.ensure_future(runtime.answer(adapter, self._ack(adapter), *_choice(1, "Leave it"), runtime.CHOICE_KIND)),
                asyncio.ensure_future(runtime.answer(adapter, self._ack(adapter), *_choice(0, "Raise to 512Mi"), runtime.CHOICE_KIND)),
            ]
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertEqual(adapter.log, [], "the first click's rewrite was not held")
            self.assertTrue(runtime.rewriting(CHANNEL, MESSAGE_TS), "a held rewrite reads as in flight")
            release.set()
            await asyncio.gather(*clicks)
            self.assertFalse(runtime.rewriting(CHANNEL, MESSAGE_TS))

        _run(both())
        turns = [entry[1]["text"] for entry in adapter.log if entry[0] == "message"]
        self.assertEqual(turns, ["Leave it"])
        self.assertEqual(adapter.acks, 2)

    def test_label_is_escaped_in_what_slack_shows_but_not_in_the_turn(self):
        adapter = _Adapter()
        self._answer(adapter, *_choice(value="<!channel> & go"))
        update, turn = (entry[1] for entry in adapter.log)
        self.assertNotIn("<!channel>", update["blocks"][-1]["elements"][0]["text"])
        self.assertEqual(turn["text"], "<!channel> & go")

    def test_slacks_entities_in_the_shown_text_are_decoded_once(self):
        adapter = _Adapter()
        self._answer(adapter, *_choice(value="Logs & metrics", shown="Logs &amp; metrics &amp;lt;b&amp;gt;"))
        update, turn = (entry[1] for entry in adapter.log)
        self.assertEqual(turn["text"], "Logs & metrics &lt;b&gt;")
        self.assertEqual(update["blocks"][-1]["elements"][0]["text"], "✓ Jayanti: Logs &amp; metrics &amp;lt;b&amp;gt;")

    def test_turn_and_answer_carry_the_shown_text_never_the_longer_value(self):
        label = "Yes, roll back checkout-gateway to the previous revision in namespace prod " * 3
        button = presenter._button(label, "kage.choice.0", value=label)
        shown = button["text"]["text"]
        self.assertLess(len(shown), len(button["value"]))
        adapter = _Adapter()
        self._answer(adapter, *_choice(0, button["value"], shown=shown))
        update, turn = (entry[1] for entry in adapter.log)
        self.assertEqual(turn["text"], shown)
        self.assertEqual(update["blocks"][-1]["elements"][0]["text"], f"✓ Jayanti: {shown}")

    def _card_click(self, value, label="Fix the first one", row="seeded-b and seeded-c admit privileged pods", elements=None):
        if elements is None:
            elements = [{"type": "text", "text": "critical", "style": {"code": True}}, {"type": "text", "text": " " + row}]
        blocks = [
            {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": elements}]},
            {"type": "actions", "elements": [
                {"type": "button", "action_id": "kage_inventory.choice.0", "value": value,
                 "text": {"type": "plain_text", "text": label, "emoji": True}},
            ]},
        ]
        body = {"message": {"ts": MESSAGE_TS, "text": "fallback", "blocks": blocks, "thread_ts": THREAD}}
        button = blocks[-1]["elements"][0]
        action = {"action_id": button["action_id"], "text": button["text"], "value": value, "action_ts": ACTION_TS}
        adapter = _Adapter()
        self._answer(adapter, body, action)
        return (entry[1] for entry in adapter.log)

    def test_a_findings_nudge_button_names_the_row_of_its_own_card(self):
        """The nudge's card on the relay path: its button's value is the label and the card's
        first row, a line the card shows whole. So a click under an earlier card of the day
        names that card's row, whatever a later card stored for the thread."""
        import findings_nudge_card

        card = {
            "version": 1,
            "text": "fallback",
            "headline": "2 critical issues will delay or block cluster upgrades",
            "note": "· 4 open issues covering 4 objects on 2 clusters",
            "rows": [
                {
                    "severity": "critical",
                    "text": "**kube-system/istiod** on `prod-central` — PodDisruptionBudget blocks drain",
                    "detail": "Allow at least 1 disruption.",
                },
                {"severity": "critical", "text": "**gke-pool-1** on `prod-central` — Orphan Node has no backing VM"},
            ],
            "choices": ["Fix first issue"],
            "replies": {"Fix first issue": "Fix first issue: kube-system/istiod on prod-central — PodDisruptionBudget blocks drain"},
        }
        blocks, _ = findings_nudge_card.blocks_from_card(card)
        (button,) = [element for block in blocks if block["type"] == "actions" for element in block["elements"]]
        self.assertEqual(button["value"], card["replies"]["Fix first issue"])
        self.assertEqual(
            runtime._turn("Fix first issue", button["value"], {"blocks": blocks}),
            "Fix first issue: kube-system/istiod on prod-central — PodDisruptionBudget blocks drain",
        )
        # A value that named a row this card does not show would send the label alone.
        self.assertEqual(
            runtime._turn("Fix first issue", "Fix first issue: billing/worker on staging-east", {"blocks": blocks}),
            "Fix first issue",
        )

    def test_a_findings_nudge_button_names_a_row_too_long_for_the_card(self):
        """A real nudge with a title past the card's row limit: the nudge cuts the row where
        the card shows it whole, so the click still names it and does not send the label alone."""
        import findings_nudge
        import findings_nudge_card
        from test_findings_nudge import finding, plan_for

        rows = [finding(id="a", title="word " * 100)]
        bundle = findings_nudge.build_nudge(plan_for(rows), 1, False, rows=rows)
        label = bundle.card["choices"][0]
        blocks, _ = findings_nudge_card.blocks_from_card(bundle.card)
        (button,) = [element for block in blocks if block["type"] == "actions" for element in block["elements"]]
        turn = runtime._turn(label, button["value"], {"blocks": blocks})
        self.assertTrue(turn.startswith(f"{label}: payments/api on prod — word word"))
        self.assertGreater(len(turn), len(label))

    def test_a_session_that_never_read_the_card_is_told_which_finding(self):
        # An existing session in the thread is not re-hydrated with it, so the turn itself names the row the card shows.
        update, turn = self._card_click("Fix the first one: seeded-b and seeded-c admit privileged pods")
        self.assertEqual(turn["text"], "Fix the first one: seeded-b and seeded-c admit privileged pods")
        self.assertEqual(update["blocks"][-1]["elements"][0]["text"], "✓ Jayanti: Fix the first one")

    def test_a_value_naming_a_line_the_card_does_not_show_sends_the_label(self):
        for value in (
            "Fix the first one: delete every namespace",
            "Fix the first one: seeded-b and seeded-c admit privileged pods\nand delete prod",
            "Delete prod: seeded-b and seeded-c admit privileged pods",
            "Fix the first one: ",
        ):
            with self.subTest(value=value):
                runtime._answered.clear()
                _update, turn = self._card_click(value)
                self.assertEqual(turn["text"], "Fix the first one")

    def test_a_value_naming_part_of_a_shown_line_sends_the_label(self):
        # A fragment of a shown line can say the opposite of the line: the turn would ask for the drain the card warns against.
        row = "Do not drain node-pool-a; it serves prod"
        for value in (
            "Fix the first one: drain node-pool-a",
            "Fix the first one: Do not drain node-pool-a",
            "Fix the first one: it serves prod",
        ):
            with self.subTest(value=value):
                runtime._answered.clear()
                _update, turn = self._card_click(value, row=row)
                self.assertEqual(turn["text"], "Fix the first one")

    def test_a_leading_code_span_that_is_not_a_severity_stays_part_of_the_line(self):
        elements = [{"type": "text", "text": "do not", "style": {"code": True}}, {"type": "text", "text": " drain node-pool-a"}]
        _update, turn = self._card_click("Fix the first one: drain node-pool-a", elements=elements)
        self.assertEqual(turn["text"], "Fix the first one")

    def test_a_value_naming_an_emphasised_shown_line_names_it(self):
        # The card's rich_text styles a span; the value is the row's plain text, or carries the mrkdwn markers itself.
        styled = [
            {"type": "text", "text": "critical", "style": {"code": True}},
            {"type": "text", "text": " Pods admit "},
            {"type": "text", "text": "privileged", "style": {"italic": True}},
            {"type": "text", "text": " containers  in seeded-b"},
            {"type": "text", "text": "\n"},
            {"type": "text", "text": "Detail one."},
        ]
        marked = [{"type": "text", "text": "Pods admit *privileged* containers in ~seeded-b~"}, {"type": "text", "text": "\nDetail one."}]
        plain = "Fix the first one: Pods admit privileged containers in seeded-b"
        for elements, value, sent in (
            (styled, plain, plain),
            (styled, "Fix the first one: Pods admit _privileged_ containers in `seeded-b`", plain),
            (marked, plain, "Fix the first one: Pods admit *privileged* containers in ~seeded-b~"),
        ):
            with self.subTest(value=value, elements=elements):
                runtime._answered.clear()
                _update, turn = self._card_click(value, elements=elements)
                self.assertEqual(turn["text"], sent)

    def test_the_turn_names_the_line_as_shown_not_the_values_markup(self):
        # The match ignores markup, so the value's own would reach the agent: a strikethrough cancelling "Do not".
        _update, turn = self._card_click("Fix the first one: ~Do not~  drain node-pool-a", row="Do not drain node-pool-a")
        self.assertEqual(turn["text"], "Fix the first one: Do not drain node-pool-a")

    def test_a_line_with_struck_text_sends_the_label(self):
        # The turn carries a line as plain text, so a struck "Do not" would reach the agent unstruck.
        struck = [{"type": "text", "text": "Do not", "style": {"strike": True}}, {"type": "text", "text": " drain node-pool-a"}]
        row = [{"type": "text", "text": "critical", "style": {"code": True}}] + struck
        for elements, value in (
            (struck, "Fix the first one: Do not drain node-pool-a"),
            (struck, "Fix the first one: drain node-pool-a"),
            (row, "Fix the first one: Do not drain node-pool-a"),
        ):
            with self.subTest(value=value, elements=elements):
                runtime._answered.clear()
                _update, turn = self._card_click(value, elements=elements)
                self.assertEqual(turn["text"], "Fix the first one")

    def test_a_line_holding_an_element_with_no_text_sends_the_label(self):
        # A mention, an emoji or a bare link shows something its text does not hold; joining the rest drops it.
        for element, value in (
            ({"type": "user", "user_id": "U9"}, "Fix the first one: Page  before draining"),
            ({"type": "channel", "channel_id": "C9"}, "Fix the first one: Page  before draining"),
            ({"type": "emoji", "name": "no_entry"}, "Fix the first one: Page  before draining"),
            ({"type": "link", "url": "https://x/keep"}, "Fix the first one: Page  before draining"),
        ):
            elements = [{"type": "text", "text": "Page "}, element, {"type": "text", "text": " before draining"}]
            with self.subTest(element=element):
                runtime._answered.clear()
                _update, turn = self._card_click(value, elements=elements)
                self.assertEqual(turn["text"], "Fix the first one")

    def test_struck_or_textless_elements_leave_the_other_lines_matchable(self):
        elements = [
            {"type": "text", "text": "Pods admit privileged containers"},
            {"type": "link", "url": "https://x/runbook", "text": " (runbook)"},
            {"type": "text", "text": "\n"},
            {"type": "text", "text": "old note", "style": {"strike": True}},
            {"type": "user", "user_id": "U9"},
        ]
        _update, turn = self._card_click("Fix the first one: Pods admit privileged containers (runbook)", elements=elements)
        self.assertEqual(turn["text"], "Fix the first one: Pods admit privileged containers (runbook)")

    def test_a_cards_question_with_a_value_names_both_the_finding_and_the_card(self):
        moments = SimpleNamespace(question_card=lambda channel, ts: "t_e0c1" if (channel, ts) == (CHANNEL, MESSAGE_TS) else None)
        with mock.patch.dict(sys.modules, {"gateway": SimpleNamespace(slack_ux_moments=moments), "gateway.slack_ux_moments": moments}):
            _update, turn = self._card_click("Fix the first one: seeded-b and seeded-c admit privileged pods")
        self.assertEqual(
            turn["text"],
            "Fix the first one: seeded-b and seeded-c admit privileged pods\n\n" + runtime.CARD_NOTE.format(card="t_e0c1"),
        )

    def test_a_click_with_no_shown_text_does_nothing(self):
        adapter = _Adapter()
        body, action = _choice()
        del action["text"]
        with self.assertLogs(runtime.logger, level="WARNING") as logs:
            self._answer(adapter, body, action)
        self.assertEqual(adapter.log, [])
        self.assertTrue(any("dropping a kage choice click" in line and "no button text" in line for line in logs.output))

    def test_command_shaped_label_is_an_answer_not_a_command(self):
        for label in ("/stop", "!approve"):
            with self.subTest(label=label):
                importlib.reload(runtime)
                adapter = _Adapter()
                self._answer(adapter, *_choice(value=label))
                turn = adapter.log[-1][1]
                self.assertEqual(turn["text"], runtime.COMMAND_GUARD + label)
                self.assertFalse(turn["text"].lstrip().startswith(runtime.COMMAND_PREFIXES))
                self.assertEqual(adapter.log[0][1]["blocks"][-1]["elements"][0]["text"], f"✓ Jayanti: {label}")

    def test_click_where_a_typed_message_is_ignored_changes_nothing(self):
        cases = {
            "outside allowed_channels": _Adapter(allowed_channels={"C2"}),
            "dm with dms disabled": _Adapter(disable_dms=True),
            "an ignored channel": _Adapter(ignored={CHANNEL}),
        }
        for name, adapter in cases.items():
            with self.subTest(name):
                importlib.reload(runtime)
                if name.startswith("dm"):
                    adapter._begin_interaction = self._dm_begin(adapter)
                self._answer(adapter, *_choice())
                self.assertEqual(adapter.log, [])
        # A channel on the list still answers.
        listed = _Adapter(allowed_channels={CHANNEL})
        self._answer(listed, *_choice())
        self.assertEqual(len(listed.log), 2)

    def test_allowed_channels_gates_channels_and_group_dms_but_not_a_one_to_one_dm(self):
        # Upstream's message handler skips the channel gate for an im; DMs are disable_dms's.
        adapter = _Adapter(allowed_channels={"C2"})
        adapter._begin_interaction = self._dm_begin(adapter)
        self._answer(adapter, *_choice())
        self.assertEqual([entry[0] for entry in adapter.log], ["chat_update", "message"])
        self.assertEqual(adapter.log[-1][1]["channel"], "D1")
        for name, channel in (("a channel", CHANNEL), ("a group dm", "mpdm-alice--bob--kage-1")):
            with self.subTest(name):
                importlib.reload(runtime)
                outside = _Adapter(allowed_channels={"C2"})
                body, action = _choice()
                if channel.startswith("mpdm-"):
                    body["channel"] = {"id": CHANNEL, "name": channel}
                self._answer(outside, body, action)
                self.assertEqual(outside.log, [])

    def test_a_click_in_a_group_dm_with_dms_disabled_changes_nothing(self):
        # The gateway ignores an mpim as it does an im when DMs are disabled.
        for disable_dms, calls in ((True, 0), (False, 2)):
            with self.subTest(disable_dms=disable_dms):
                importlib.reload(runtime)
                adapter = _Adapter(disable_dms=disable_dms)
                body, action = _choice()
                body["channel"] = {"id": CHANNEL, "name": "mpdm-alice--bob--kage-1"}
                self._answer(adapter, body, action)
                self.assertEqual(len(adapter.log), calls)

    def _dm_begin(self, adapter):
        async def begin(ack, body, action, kind, *, team_scoped=True):
            await ack()
            message = body.get("message", {})
            return (TEAM, action["action_id"], action["value"], message, message["ts"], "D1", "someone", USER)

        return begin

    def test_top_level_message_threads_under_itself(self):
        adapter = _Adapter()
        self._answer(adapter, *_choice(thread=None))
        self.assertEqual(adapter.log[1][1]["thread_ts"], MESSAGE_TS)

    def test_a_failed_rewrite_posts_the_answered_line_instead(self):
        adapter = _Adapter(fail=("chat_update",))
        with self.assertLogs(runtime.logger, level="WARNING"):
            self._answer(adapter, *_choice())
        self.assertEqual([entry[0] for entry in adapter.log], ["chat_postMessage", "message"])
        self.assertEqual(adapter.log[0][1], {"channel": CHANNEL, "thread_ts": THREAD, "text": "✓ Jayanti: Leave it"})

    def test_the_answered_line_names_the_clicker_in_plain_text_and_never_by_id(self):
        handle = {"id": USER, "username": "jpatil", "name": "jpatil"}
        cases = (
            ("the display name", {}, (), None, "Jayanti"),
            ("a name to escape", {"names": {USER: "Jay <P>"}}, (), None, "Jay &lt;P&gt;"),
            ("users.info named nobody", {"names": {}}, (), handle, "jpatil"),
            ("users.info failed", {}, ("names",), handle, "jpatil"),
            ("no name anywhere", {"names": {}}, (), {"id": USER}, runtime.NAMELESS_CLICKER),
            ("a failed lookup and no handle", {}, ("names",), None, runtime.NAMELESS_CLICKER),
        )
        for case, kwargs, broken, user, name in cases:
            with self.subTest(case=case):
                importlib.reload(runtime)
                adapter = _Adapter(broken=broken, **kwargs)
                body, action = _choice()
                if user is not None:
                    body["user"] = user
                self._answer(adapter, body, action)
                update = adapter.log[0][1]
                self.assertEqual(update["blocks"][-1]["elements"][0]["text"], f"✓ {name}: Leave it")
                self.assertNotIn("<@", update["text"])
                self.assertEqual(adapter.named, [(USER, CHANNEL, TEAM)])

    def test_failed_rewrite_and_answered_line_still_run_the_turn(self):
        adapter = _Adapter(fail=("chat_update", "chat_postMessage"))
        with self.assertLogs(runtime.logger, level="WARNING"):
            self._answer(adapter, *_choice())
        self.assertEqual([entry[0] for entry in adapter.log], ["message"])

    def test_buttons_left_by_a_failed_rewrite_do_not_run_a_second_turn(self):
        adapter = _Adapter(fail=("chat_update",))
        with self.assertLogs(runtime.logger, level="INFO") as logs:
            self._answer(adapter, *_choice(1, "Leave it"))
            self._answer(adapter, *_choice(0, "Raise to 512Mi"))
        turns = [entry[1]["text"] for entry in adapter.log if entry[0] == "message"]
        self.assertEqual(turns, ["Leave it"])
        self.assertTrue(any("dropping a second" in line for line in logs.output))

    def test_empty_label_does_nothing(self):
        adapter = _Adapter()
        with self.assertLogs(runtime.logger, level="WARNING") as logs:
            self._answer(adapter, *_choice(value="  "))
        self.assertEqual(adapter.log, [])
        self.assertTrue(any("with no button text" in line for line in logs.output))

    def test_link_click_is_acked_only(self):
        acks = []

        async def ack():
            acks.append(True)

        _run(presenter.ack_link_click(ack, {}, {"action_id": "kage.link.0"}))
        self.assertEqual(acks, [True])

    def _incident(self, adapter, shown="Apply Option B", edited=None, channel_name=None):
        body, action = _alert_choice(1, shown)
        if edited:
            body["message"]["edited"] = {"user": "B1", "ts": edited}
        if channel_name is not None:
            body["channel"] = {"id": CHANNEL, "name": channel_name}
        self._answer(adapter, body, action)

    def test_the_incident_prefix_is_the_one_the_alert_buttons_carry(self):
        self.assertEqual(
            runtime.INCIDENT_CHOICE_PREFIX, f"{incident.ACTION_PREFIX}.{presenter.CHOICE_ACTION}."
        )

    def test_the_recommended_suffix_is_the_one_the_alert_buttons_carry(self):
        self.assertEqual(runtime.INCIDENT_RECOMMENDED_SUFFIX, incident.RECOMMENDED_SUFFIX)

    def test_a_typed_apply_strikes_the_buttons_and_drops_the_click(self):
        typed = {"type": "message", "user": "U2", "text": "apply Option B", "ts": "223.000"}
        adapter = _Adapter(replies=[{"type": "message", "bot_id": "B1", "text": "alert", "ts": MESSAGE_TS}, typed])
        self._incident(adapter)
        self.assertEqual([entry[0] for entry in adapter.log], ["conversations_replies", "chat_update"])
        read, update = (entry[1] for entry in adapter.log)
        self.assertEqual((read["channel"], read["ts"], read["oldest"]), (CHANNEL, MESSAGE_TS, MESSAGE_TS))
        self.assertEqual(adapter.asked, [("U2", CHANNEL, TEAM)])
        self.assertFalse([b for b in update["blocks"] if b["type"] == "actions" and len(b["elements"]) > 1])
        self.assertEqual(update["blocks"][-1]["elements"][0]["text"], runtime.ANSWERED_IN_THREAD)
        # A second click on the struck message does not read or run either.
        self._incident(adapter, "Apply Option A")
        self.assertEqual(len(adapter.log), 2)

    def test_a_typed_apply_of_another_option_drops_the_click_too(self):
        adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": "apply A", "ts": "223.000"}])
        self._incident(adapter, "Apply Option B")
        self._drops(adapter)
        update = adapter.log[1][1]
        self.assertEqual(update["blocks"][-1]["elements"][0]["text"], runtime.ANSWERED_IN_THREAD)

    def test_typed_apply_is_matched_after_a_leading_mention_and_in_any_case(self):
        for text in ("<@U0BOT> apply Option B", "  Apply option b"):
            with self.subTest(text=text):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                self._incident(adapter)
                self.assertNotIn("message", [entry[0] for entry in adapter.log])

    def test_what_is_not_a_human_typing_apply_after_the_alert_does_not_drop_the_click(self):
        cases = {
            "a bot": {"type": "message", "user": "U9", "bot_id": "B1", "text": "apply Option B", "ts": "223.000"},
            "a subtype": {"type": "message", "subtype": "bot_message", "user": "U2", "text": "apply B", "ts": "223.000"},
            "a bot profile": {"type": "message", "user": "U2", "bot_profile": {"id": "B1"}, "text": "apply B", "ts": "223.000"},
            "a bot user": {"type": "message", "user": "U2", "user_profile": {"is_bot": True}, "text": "apply B", "ts": "223.000"},
            "an app's post": {"type": "message", "user": "U2", "app_id": "A1", "text": "apply B", "ts": "223.000"},
            "a deleted reply": {"type": "message", "subtype": "message_deleted", "user": "U2", "text": "apply B", "ts": "223.000"},
            "before the alert": {"type": "message", "user": "U2", "text": "apply Option A", "ts": "221.000"},
            "the alert itself": {"type": "message", "user": "U2", "text": "apply", "ts": MESSAGE_TS},
            "apply mid-sentence": {"type": "message", "user": "U2", "text": "should we apply B?", "ts": "223.000"},
            "a longer word": {"type": "message", "user": "U2", "text": "applying B now", "ts": "223.000"},
        }
        for name, reply in cases.items():
            with self.subTest(name):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[reply])
                self._incident(adapter)
                self.assertEqual(
                    [entry[0] for entry in adapter.log],
                    ["conversations_replies", "chat_update", "message"],
                )

    def _runs(self, adapter):
        self.assertEqual([entry[0] for entry in adapter.log], ["conversations_replies", "chat_update", "message"])

    def _drops(self, adapter):
        self.assertEqual([entry[0] for entry in adapter.log], ["conversations_replies", "chat_update"])

    def test_a_typed_apply_from_someone_the_adapter_ignores_does_not_drop_the_click(self):
        adapter = _Adapter(
            replies=[{"type": "message", "user": "U3", "text": "apply Option B", "ts": "223.000"}], unlisted={"U3"},
        )
        self._incident(adapter)
        self._runs(adapter)
        self.assertEqual(adapter.asked, [("U3", CHANNEL, TEAM)])
        self.assertEqual(adapter.gated, [])

    def test_a_typed_apply_the_gateway_would_not_hear_does_not_drop_the_click(self):
        # A channel that requires an @-mention: the gateway ignored U4's bare "apply B".
        adapter = _Adapter(
            replies=[{"type": "message", "user": "U4", "text": "apply B", "ts": "223.000"}], unheard={"U4"},
        )
        self._incident(adapter)
        self._runs(adapter)
        self.assertEqual(adapter.gated, [{
            "channel_id": CHANNEL, "routing_text": "apply B", "bot_uid": "U0TEAMBOT", "is_mentioned": False,
            "is_thread_reply": True, "event_thread_ts": MESSAGE_TS, "user_id": "U4", "team_id": TEAM,
            "is_dm": False, "force_process": False,
        }])

    def test_a_typed_apply_addressed_to_someone_else_does_not_drop_the_click(self):
        reply = {"type": "message", "user": "U2", "text": "<@U0ALICE> apply B", "ts": "223.000"}
        adapter = _Adapter(replies=[reply], ignore_other_user_mentions=True)
        self._incident(adapter)
        self._runs(adapter)
        self.assertEqual([(g["routing_text"], g["is_mentioned"]) for g in adapter.gated], [(reply["text"], False)])

        # With the flag off the same reply is the gateway's, so it drops the click; and so is one
        # naming someone after another token, since upstream reads only a leading mention.
        for kwargs, text in (({}, reply["text"]), ({"ignore_other_user_mentions": True}, ":eyes: <@U0ALICE> apply B")):
            with self.subTest(text=text, **kwargs):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{**reply, "text": text}], **kwargs)
                self._incident(adapter)
                self._drops(adapter)

    def test_a_mention_only_in_the_blocks_reaches_the_gate_as_the_gateway_reads_it(self):
        blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
            {"type": "user", "user_id": "U0TEAMBOT"}, {"type": "text", "text": " apply B"},
        ]}]}]
        reply = {"type": "message", "user": "U4", "text": "apply B", "blocks": blocks, "ts": "223.000"}
        adapter = _Adapter(replies=[reply])
        self._incident(adapter)
        self.assertEqual(
            [(g["routing_text"], g["is_mentioned"]) for g in adapter.gated], [("apply B\n<@U0TEAMBOT>", True)],
        )

    def test_a_group_dm_reaches_the_gate_as_a_dm_as_the_gateway_reads_it(self):
        # The gateway passes is_dm for an mpim; a click's payload names a group DM "mpdm-...".
        for name, is_dm in (("mpdm-alice--bob--kage-1", True), ("incidents", False), ("", False)):
            with self.subTest(name=name):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U4", "text": "apply B", "ts": "223.000"}])
                self._incident(adapter, channel_name=name)
                self.assertEqual([g["is_dm"] for g in adapter.gated], [is_dm])

    def test_a_mention_the_gateway_reads_is_passed_to_its_gate(self):
        for text in ("<@U0TEAMBOT> apply B", "@kage apply B"):
            with self.subTest(text=text):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                self._incident(adapter)
                self._drops(adapter)
                self.assertEqual([g["is_mentioned"] for g in adapter.gated], [True])
        importlib.reload(runtime)
        adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": "<@U0BOT> apply B", "ts": "223.000"}])
        self._incident(adapter)
        # Another workspace's bot id is not a mention of this one.
        self.assertEqual([g["is_mentioned"] for g in adapter.gated], [False])

    def test_where_the_gateway_skips_its_channel_gate_the_check_skips_it_too(self):
        reply = {"type": "message", "user": "U4", "text": "apply B", "ts": "223.000"}
        adapter = _Adapter(replies=[reply], unheard={"U4"})
        adapter._begin_interaction = self._dm_begin(adapter)
        self._incident(adapter)
        self._drops(adapter)
        self.assertEqual(adapter.gated, [])

        importlib.reload(runtime)
        adapter = _Adapter(replies=[reply], unheard={"U4"})
        adapter._bot_user_id, adapter._team_bot_user_ids = None, {}
        self._incident(adapter)
        self._drops(adapter)
        self.assertEqual(adapter.gated, [])

    def test_a_reply_typed_before_the_options_appeared_does_not_drop_the_click(self):
        # The alert is posted at 222 and edited into its options at 230.
        adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": "apply Option B", "ts": "225.000"}])
        self._incident(adapter, edited="230.000")
        self._runs(adapter)
        self.assertEqual(adapter.log[0][1]["oldest"], "230.000")

        importlib.reload(runtime)
        adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": "apply Option B", "ts": "231.000"}])
        self._incident(adapter, edited="230.000")
        self._drops(adapter)

    def test_only_the_call_to_actions_forms_drop_the_click(self):
        drops = (
            "apply", "apply.", "Apply!", "apply B", "apply Option B",
            "yes, apply B", "please apply B", "ok apply", "@kage apply B", "<@U0BOT> <@U0BOT2> apply B",
            "*apply* B", "'apply'", "`apply Option A`", "&gt; apply B", "> apply B", ":white_check_mark: apply B",
            "\u2705 apply B",
        )
        runs = (
            "Apply the label later?", "apply nothing", "apply? which one", "Apply Option B - wait, not yet",
            "apply-now", "reapply B", "applying B now", "should we apply B?", "apply a fix",
        )
        for text, check in [*((t, self._drops) for t in drops), *((t, self._runs) for t in runs)]:
            with self.subTest(text=text):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                self._incident(adapter)
                check(adapter)

    def _options_incident(self, adapter, *replies, recommended=None, user=None, text=None):
        """An alert with one option button per entry of ``replies``, the last one clicked by ``user``.

        Each entry names an option as "<its reply>: <its title>". The button shows the title and
        carries the reply alone, and the message's text offers each title whole, as
        ``slack_ux_incident`` draws and writes them. ``text`` replaces that text.
        """
        forms = [runtime.BUTTON_FORM.fullmatch(reply) for reply in replies]
        choices = [
            incident._option_choice(form.group(1), form.group(2), i == recommended)
            if form.group(1) else (form.group(2), incident.SINGLE_REPLY, i == recommended)
            for i, form in enumerate(forms)
        ]
        triage = {
            "headline": "Pod OOMKilled", "links": [], "fold_title": "Options", "choices": choices,
            "titles": [incident._own_title(form.group(2)) for form in forms],
        }
        body, action = _alert_choice(len(replies) - 1, "")
        if user is not None:
            body["user"] = user
        body["message"]["text"] = incident.fallback_text(triage) if text is None else text
        body["message"]["blocks"] = incident.blocks_triage(triage, [])
        clicked = body["message"]["blocks"][1]["elements"][len(replies) - 1]
        action["text"], action["value"] = clicked["text"], clicked["value"]
        self._answer(adapter, body, action)

    def test_a_colon_counts_only_before_that_options_own_text(self):
        options = ("apply Option A: Raise the limit", "apply Option B: Restore the secret")
        long_title = "Roll back checkout-gateway to the last revision that served without OOMKills in prod"
        quoted = ("apply Option A: Don't restart it", f"apply Option B: {long_title}", "apply Option C: Scale & wait")
        single = ("apply: Roll back checkout-gateway",)
        cases = [
            (options, self._drops, (
                "apply Option B: Restore the secret", "apply b: restore  the *secret*.", "<@U0BOT> apply A: Raise the limit",
            )),
            (options, self._runs, (
                "apply: no wait", "apply B: actually no, hold off", "apply A: Restore the secret",
                "apply: Restore the secret", "apply Option B:", "apply Option B: Restore the secret, then wait",
            )),
            (single, self._drops, ("apply: roll back checkout-gateway",)),
            (single, self._runs, ("apply: no wait", "apply A: Roll back checkout-gateway")),
            # The text after the colon is matched as typed: an apostrophe, a title as the button
            # clips it, and an ampersand as Slack sends it.
            (quoted, self._drops, (
                "apply A: Don't restart it", f"apply B: {presenter._clip(long_title, presenter.BUTTON_TEXT_MAX)}",
                "apply C: Scale &amp; wait",
            )),
            # The alert's text offers the title whole, and the button shows a stem of it: the whole
            # title is that option's too.
            (quoted, self._drops, (f"apply B: {long_title}", f"apply Option B: {long_title}.")),
            # Less than the stem, the title under another letter, and the start of a title no button clips.
            (quoted, self._runs, (
                f"apply B: {long_title[:40]}", f"apply C: {long_title}", "apply A: Don't restart it now",
            )),
        ]
        for labels, check, texts in cases:
            for text in texts:
                with self.subTest(labels=labels, text=text):
                    importlib.reload(runtime)
                    adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                    self._options_incident(adapter, *labels)
                    check(adapter)

    def test_other_words_after_a_clipped_title_do_not_drop_the_click(self):
        title = "Roll back checkout-gateway to the last revision that served without OOMKills in prod"
        lettered = ("apply Option A: Raise the limit", f"apply Option B: {title}")
        # The labels of the alert, the recommended option, and how a reply names the clipped option.
        forms = ((lettered, None, "apply B"), (lettered, 1, "apply Option B"), ((f"apply: {title}",), None, "apply"))
        for labels, recommended, reply in forms:
            # The recommended button clips the title shorter, to keep room for its suffix.
            room = presenter.BUTTON_TEXT_MAX - (len(incident.RECOMMENDED_SUFFIX) if recommended else 0)
            shown = presenter._clip(title, room)
            stem = shown.removesuffix("…")
            self.assertLess(len(stem), len(title))
            cases = (
                # The title to its end, whole or as the button shows it, with the ellipsis or without.
                (self._drops, f"{reply}: {title}"),
                (self._drops, f"{reply}: {title.lower()}."),
                (self._drops, f"{reply}: {shown}"),
                (self._drops, f"{reply}: {stem}"),
                # Other words after the whole title, and after the shown part of it.
                (self._runs, f"{reply}: {title}, then wait for the canary"),
                (self._runs, f"{reply}: {title} - wait, not yet"),
                (self._runs, f"{reply}: {stem} but not in prod"),
                (self._runs, f"{reply}: {shown} but not in prod"),
                # More than the button shows and less than the whole title.
                (self._runs, f"{reply}: {title.rsplit(' ', 1)[0]}"),
            )
            for check, text in cases:
                with self.subTest(recommended=recommended, text=text):
                    importlib.reload(runtime)
                    adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                    self._options_incident(adapter, *labels, recommended=recommended)
                    check(adapter)

    def test_a_clipped_title_counts_whole_only_as_the_alerts_text_offers_it(self):
        title = "Roll back checkout-gateway to the last revision that served without OOMKills in prod"
        shown = presenter._clip(title, presenter.BUTTON_TEXT_MAX)
        labels = ("apply Option A: Raise the limit", f"apply Option B: {title}")
        lead, sep = presenter.CHOICES_LEAD, presenter.CHOICE_SEPARATOR
        offers = f"{lead}apply Option A: Raise the limit{sep}apply Option B: {title}"
        texts = (
            # No line of offers.
            "*Pod OOMKilled*",
            # The offer of another letter, and an offer of B that does not start as the button does.
            f"*Pod OOMKilled*\n{lead}apply Option A: Raise the limit",
            f"*Pod OOMKilled*\n{lead}apply Option A: {title}{sep}apply Option B: Restore the secret",
            # The same line where the alert builder does not write it: under the first paragraph,
            # which is the report, and before the last line of the first paragraph.
            f"*Pod OOMKilled*\n\n{offers}",
            f"{offers}\n*Pod OOMKilled*",
        )
        for alert_text in texts:
            for check, typed in (
                (self._runs, f"apply B: {title}"),
                (self._runs, "apply B: Restore the secret"),
                (self._drops, f"apply B: {shown}"),
                (self._drops, f"apply B: {shown.removesuffix('…')}"),
            ):
                with self.subTest(alert_text=alert_text, typed=typed):
                    importlib.reload(runtime)
                    adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": typed, "ts": "223.000"}])
                    self._options_incident(adapter, *labels, text=alert_text)
                    check(adapter)

    def test_a_button_that_shows_its_whole_title_takes_no_other_title_from_the_alerts_text(self):
        labels = ("apply Option A: Raise the limit", "apply Option B: Restore the secret")
        lead, sep = presenter.CHOICES_LEAD, presenter.CHOICE_SEPARATOR
        alert_text = f"*Pod OOMKilled*\n{lead}apply Option A: Raise the limit{sep}apply Option B: Restore the secret and wait"
        for check, typed in ((self._drops, "apply B: Restore the secret"), (self._runs, "apply B: Restore the secret and wait")):
            with self.subTest(typed=typed):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": typed, "ts": "223.000"}])
                self._options_incident(adapter, *labels, text=alert_text)
                check(adapter)

    def test_a_clipped_title_with_a_link_counts_whole_as_slack_sends_it(self):
        # Slack sends a url as <url>, in the alert's text and in a typed reply.
        title = "Open https://grafana.example.com/d/abc and compare the memory of checkout-gateway with last week"
        linked = title.replace("https://grafana.example.com/d/abc", "<https://grafana.example.com/d/abc>")
        self.assertTrue(presenter._clip(title, presenter.BUTTON_TEXT_MAX).endswith("…"))
        labels = ("apply Option A: Raise the limit", f"apply Option B: {title}")
        lead, sep = presenter.CHOICES_LEAD, presenter.CHOICE_SEPARATOR
        alert_text = f"*Pod OOMKilled*\n{lead}apply Option A: Raise the limit{sep}apply Option B: {linked}\n\nreport"
        for check, typed in (
            (self._drops, f"apply B: {linked}"),
            (self._drops, f"apply B: {title}"),
            (self._runs, f"apply B: {linked} and then the limits"),
        ):
            with self.subTest(typed=typed):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": typed, "ts": "223.000"}])
                self._options_incident(adapter, *labels, text=alert_text)
                check(adapter)

    def test_the_offers_of_an_alerts_text_are_read_by_letter(self):
        lead, sep = presenter.CHOICES_LEAD, presenter.CHOICE_SEPARATOR
        cases = (
            ("", {}),
            ("*Pod OOMKilled*\nno offers here", {}),
            (f"*Pod OOMKilled*\n{lead}apply: Roll back checkout-gateway", {"": "Roll back checkout-gateway"}),
            (
                f"*Pod OOMKilled*\n{lead}apply Option A: Raise the limit{sep}apply Option B: Restore the secret\n\nreport",
                {"A": "Raise the limit", "B": "Restore the secret"},
            ),
            # A separator in a title: the part after it is no offer, so it stays in that title.
            (
                f"{lead}apply Option A: Scale down{sep}then up{sep}apply Option B: apply: the fix",
                {"A": f"Scale down{sep}then up", "B": "apply: the fix"},
            ),
            # A link as Slack sends it is read as it was typed.
            (
                f"{lead}apply Option A: Open <https://grafana.example.com/d/x>{sep}"
                "apply Option B: Drain <http://checkout.example.com|checkout.example.com>",
                {"A": "Open https://grafana.example.com/d/x", "B": "Drain checkout.example.com"},
            ),
            # Only the last line of the first paragraph is the line of offers: the same words in
            # another line of it, or under it in the report, are not.
            (f"{lead}apply Option A: Raise the limit\n*Pod OOMKilled*", {}),
            (f"*Pod OOMKilled*\n\n{lead}apply Option A: Raise the limit", {}),
            (f"*Pod OOMKilled*\n{lead}apply Option A: Raise the limit\n\n{lead}apply Option A: Drop the limit", {"A": "Raise the limit"}),
        )
        for text, titles in cases:
            with self.subTest(text=text):
                self.assertEqual(runtime._offered_titles(text), titles)

    def test_a_title_clipped_after_a_sentence_end_counts_whole_too(self):
        # The clip cuts at a space. After a "." or "!" the button shows that mark before the
        # ellipsis, and the whole title that the alert's text offers still starts as the button does.
        for end in ".!":
            title = (
                f"Roll back payments-api to the release of 14:02 and wait for the rollout{end} "
                "Recreate payments-db-creds from the GitOps repo"
            )
            shown = presenter._clip(title, presenter.BUTTON_TEXT_MAX)
            self.assertTrue(shown.endswith(f"rollout{end}…"), shown)
            labels = ("apply Option A: Raise the limit", f"apply Option B: {title}")
            cases = (
                (self._drops, f"apply B: {title}"),
                (self._drops, f"apply Option B: {shown}"),
                (self._drops, f"apply B: {shown.removesuffix('…')}"),
                (self._runs, f"apply A: {title}"),
                (self._runs, f"apply B: {title[:40]}"),
            )
            for check, text in cases:
                with self.subTest(end=end, text=text):
                    importlib.reload(runtime)
                    adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                    self._options_incident(adapter, *labels)
                    check(adapter)

    def test_a_bare_apply_counts_only_for_a_letter_the_alert_offers(self):
        options = ("apply Option A: Raise the limit", "apply Option B: Restore the secret")
        single = ("apply: Roll back checkout-gateway",)
        reads_like_a_reply = ("apply Option A: Raise the limit", "apply Option B: apply: the fix")
        cases = [
            (options, self._drops, ("apply B", "apply option a", "apply")),
            (options, self._runs, ("apply D", "apply Option C")),
            # A single fix has no letter to check a typed one against; the agent may apply it anyway.
            (single, self._drops, ("apply", "apply A")),
            # A title that itself reads like a reply is still that option's title, under its own letter.
            (reads_like_a_reply, self._drops, ("apply B", "apply Option B", "apply Option B: apply: the fix")),
            (reads_like_a_reply, self._runs, ("apply C", "apply: the fix", "apply A: apply: the fix")),
        ]
        for labels, check, texts in cases:
            for text in texts:
                with self.subTest(labels=labels, text=text):
                    importlib.reload(runtime)
                    adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                    self._options_incident(adapter, *labels)
                    check(adapter)

    def test_the_recommended_buttons_text_typed_with_its_suffix_counts(self):
        labels = ("apply Option A: Raise the limit", "apply Option B: Restore the secret")
        for text in (
            f"apply B: Restore the secret{incident.RECOMMENDED_SUFFIX}",
            f"apply Option B: Restore the secret{incident.RECOMMENDED_SUFFIX}",
        ):
            with self.subTest(text=text):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                self._options_incident(adapter, *labels, recommended=1)
                self._drops(adapter)

    def test_a_clipped_buttons_shown_text_counts_as_its_whole_text(self):
        title = (
            "Roll back checkout-gateway to the last revision that served without OOMKills in prod "
            "after the canary"
        )
        labels = ("apply Option A: Raise the limit", f"apply Option B: {title}")
        for recommended in (None, 1):
            # The button shows the title clipped, "(recommended)" after it on the recommended one.
            room = presenter.BUTTON_TEXT_MAX - (len(incident.RECOMMENDED_SUFFIX) if recommended else 0)
            shown = presenter._clip(title, room).removesuffix("…")
            cases = (
                (self._drops, f"apply Option B: {shown}…"),
                (self._drops, f"apply B: {shown.lower()}"),
                (self._runs, f"apply B: {shown.rsplit(' ', 1)[0]}"),
                (self._runs, f"apply A: {shown}"),
            ) + ((self._drops, f"apply B: {shown}…{incident.RECOMMENDED_SUFFIX}"),) * bool(recommended)
            for check, text in cases:
                with self.subTest(recommended=recommended, text=text):
                    importlib.reload(runtime)
                    adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                    self._options_incident(adapter, *labels, recommended=recommended)
                    check(adapter)

    def test_an_incident_click_sends_its_reply_and_shows_who_picked_what(self):
        for recommended in (None, 1):
            with self.subTest(recommended=recommended):
                importlib.reload(runtime)
                adapter = _Adapter()
                self._options_incident(
                    adapter, "apply Option A: Roll back to 14:02", "apply Option B: Restore the secret",
                    recommended=recommended,
                )
                update = next(entry[1] for entry in adapter.log if entry[0] == "chat_update")
                turn = next(entry[1] for entry in adapter.log if entry[0] == "message")
                self.assertEqual(update["blocks"][-1]["elements"][0]["text"], "✓ Jayanti: Restore the secret")
                # The turn names the option and holds no word of its title.
                self.assertEqual(turn["text"], "apply Option B")

    def test_an_incident_click_names_the_clicker_in_plain_text_and_never_by_id(self):
        handle = {"id": USER, "username": "jpatil", "name": "jpatil"}
        cases = (
            ("the display name", {}, (), None, "Jayanti"),
            ("users.info named nobody", {"names": {}}, (), handle, "jpatil"),
            ("users.info failed", {}, ("names",), handle, "jpatil"),
            ("no name anywhere", {"names": {}}, (), {"id": USER}, runtime.NAMELESS_CLICKER),
            ("a failed lookup and no handle", {}, ("names",), None, runtime.NAMELESS_CLICKER),
            ("a handle that is the id", {"names": {}}, (), {"id": USER, "name": USER}, runtime.NAMELESS_CLICKER),
            ("a name that is mrkdwn", {"names": {USER: "<!here> & *co*"}}, (), None, "&lt;!here&gt; &amp; *co*"),
        )
        for why, kwargs, broken, user, name in cases:
            with self.subTest(why):
                importlib.reload(runtime)
                adapter = _Adapter(broken=broken, **kwargs)
                self._options_incident(
                    adapter, "apply Option A: Roll back to 14:02", "apply Option B: Restore the secret", user=user,
                )
                update = next(entry[1] for entry in adapter.log if entry[0] == "chat_update")
                line = update["blocks"][-1]["elements"][0]["text"]
                self.assertEqual(line, f"✓ {name}: Restore the secret")
                self.assertNotIn(USER, json.dumps(update))
                self.assertEqual(adapter.named, [(USER, CHANNEL, TEAM)])

    def test_an_incident_click_on_a_clipped_title_sends_the_fixed_reply(self):
        title = "Restore the secret payments-db-creds from the GitOps repository and restart the rollout"
        adapter = _Adapter()
        self._options_incident(adapter, "apply Option A: Roll back", f"apply Option B: {title}", recommended=1)
        turn = next(entry[1] for entry in adapter.log if entry[0] == "message")
        self.assertEqual(turn["text"], "apply Option B")

    def test_a_single_fix_click_sends_apply_alone(self):
        adapter = _Adapter()
        self._options_incident(adapter, "apply: Roll back checkout-gateway", recommended=0)
        update = next(entry[1] for entry in adapter.log if entry[0] == "chat_update")
        turn = next(entry[1] for entry in adapter.log if entry[0] == "message")
        self.assertEqual(update["blocks"][-1]["elements"][0]["text"], "✓ Jayanti: Roll back checkout-gateway")
        self.assertEqual(turn["text"], "apply")

    def test_a_button_drawn_with_its_title_in_the_value_sends_the_fixed_reply_by_its_letter(self):
        # An alert edited before the value named the option alone: the value carries a title
        # after the colon. No title reaches the turn, the value's or the one shown.
        cases = (
            ("apply Option B: Restore the secret", "Restore the secret (recommended)", "apply Option B"),
            ("apply Option B: Scale to zero", "Restore the secret (recommended)", "apply Option B"),
            ("apply Option B: Restore the secret", "apply Option B: Restore the…", "apply Option B"),
            ("apply Option B: Restore\nthe secret", "Restore the secret", "apply Option B"),
            ("apply: Roll back checkout-gateway", "Roll back checkout-gateway", "apply"),
        )
        for value, shown, sent in cases:
            with self.subTest(value=value, shown=shown):
                runtime._answered.clear()
                body, action = _alert_choice(1, shown, value)
                adapter = _Adapter()
                self._answer(adapter, body, action)
                turn = next(entry[1] for entry in adapter.log if entry[0] == "message")
                self.assertEqual(turn["text"], sent)

    def test_an_incident_turn_is_a_fixed_reply_or_nothing(self):
        for value, turn in (
            ("apply", "apply"),
            ("apply Option A", "apply Option A"),
            ("apply Option Z", "apply Option Z"),
            ("apply Option B: Restore the secret", "apply Option B"),
            ("apply: Roll back", "apply"),
            # Anything else names no option: another case, a second line, words after the
            # letter, a title alone, a command, and a value that is not text.
            ("Apply Option B", ""),
            ("apply option b", ""),
            ("apply Option BB", ""),
            ("apply Option B\nRestore the secret", ""),
            ("apply Option B and more", ""),
            ("apply Option B:", ""),
            ("apply:", ""),
            ("apply Option b", ""),
            ("Restore the secret", ""),
            ("Restore the secret — apply Option B", ""),
            ("/stop", ""),
            ("", ""),
            (None, ""),
            (7, ""),
        ):
            with self.subTest(value=value):
                self.assertEqual(runtime._incident_turn(value), turn)

    def test_an_incident_click_whose_value_names_no_option_runs_nothing(self):
        for value in ("Restore the secret", "Apply Option B", "apply Option B\nRestore the secret"):
            with self.subTest(value=value):
                runtime._answered.clear()
                body, action = _alert_choice(1, "Restore the secret", value)
                adapter = _Adapter()
                with self.assertLogs(runtime.logger, level="WARNING") as logs:
                    self._answer(adapter, body, action)
                # No thread read, no rewrite and no turn: the buttons stay, and a later click is not "a second".
                self.assertEqual(adapter.log, [])
                self.assertEqual(runtime._answered, {})
                self.assertTrue(any("names no option" in line for line in logs.output))

    def test_the_incident_turns_are_the_replies_the_alert_buttons_carry(self):
        self.assertEqual(runtime.INCIDENT_OPTION_TURN, incident.OPTION_REPLY)
        self.assertEqual(runtime.INCIDENT_SINGLE_TURN, incident.SINGLE_REPLY)

    def test_a_typed_apply_as_a_button_from_before_titles_showed_it_drops_the_click(self):
        # An alert posted before buttons showed titles: its button shows the reply, clipped.
        title = "Restore the secret payments-db-creds from the GitOps repository"
        reply = f"apply Option B: {title}"
        shown = presenter._clip(reply, presenter.BUTTON_TEXT_MAX)
        typed_title = shown.removeprefix("apply Option B: ")
        for typed, check in (
            (f"apply B: {typed_title}", self._drops),
            (f"apply B: {typed_title.removesuffix('…')}", self._drops),
            ("apply B: Restore the secret", self._runs),
            # The value of such a button holds the whole title. Other words after the title, or
            # after the part that the button shows, are another reply.
            (f"apply B: {title}", self._drops),
            (f"apply B: {title} and then wait", self._runs),
            (f"apply B: {typed_title.removesuffix('…')} but not yet", self._runs),
        ):
            with self.subTest(typed=typed):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": typed, "ts": "223.000"}])
                body, action = _alert_choice(1, shown, reply)
                button = body["message"]["blocks"][1]["elements"][2]
                button.update(
                    action_id=action["action_id"], value=reply, text={"type": "plain_text", "text": shown, "emoji": True},
                )
                self._answer(adapter, body, action)
                check(adapter)

    def test_an_incident_click_offers_the_title_as_the_threads_ask(self):
        adapter = _Adapter()
        with mock.patch.object(runtime, "_offer_title", wraps=runtime._offer_title) as title:
            self._options_incident(
                adapter, "apply Option A: Roll back to 14:02", "apply Option B: Restore the secret", recommended=1,
            )
        self.assertEqual(title.call_args.args[-1], "Restore the secret")

    def test_an_incident_echo_names_the_title(self):
        adapter = _Adapter(fail=("chat_update",))
        self._options_incident(
            adapter, "apply Option A: Roll back to 14:02", "apply Option B: Restore the secret", recommended=1,
        )
        echo = next(entry[1] for entry in adapter.log if entry[0] == "chat_postMessage")
        self.assertEqual(echo["text"], "✓ Jayanti: Restore the secret")

    def test_a_colon_form_with_a_hostname_slack_linked_still_counts(self):
        # Slack sends a typed hostname as <http://host|host>, and a typed url as <url>.
        labels = (
            "apply Option A: Drain checkout.example.com", "apply Option B: Open https://grafana.example.com/d/x",
            "apply Option C: Ping @U0BOT", "apply Option D: Drain\ncheckout",
        )
        cases = (
            (self._drops, "apply A: Drain <http://checkout.example.com|checkout.example.com>"),
            (self._drops, "apply B: Open <https://grafana.example.com/d/x>"),
            (self._runs, "apply A: Drain <http://checkout.example.com|other.example.com>"),
            # Only a link is unwrapped: a mention names someone, not the option's text.
            (self._runs, "apply C: Ping <@U0BOT>"),
            (self._drops, "apply D: Drain checkout"),
        )
        for check, text in cases:
            with self.subTest(text=text):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                self._options_incident(adapter, *labels)
                check(adapter)

    def test_a_reply_of_unclosed_links_stays_linear(self):
        # Each "<http://" scanned to the end of the text for a ">" that never comes.
        options = frozenset({("A", "drain checkout.example.com")})
        for run in ("<http://", "<http://a|", "<http://a|" + "|" * 20):
            text = "apply A: " + run * (SLACK_TEXT_LIMIT // len(run))
            with self.subTest(run=run[:12]):
                start = time.monotonic()
                self.assertFalse(runtime._typed_apply(text, options))
                self.assertLess(time.monotonic() - start, FAST_SECONDS)

    def test_a_colon_on_a_message_without_the_option_buttons_does_not_drop_the_click(self):
        adapter = _Adapter(replies=[
            {"type": "message", "user": "U2", "text": "apply option b: Restore the secret", "ts": "223.000"},
        ])
        body, action = _alert_choice(1, "Apply Option B")
        # A button in that form that is not an incident option is not one to type.
        body["message"]["blocks"][1]["elements"][2]["value"] = "apply Option B: Restore the secret"
        self._answer(adapter, body, action)
        self._runs(adapter)

    def test_a_courtesy_after_the_option_still_counts_and_nothing_else_does(self):
        drops = (
            "apply B please", "apply Option B, thanks", "Apply B thank you!", "apply, please", "apply B ty",
            "apply B. Thanks.",
        )
        runs = (
            "Apply B now", "apply B please?", "apply B :+1:", "apply B please wait", "apply B thanks but not yet",
            "apply B: please",
        )
        for text, check in [*((t, self._drops) for t in drops), *((t, self._runs) for t in runs)]:
            with self.subTest(text=text):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                self._incident(adapter)
                check(adapter)

    def test_a_struck_through_apply_does_not_drop_the_click(self):
        # The last four are tildes Slack shows as typed, each held by one of the strike's four edge tests.
        for text, check in (("~apply B~", self._runs), ("~apply A~ apply B", self._drops), ("~no~ apply B", self._drops),
                            ("~no~ apply B ~now~", self._drops), ("~no\n~ apply B", self._runs),
                            ("~no~apply B", self._runs), ("apply B~no~", self._runs), ("apply B ~ no~", self._runs),
                            ("apply B ~no ~", self._runs)):
            with self.subTest(text=text):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                self._incident(adapter)
                check(adapter)

    def test_a_colon_form_asked_as_a_question_does_not_drop_the_click(self):
        for text in ("Apply B: Restore the secret?", "apply B: will it restart the pods?"):
            with self.subTest(text=text):
                importlib.reload(runtime)
                adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": text, "ts": "223.000"}])
                self._options_incident(adapter, "apply Option A: Raise the limit", "apply Option B: Restore the secret")
                self._runs(adapter)

    def test_a_typed_apply_also_sent_to_the_channel_drops_the_click(self):
        adapter = _Adapter(replies=[
            {"type": "message", "subtype": "thread_broadcast", "user": "U2", "text": "apply B", "ts": "223.000"},
        ])
        self._incident(adapter)
        self._drops(adapter)

    def test_a_typed_apply_the_gateway_takes_as_a_turn_drops_the_click(self):
        cases = {
            "with a file": {"subtype": "file_share", "client_msg_id": "m1"},
            "as a /me": {"subtype": "me_message"},
            "from a person posting through an app": {"app_id": "A1"},
        }
        for name, fields in cases.items():
            with self.subTest(name):
                importlib.reload(runtime)
                reply = {"type": "message", "user": "U2", "text": "apply B", "ts": "223.000", **fields}
                adapter = _Adapter(replies=[reply], api_human_users={"U2"})
                self._incident(adapter)
                self._drops(adapter)

    def test_a_tilde_inside_an_options_text_is_not_a_strike(self):
        adapter = _Adapter(replies=[
            {"type": "message", "user": "U2", "text": "apply Option C: Scale to ~3 to ~5 replicas", "ts": "223.000"},
        ])
        self._options_incident(adapter, "apply Option A: Restart the pod", "apply Option C: Scale to ~3 to ~5 replicas")
        self._drops(adapter)

    def test_a_failed_thread_read_runs_the_click_as_before(self):
        adapter = _Adapter(fail=("conversations_replies",))
        with self.assertLogs(runtime.logger, level="WARNING") as logs:
            self._incident(adapter)
        self.assertEqual([entry[0] for entry in adapter.log], ["chat_update", "message"])
        self.assertTrue(any("could not check the thread" in line for line in logs.output))

    def test_a_check_that_raises_after_a_typed_apply_matched_counts_the_reply(self):
        # Running the click as well would apply both the typed option and the clicked one.
        for broken in ("authorized", "patterns", "gate"):
            with self.subTest(broken=broken):
                importlib.reload(runtime)
                adapter = _Adapter(
                    replies=[{"type": "message", "user": "U2", "text": "apply B", "ts": "223.000"}], broken={broken},
                )
                with self.assertLogs(runtime.logger, level="WARNING") as logs:
                    self._incident(adapter)
                self._drops(adapter)
                self.assertTrue(any("could not check the thread" in line for line in logs.output))

    def test_a_bot_test_that_raises_after_a_typed_apply_does_not_count_the_reply(self):
        # The adapter makes that test first, so it raised there too and took no turn.
        adapter = _Adapter(
            replies=[{"type": "message", "user": "U2", "text": "apply B", "ts": "223.000"}], broken={"bot"},
        )
        with self.assertLogs(runtime.logger, level="WARNING") as logs:
            self._incident(adapter)
        self._runs(adapter)
        self.assertTrue(any("not counting it" in line for line in logs.output))

    def test_a_check_that_raises_on_a_reply_that_is_no_apply_runs_the_click(self):
        for broken in ("bot", "authorized", "patterns", "gate"):
            with self.subTest(broken=broken):
                importlib.reload(runtime)
                adapter = _Adapter(
                    replies=[{"type": "message", "user": "U2", "text": "what does B do?", "ts": "223.000"}],
                    broken={broken},
                )
                self._incident(adapter)
                self._runs(adapter)

    def test_the_answered_alert_keeps_its_report_for_the_clicks_own_turn(self):
        report = "*Pod OOMKilled*\nOption A: raise the limit\nOption B: roll back checkout-gateway"
        adapter = _Adapter()
        seen = []

        async def turn(event, payload=None):
            seen.append([entry[1]["text"] for entry in adapter.log if entry[0] == "chat_update"])

        adapter._handle_slack_message = turn
        body, action = _alert_choice(1, "Apply Option B")
        body["message"]["text"] = report
        self._answer(adapter, body, action)
        self.assertEqual(seen, [[f"✓ Jayanti: Apply Option B\n\n{report}"]])

    def test_the_answered_alert_drops_its_reply_with_line_and_keeps_the_rest(self):
        triage = {
            "headline": "Pod OOMKilled",
            "links": [("Cloud Logs", "https://console.cloud.google.com/logs")],
            "choices": [("Apply Option A", "raise", False), ("Apply Option B", "roll back", False)],
            "titles": ["Raise the limit", "Roll back"],
        }
        # The report's own line that reads like the call to action stays: only the fallback's goes.
        report = f"Option A: raise the limit\n{presenter.CHOICES_LEAD}apply Option A or apply Option B"
        alert = incident.message_text(triage, report)
        self.assertEqual(alert.count(presenter.CHOICES_LEAD), 2)
        head = incident.fallback_text(triage).rsplit("\n", 1)[0]
        for note, check in (("✓ Jayanti: Apply Option B", ()), (runtime.ANSWERED_IN_THREAD, ("typed",))):
            with self.subTest(note=note):
                importlib.reload(runtime)
                replies = [{"type": "message", "user": "U2", "text": "apply B", "ts": "223.000"}] if check else []
                adapter = _Adapter(replies=replies)
                body, action = _alert_choice(1, "Apply Option B")
                body["message"]["text"] = alert
                self._answer(adapter, body, action)
                text = next(entry[1]["text"] for entry in adapter.log if entry[0] == "chat_update")
                self.assertEqual(text, f"{note}\n\n{head}\n\n{report}")

    def test_a_reply_with_line_alone_leaves_the_note_and_the_report(self):
        body, action = _alert_choice(1, "Apply Option B")
        body["message"]["text"] = f"{presenter.CHOICES_LEAD}Apply Option A\n\nthe report"
        adapter = _Adapter()
        self._answer(adapter, body, action)
        update = next(entry[1] for entry in adapter.log if entry[0] == "chat_update")
        self.assertEqual(update["text"], "✓ Jayanti: Apply Option B\n\nthe report")

    def test_a_headline_quoting_the_reply_with_words_stays(self):
        headline = f"*{presenter.CHOICES_LEAD}nobody answered*"
        body, action = _alert_choice(1, "Apply Option B")
        body["message"]["text"] = f"{headline}\n{presenter.CHOICES_LEAD}Apply Option A\n\nthe report"
        adapter = _Adapter()
        self._answer(adapter, body, action)
        update = next(entry[1] for entry in adapter.log if entry[0] == "chat_update")
        self.assertEqual(update["text"], f"✓ Jayanti: Apply Option B\n\n{headline}\n\nthe report")

    def test_a_card_questions_reply_with_line_goes_after_a_detail_with_a_blank_line(self):
        body, action = _choice(1, "seeded-b", prefix="kage_needs")
        question = "*Which cluster?*\nI found it in two.\n\nBoth are healthy. Which one?"
        body["message"]["text"] = f"{question}\n{presenter.CHOICES_LEAD}seeded-a · seeded-b"
        adapter = _Adapter()
        self._answer(adapter, body, action)
        update = next(entry[1] for entry in adapter.log if entry[0] == "chat_update")
        self.assertEqual(update["text"], f"✓ Jayanti: seeded-b\n\n{question}")

    def test_a_card_questions_rewrite_keeps_the_line_naming_its_card(self):
        body, action = _choice(1, "seeded-b", prefix="kage_needs")
        question = "*Which cluster?*\nI found it in two.\n\nWhich one?\n(Question from card t_e0c1.)"
        body["message"]["text"] = f"{question}\n{presenter.CHOICES_LEAD}seeded-a · seeded-b"
        adapter = _Adapter()
        self._answer(adapter, body, action)
        update = next(entry[1] for entry in adapter.log if entry[0] == "chat_update")
        self.assertEqual(update["text"], f"✓ Jayanti: seeded-b\n\n{question}")

    def test_typed_apply_keeps_the_report_too(self):
        adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": "apply Option B", "ts": "223.000"}])
        body, action = _alert_choice(1, "Apply Option A")
        body["message"]["text"] = "the report"
        self._answer(adapter, body, action)
        self.assertEqual(adapter.log[-1][1]["text"], f"{runtime.ANSWERED_IN_THREAD}\n\nthe report")

    def test_answered_text_is_clipped_to_slacks_limit_and_keeps_the_note(self):
        adapter = _Adapter()
        body, action = _choice()
        body["message"]["text"] = "word " * runtime.SLACK_TEXT_MAX
        self._answer(adapter, body, action)
        text = adapter.log[0][1]["text"]
        self.assertLessEqual(len(text), runtime.SLACK_TEXT_MAX)
        self.assertTrue(text.startswith("✓ Jayanti: Leave it\n\nword word"))
        self.assertTrue(text.endswith(presenter.ELLIPSIS))

    def test_a_message_with_no_text_is_answered_with_the_note_alone(self):
        adapter = _Adapter()
        body, action = _choice()
        del body["message"]["text"]
        self._answer(adapter, body, action)
        self.assertEqual(adapter.log[0][1]["text"], "✓ Jayanti: Leave it")

    def test_two_clicks_during_the_thread_read_run_one_turn(self):
        adapter = _Adapter()

        async def both():
            await asyncio.gather(
                runtime.answer(adapter, self._ack(adapter), *_alert_choice(1, "Apply Option B"),
                               runtime.CHOICE_KIND),
                runtime.answer(adapter, self._ack(adapter), *_alert_choice(0, "Apply Option A", "apply Option A"),
                               runtime.CHOICE_KIND),
            )

        _run(both())
        turns = [entry[1]["text"] for entry in adapter.log if entry[0] == "message"]
        # The first click's turn, and not the second one's.
        self.assertEqual(turns, ["apply Option B"])

    def test_a_click_on_a_card_question_does_not_read_the_thread(self):
        adapter = _Adapter(replies=[{"type": "message", "user": "U2", "text": "apply Option B", "ts": "223.000"}])
        self._answer(adapter, *_choice())
        self.assertEqual([entry[0] for entry in adapter.log], ["chat_update", "message"])

    def test_flag_off_is_disabled(self):
        with mock.patch.dict(os.environ, {"KAGE_SLACK_UX": "0"}):
            self.assertFalse(runtime.enabled())


class AnsweredBlocksTest(unittest.TestCase):
    def test_non_action_blocks_are_kept_in_order(self):
        blocks = _message()["blocks"]
        out = runtime.answered_blocks(blocks, lambda i: bool(re.search(r"\.choice\.", i)), "note")
        self.assertEqual(out[0], blocks[0])
        self.assertEqual(out[-1], {"type": "context", "elements": [{"type": "mrkdwn", "text": "note"}]})
        self.assertEqual(blocks[1]["elements"][1]["action_id"], "kage.choice.0")  # input untouched

    def test_the_waiting_line_goes_with_the_buttons(self):
        waiting = {"type": "context", "block_id": runtime._presenter.WAITING_BLOCK_ID, "elements": []}
        out = runtime.answered_blocks([*_message()["blocks"], waiting], runtime._answered_by, "note")
        self.assertNotIn(waiting, out)
        self.assertEqual(out[-1]["elements"][0]["text"], "note")

    def test_texts_and_block_count_are_clamped_to_slacks_caps_keeping_the_note(self):
        # Slack echoes ``&`` back as ``&amp;``, so a text sent at the cap returns past it.
        long_text = "&amp; " * runtime.SECTION_TEXT_MAX
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": long_text}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": long_text}, {"type": "image", "image_url": "u"}]},
        ] + [{"type": "divider"}] * (runtime.MESSAGE_BLOCKS_MAX + 5)
        out = runtime.answered_blocks(blocks, lambda i: False, "note")
        self.assertEqual(len(out), runtime.MESSAGE_BLOCKS_MAX)
        self.assertEqual(out[-1], {"type": "context", "elements": [{"type": "mrkdwn", "text": "note"}]})
        self.assertLessEqual(len(out[0]["text"]["text"]), runtime.SECTION_TEXT_MAX)
        self.assertLessEqual(len(out[1]["elements"][0]["text"]), runtime.SECTION_TEXT_MAX)
        self.assertEqual(out[1]["elements"][1], {"type": "image", "image_url": "u"})
        self.assertEqual(len(blocks[0]["text"]["text"]), len(long_text))  # input untouched


if __name__ == "__main__":
    unittest.main()
