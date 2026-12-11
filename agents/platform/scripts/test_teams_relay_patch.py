import abc
import asyncio
import dataclasses
import enum
import itertools
import json
import os
import re
import sys
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

_TYPING_PRIMARY_CONVERSATION_ID = "conv-1"
_TYPING_SECONDARY_CONVERSATION_ID = "conv-2"
_TYPING_TO_THREAD_PATCH_TARGET = "teams_relay_patch.asyncio.to_thread"
_TYPING_TIMEOUT_ATTR = "TEAMS_TYPING_REQUEST_TIMEOUT_SECONDS"
_LOOP_DEFAULT_EXECUTOR_ATTR = "_default_executor"
_TYPING_WORKER_WAIT_SECONDS = 5.0
_TYPING_CANCEL_TIMEOUT_SECONDS = 0.01
_TYPING_SHORT_DEADLINE_SECONDS = 0.05
_TYPING_DEADLINE_EXPIRY_SLEEP_SECONDS = 0.01
_GUARD_TENANT = "tenant-home"
_GUARD_SERVICE_URL = "https://smba.trafficmanager.net/ca/"
_GUARD_CHANNEL = "19:abc@thread.tacv2"
_GUARD_GROUP_CHAT = "19:def@thread.v2"
_GUARD_USER = "29:1abc"
_GUARD_AAD = "aad-1abc"
_GUARD_TIMEOUT_ATTR = "TEAMS_SENDER_TENANT_TIMEOUT_SECONDS"
_GUARD_SHORT_TIMEOUT_SECONDS = 0.05
_GUARD_NOTICE_TIMEOUT_ATTR = "TEAMS_FOREIGN_NOTICE_TIMEOUT_SECONDS"
_GUARD_GATEWAY_SOURCE = Path(__file__).resolve().parents[3] / "a2a" / "gateway" / "teams_tenant.go"
_GUARD_GATEWAY_TEAMS_SOURCE = _GUARD_GATEWAY_SOURCE.with_name("teams.go")
# Each activity the guard tests build is a new one, with an id of its own: a
# repeated id is a repeat of the same activity, which the adapter drops.
_GUARD_ACTIVITY_IDS = itertools.count(1)


def _register_fake_modules():
    if "gateway.platform_registry" in sys.modules:
        return
    gateway = types.ModuleType("gateway")
    registry_mod = types.ModuleType("gateway.platform_registry")
    platforms_mod = types.ModuleType("gateway.platforms")
    base_mod = types.ModuleType("gateway.platforms.base")
    config_mod = types.ModuleType("gateway.config")

    class Platform(enum.Enum):
        LOCAL = "local"
        TELEGRAM = "telegram"
        DISCORD = "discord"
        SLACK = "slack"
        TEAMS = "teams"

        @classmethod
        def _missing_(cls, value):
            if isinstance(value, str):
                for member in cls:
                    if member.value == value:
                        return member
            return None

    @dataclasses.dataclass
    class PlatformConfig:
        enabled: bool = False
        token: str | None = None
        api_key: str | None = None
        home_channel: object = None
        typing_status_text: str | None = None
        extra: dict = dataclasses.field(default_factory=dict)

    class MessageType(enum.Enum):
        TEXT = "text"
        COMMAND = "command"

    @dataclasses.dataclass
    class SendResult:
        success: bool
        message_id: str | None = None
        raw_response: object = None
        error: str | None = None

    @dataclasses.dataclass
    class MessageEvent:
        text: str
        message_type: MessageType = MessageType.TEXT
        source: object = None
        raw_message: object = None
        message_id: str | None = None
        media_urls: list = dataclasses.field(default_factory=list)
        media_types: list = dataclasses.field(default_factory=list)
        reply_to_id: str | None = None
        reply_to_text: str | None = None
        timestamp: object = None

    class BasePlatformAdapter(abc.ABC):
        """The abstract set and call signatures of the upstream base, so an
        adapter that cannot be instantiated there cannot be instantiated here."""

        def __init__(self, config: PlatformConfig, platform: Platform):
            if not isinstance(platform, Platform) or not hasattr(platform, "value"):
                raise TypeError(f"Expected Platform enum with .value, got {platform!r}")
            self.config = config
            self.platform = platform
            self._message_handler = None
            self._running = False
            self._background_tasks = set()

        @abc.abstractmethod
        async def connect(self, *, is_reconnect=False):
            ...

        @abc.abstractmethod
        async def disconnect(self):
            ...

        @abc.abstractmethod
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            ...

        @abc.abstractmethod
        async def get_chat_info(self, chat_id):
            ...

        splits_long_messages = False

        @staticmethod
        def truncate_message(content, max_length=4096, len_fn=None):
            _len = len_fn or len
            if _len(content) <= max_length:
                return [content]
            return [content[i : i + max_length] for i in range(0, len(content), max_length)]

        def set_message_handler(self, handler):
            self._message_handler = handler

        def build_source(
            self,
            chat_id: str,
            chat_name: str | None = None,
            chat_type: str = "dm",
            user_id: str | None = None,
            user_name: str | None = None,
            thread_id: str | None = None,
            chat_topic: str | None = None,
            user_id_alt: str | None = None,
            chat_id_alt: str | None = None,
        ):
            return {
                "platform": self.platform.value,
                "chat_id": chat_id,
                "chat_name": chat_name,
                "chat_type": chat_type,
                "user_id": user_id,
                "user_name": user_name,
                "thread_id": thread_id,
                "chat_topic": chat_topic,
                "user_id_alt": user_id_alt,
                "chat_id_alt": chat_id_alt,
            }

        async def handle_message(self, event: MessageEvent) -> None:
            if self._message_handler is not None:
                await self._message_handler(event)

    @dataclasses.dataclass
    class PlatformEntry:
        name: str
        label: str = ""
        adapter_factory: object = None
        check_fn: object = None
        is_connected: object = None
        standalone_sender_fn: object = None
        # The four fields install()'s fallback entry sets when the real
        # dataclass declares them; declared here so that branch runs.
        max_message_length: int = 0
        allowed_users_env: str = ""
        allow_all_env: str = ""
        cron_deliver_env_var: str = ""

    class PlatformRegistry:
        def __init__(self):
            self._entries = {}

        def create_adapter(self, name, *args, **kwargs):
            return None

        def register(self, entry, *, scope=None):
            del scope
            self._entries[entry.name] = entry

        def get(self, name):
            return self._entries.get(name)

    config_mod.Platform = Platform
    config_mod.PlatformConfig = PlatformConfig

    base_mod.BasePlatformAdapter = BasePlatformAdapter
    base_mod.MessageEvent = MessageEvent
    base_mod.MessageType = MessageType
    base_mod.SendResult = SendResult
    platforms_mod.base = base_mod

    registry_mod.PlatformEntry = PlatformEntry
    registry_mod.PlatformRegistry = PlatformRegistry
    registry_mod.platform_registry = PlatformRegistry()

    gateway.config = config_mod
    gateway.platforms = platforms_mod
    gateway.platform_registry = registry_mod

    sys.modules["gateway"] = gateway
    sys.modules["gateway.config"] = config_mod
    sys.modules["gateway.platforms"] = platforms_mod
    sys.modules["gateway.platforms.base"] = base_mod
    sys.modules["gateway.platform_registry"] = registry_mod


_register_fake_modules()

import teams_relay_patch
from teams_relay_patch import (
    extract_activity_tenant_id,
    format_teams_activity_payload,
    is_tenant_allowed,
    is_trusted_service_url,
    is_user_allowed,
    markdown_to_adaptive_card,
    parse_allowed_users,
)

_TEAMS_ENV_KEYS = (
    "TEAMS_RELAY_URL",
    "TEAMS_TENANT_ID",
    "TEAMS_ALLOWED_USERS",
    "TEAMS_ALLOW_ALL_USERS",
    "TEAMS_RELAY_BOOTSTRAP_WAIT_SECONDS",
    "TEAMS_DEFAULT_SERVICE_URL",
)


class TestTeamsRelayPatch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self._saved_env = {key: os.environ.get(key) for key in _TEAMS_ENV_KEYS}
        for key in _TEAMS_ENV_KEYS:
            os.environ.pop(key, None)
        os.environ["TEAMS_RELAY_URL"] = "http://127.0.0.1:8642"

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        super().tearDown()

    def test_parse_allowed_users(self):
        raw = "user1@example.com, USER2@example.com , 1234-abcd-5678 "
        parsed = parse_allowed_users(raw)
        self.assertEqual(
            parsed,
            {"user1@example.com", "user2@example.com", "1234-abcd-5678"},
        )
        self.assertEqual(parse_allowed_users(""), set())

    def test_is_user_allowed_matches_id_aad_and_upn_but_never_display_name(self):
        allowed = {"user1@example.com", "aad-obj-id-123", "29:teams-id-99"}
        # Matches Teams ID
        self.assertTrue(
            is_user_allowed("29:teams-id-99", "Random Name", None, allowed)
        )
        # Matches Entra Object ID (aadObjectId)
        self.assertTrue(
            is_user_allowed(
                "29:other",
                "Random Name",
                None,
                allowed,
                sender_aad_id="AAD-OBJ-ID-123",
            )
        )
        # Matches UPN / email
        self.assertTrue(
            is_user_allowed("29:other", "Random Name", "User1@Example.com", allowed)
        )
        # Display name matching an allowlisted UPN or AAD ID MUST be rejected!
        self.assertFalse(
            is_user_allowed(
                "29:attacker",
                "user1@example.com",
                "attacker@evil.example",
                allowed,
                sender_aad_id="aad-attacker-999",
            )
        )
        self.assertFalse(
            is_user_allowed(
                "29:attacker",
                "aad-obj-id-123",
                None,
                allowed,
            )
        )
        # allow_all mode
        self.assertTrue(
            is_user_allowed(
                "unauthorized-id", "User Two", "user2@example.com", allowed, allow_all=True
            )
        )

    def test_is_tenant_allowed_and_extraction(self):
        self.assertTrue(is_tenant_allowed("tenant-abc-123", "tenant-abc-123"))
        self.assertTrue(is_tenant_allowed("TENANT-ABC-123", "tenant-abc-123"))
        self.assertFalse(is_tenant_allowed("tenant-xyz-999", "tenant-abc-123"))
        self.assertFalse(is_tenant_allowed(None, "tenant-abc-123"))
        self.assertTrue(is_tenant_allowed("any-tenant", None))
        self.assertTrue(is_tenant_allowed(None, None))

        # Prefers channelData.tenant.id, falls back to conversation.tenantId, ignores top-level tenantId
        self.assertEqual(
            extract_activity_tenant_id(
                {"channelData": {"tenant": {"id": "t-channel"}}, "conversation": {"tenantId": "t-conv"}}
            ),
            "t-channel",
        )
        self.assertEqual(
            extract_activity_tenant_id(
                {"conversation": {"id": "c1", "tenantId": "t-conv"}}
            ),
            "t-conv",
        )
        self.assertIsNone(
            extract_activity_tenant_id({"tenantId": "top-level-ignored"})
        )

    def test_is_trusted_service_url(self):
        self.assertTrue(is_trusted_service_url("https://smba.trafficmanager.net/teams/"))
        self.assertTrue(is_trusted_service_url("https://api.botframework.com/"))
        self.assertTrue(is_trusted_service_url("https://us.api.botframework.com/"))
        self.assertFalse(is_trusted_service_url("https://attacker.trafficmanager.net/"))
        self.assertFalse(is_trusted_service_url("http://smba.trafficmanager.net/teams/"))
        self.assertFalse(is_trusted_service_url("https://evil.example.com/"))
        # Query strings and fragments (including bare ? and #) must be rejected
        self.assertFalse(is_trusted_service_url("https://smba.trafficmanager.net/teams?"))
        self.assertFalse(is_trusted_service_url("https://smba.trafficmanager.net/teams#"))
        self.assertFalse(is_trusted_service_url("https://smba.trafficmanager.net/teams?x=1"))
        self.assertFalse(is_trusted_service_url("https://smba.trafficmanager.net/teams#frag"))
        # An IP literal is not a name under botframework.com.
        for url in (
            "https://[::1%25.botframework.com]/",
            "https://[fe80::1%25x.botframework.com]:8443/teams/",
            "https://[v1.botframework.com]/",
            "https://[::1]/",
            "https://amer%25.botframework.com/",
        ):
            with self.subTest(url=url):
                self.assertFalse(is_trusted_service_url(url))

    def test_markdown_to_adaptive_card(self):
        text = (
            "# Fleet Audit Report\n\n"
            "- Finding 1: cgroup pressure\n"
            "- Finding 2: missing tag\n\n"
            "```json\n{\"ok\": true}\n```\n\n"
            "#1040 is not a heading\n"
            "#!/bin/bash\n\n"
            "Summary complete."
        )
        card = markdown_to_adaptive_card(text, title="Audit Results")
        # Full width: Teams otherwise draws the card in a narrow column.
        self.assertEqual(card["msteams"], {"width": "Full"})
        self.assertEqual(card["type"], "AdaptiveCard")
        self.assertEqual(card["version"], "1.5")
        body = card["body"]
        self.assertTrue(len(body) >= 5)
        self.assertEqual(body[0]["type"], "TextBlock")
        self.assertEqual(body[0]["text"], "Audit Results")
        self.assertEqual(body[1]["text"], "Fleet Audit Report")
        self.assertEqual(body[1].get("weight"), "Bolder")
        # Non-heading # tokens (#1040, #!/bin/bash) retain their # and are not rendered as headings
        issue_blocks = [
            block for block in body if block.get("text") == "#1040 is not a heading"
        ]
        shebang_blocks = [
            block for block in body if block.get("text") == "#!/bin/bash"
        ]
        self.assertEqual(len(issue_blocks), 1)
        self.assertIsNone(issue_blocks[0].get("weight"))
        self.assertEqual(len(shebang_blocks), 1)
        self.assertIsNone(shebang_blocks[0].get("weight"))

    async def test_typing_and_replies_reuse_the_conversations_regional_url(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams", config={"extra": {}})
        adapter.allow_all_users = True
        adapter.set_handler(mock.AsyncMock())
        regional = "https://smba.trafficmanager.net/ca/759d68f0-0000-0000-0000-000000000000/"
        posted: list[dict] = []

        def fake_urlopen(req, timeout=None):
            posted.append(json.loads(req.data))
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b'{"response": {"id": "1"}}'
            return resp

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen):
            await adapter._process_activity(
                {
                    "type": "message",
                    "id": "act-regional",
                    "text": "hi",
                    "serviceUrl": regional,
                    "conversation": {"id": "a:conv-ca", "conversationType": "personal"},
                    "from": {"id": "29:u", "aadObjectId": "aad-u"},
                }
            )
            posted.clear()
            # Hermes' typing and reply calls carry thread metadata only.
            await adapter.send_typing("a:conv-ca", metadata={"thread_id": None})
            await adapter.send("a:conv-ca", "reply", metadata={"thread_id": None})
            await adapter.send("a:other", "reply", metadata=None)
        urls = [body["serviceUrl"] for body in posted if "serviceUrl" in body]
        self.assertEqual(urls[:2], [regional, regional])
        self.assertEqual(urls[2], teams_relay_patch.default_service_url())

    def test_strip_bot_mentions_drops_only_the_bots_own_mention(self):
        bot = "28:6736b7e8-31ec-41b1-816f-8abb333b26cb"
        activity = {
            "recipient": {"id": bot, "name": "kube-agents-dev-bot"},
            "entities": [
                {"type": "mention", "mentioned": {"id": bot, "name": "Kage"}, "text": "<at>Kage</at>"},
                {"type": "mention", "mentioned": {"id": "29:user", "name": "Ann"}, "text": "<at>Ann</at>"},
                {"type": "clientInfo", "locale": "en-US"},
            ],
        }
        self.assertEqual(
            teams_relay_patch.strip_bot_mentions("<at>Kage</at> hello <at>Ann</at>!", activity),
            "hello <at>Ann</at>!",
        )
        # No entities (a personal chat): the text is only trimmed, and keeps
        # its shape: a pasted manifest arrives with its line breaks.
        self.assertEqual(teams_relay_patch.strip_bot_mentions("  hi  ", {"recipient": {"id": bot}}), "hi")
        pasted = "apply this:\n```yaml\nkind: Pod\nmetadata:\n  name: x\n```"
        self.assertEqual(teams_relay_patch.strip_bot_mentions(pasted, {"recipient": {"id": bot}}), pasted)
        self.assertEqual(
            teams_relay_patch.strip_bot_mentions("<at>Kage</at> " + pasted, activity), pasted)
        # Fields of the wrong type read as absent; the message is not failed
        # (a failure nacks it and the broker redelivers the same activity).
        for bad in ({"recipient": "28:x"}, {"recipient": {"id": bot}, "entities": 7},
                    {"recipient": {"id": bot}, "entities": [{"type": "mention", "mentioned": "x", "text": "<at>Kage</at>"}]},
                    {"recipient": None, "entities": None}):
            self.assertEqual(teams_relay_patch.strip_bot_mentions("<at>Kage</at> hi", bad), "<at>Kage</at> hi")

    def test_split_table_row_keeps_empty_edge_cells(self):
        split = teams_relay_patch._split_table_row
        self.assertEqual(split("| a | b | c |"), ["a", "b", "c"])
        self.assertEqual(split("|| node-1 | Running |"), ["", "node-1", "Running"])
        self.assertEqual(split("| pod-a |||"), ["pod-a", "", ""])
        self.assertEqual(split("a | b"), ["a", "b"])

    def test_markdown_table_becomes_an_adaptive_card_table(self):
        text = (
            "Clusters:\n\n"
            "| Cluster Name | Location | Status |\n"
            "|---|---|---|\n"
            "| platform-agent-host | us-central1 | RUNNING |\n\n"
            "Done."
        )
        body = markdown_to_adaptive_card(text)["body"]
        tables = [block for block in body if block["type"] == "Table"]
        self.assertEqual(len(tables), 1)
        table = tables[0]
        self.assertTrue(table["firstRowAsHeader"])
        self.assertEqual(len(table["columns"]), 3)
        self.assertEqual(len(table["rows"]), 2)  # the --- separator is dropped
        header = table["rows"][0]["cells"][0]["items"][0]
        self.assertEqual(header["text"], "Cluster Name")
        self.assertEqual(header["weight"], "Bolder")
        self.assertEqual(
            table["rows"][1]["cells"][2]["items"][0]["text"], "RUNNING"
        )
        texts = [block.get("text") for block in body if block["type"] == "TextBlock"]
        self.assertEqual(texts, ["Clusters:", "Done."])
        # A pipe inside a code block is code, not a table.
        code_body = markdown_to_adaptive_card("```\n| a | b |\n```")["body"]
        self.assertEqual([b["type"] for b in code_body], ["TextBlock"])

    def test_a_table_opens_only_on_a_delimiter_row(self):
        # GitHub's rule: a header followed by a delimiter row. A lone line with
        # pipes is prose, and a delimiter row needs one dash per cell, not three.
        lone = markdown_to_adaptive_card("|x| + |y| = 1")["body"]
        self.assertEqual([b["type"] for b in lone], ["TextBlock"])
        self.assertEqual(lone[0]["text"], "|x| + |y| = 1")
        short = markdown_to_adaptive_card("| a | b |\n| - | :-: |\n| 1 | 2 |")["body"]
        self.assertEqual([b["type"] for b in short], ["Table"])
        rows = short[0]["rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["cells"][1]["items"][0]["text"], "2")
        # A header whose delimiter row has another cell count is not a table.
        off = markdown_to_adaptive_card("| a | b | c |\n|---|---|\n| 1 | 2 |")["body"]
        self.assertEqual([b["type"] for b in off], ["TextBlock"] * 3)

    def test_a_continuation_piece_of_a_split_table_is_still_a_table(self):
        # Hermes splits a long reply into pieces; pieces after the first open
        # on body rows with no header or delimiter row.
        body = markdown_to_adaptive_card("| 3 | 4 |\n| 5 | 6 | (2/3)")["body"]
        self.assertEqual([b["type"] for b in body], ["Table", "TextBlock"])
        self.assertEqual(len(body[0]["rows"]), 2)
        self.assertEqual(body[1]["text"], "(2/3)")
        body = markdown_to_adaptive_card("| c | Running |\n| d | Pending |\n\nTwo pods are pending.")["body"]
        self.assertEqual([b["type"] for b in body], ["Table", "TextBlock"])

    def test_a_list_item_or_heading_with_a_pipe_ends_the_table(self):
        body = markdown_to_adaptive_card("| a | b |\n|---|---|\n| 1 | 2 |\n- see `x | y`\n# Next | part")["body"]
        self.assertEqual([b["type"] for b in body], ["Table", "TextBlock", "TextBlock"])
        self.assertEqual(len(body[0]["columns"]), 2)
        self.assertEqual(body[1]["text"], "• see `x | y`")
        self.assertEqual(body[2]["text"], "Next | part")

    def test_split_marker_after_a_borderless_table_row_is_not_a_cell(self):
        body = markdown_to_adaptive_card("a | b\n---|---\n1 | 2 (2/3)")["body"]
        self.assertEqual([b["type"] for b in body], ["Table", "TextBlock"])
        self.assertEqual(body[0]["rows"][1]["cells"][1]["items"][0]["text"], "2")
        self.assertEqual(body[1]["text"], "(2/3)")

    def test_a_body_row_of_dashes_is_data(self):
        # GitHub's rule: only the line under the header is the delimiter; a
        # later all-dash row is an empty entry and stays.
        body = markdown_to_adaptive_card("| pod | restarts |\n|---|---|\n| a | 3 |\n| - | - |\n| --- | --- |")["body"]
        self.assertEqual([b["type"] for b in body], ["Table"])
        rows = body[0]["rows"]
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[2]["cells"][0]["items"][0]["text"], "-")
        self.assertEqual(rows[3]["cells"][1]["items"][0]["text"], "---")

    def test_an_issue_number_row_and_a_heading_are_told_apart(self):
        # "#1040 | open" is a row (no space after the #); "# Section | x" is a
        # heading and neither continues nor opens a table.
        body = markdown_to_adaptive_card("Issue | Status\n---|---\n#1040 | open\n#3055 | closed")["body"]
        self.assertEqual([b["type"] for b in body], ["Table"])
        self.assertEqual(len(body[0]["rows"]), 3)
        self.assertEqual(body[0]["rows"][1]["cells"][0]["items"][0]["text"], "#1040")
        body = markdown_to_adaptive_card("# Section | Overview\n---|---\n- item | a\n---|---\n| 1 | 2 |")["body"]
        self.assertEqual(body[0]["type"], "TextBlock")
        self.assertEqual(body[0]["size"], "Large")
        self.assertEqual([b["type"] for b in body].count("Table"), 0)
        self.assertEqual(body[2]["text"], "• item | a")

    def test_split_marker_after_a_delimiter_row_is_detached(self):
        # A cut right after the delimiter row: the marker comes off it, so
        # the delimiter is still one and the table keeps its width.
        body = markdown_to_adaptive_card("| a | b |\n|---|---| (1/2)")["body"]
        self.assertEqual([b["type"] for b in body], ["Table", "TextBlock"])
        self.assertEqual(len(body[0]["columns"]), 2)
        self.assertEqual(body[1]["text"], "(1/2)")
        body = markdown_to_adaptive_card("a | b\n---|--- (1/2)")["body"]
        self.assertEqual([b["type"] for b in body], ["Table", "TextBlock"])
        self.assertEqual(len(body[0]["rows"]), 1)

    def test_split_marker_stays_on_a_prose_line_with_pipes(self):
        for text in (
            "|x| + |y| = 1 (1/2)",
            "| Pod | Status | (1/2)",
            "Run: kubectl get pods | grep api\nOr: kubectl get pods | grep web (1/2)",
            "| a | b |\n|---|---|\n| 1 | 2 |\n- see `x | y` (1/2)",
        ):
            with self.subTest(text=text):
                self.assertEqual(teams_relay_patch._detach_part_marker(text), text)
                body = markdown_to_adaptive_card(text)["body"]
                self.assertTrue(body[-1]["text"].endswith("(1/2)"), body)

    def test_an_escaped_pipe_stays_in_its_cell(self):
        split = teams_relay_patch._split_table_row
        self.assertEqual(split("| a \\| b | c |"), ["a | b", "c"])
        self.assertEqual(split("a | b \\|"), ["a", "b |"])
        body = markdown_to_adaptive_card("| cmd | out |\n|---|---|\n| a \\| b | c |")["body"]
        table = body[0]
        self.assertEqual(len(table["columns"]), 2)
        self.assertEqual(table["rows"][1]["cells"][0]["items"][0]["text"], "a | b")

    def test_split_marker_after_a_table_row_is_not_a_cell(self):
        # Hermes appends " (i/n)" to each piece of a split reply; when the piece
        # ends on a table row the marker must not become an extra column.
        text = "| Pod | Image |\n|---|---|\n| a | x |\n| b | y | (5/5)"
        body = markdown_to_adaptive_card(text)["body"]
        table = [block for block in body if block["type"] == "Table"][0]
        self.assertEqual(len(table["columns"]), 2)
        self.assertEqual(len(table["rows"]), 3)
        self.assertEqual(table["rows"][2]["cells"][1]["items"][0]["text"], "y")
        texts = [block["text"] for block in body if block["type"] == "TextBlock"]
        self.assertEqual(texts, ["(5/5)"])
        # A marker after ordinary text stays where Hermes put it.
        plain = markdown_to_adaptive_card("all good (1/2)")["body"]
        self.assertEqual([b["text"] for b in plain], ["all good (1/2)"])
        # A table with no marker is untouched.
        self.assertEqual(
            len(markdown_to_adaptive_card("| a | b |\n|---|---|\n| 1 | 2 |")["body"]), 1
        )

    def test_card_activity_carries_a_plain_summary(self):
        payload = format_teams_activity_payload(
            "# Report\n\n| a | b |\n|---|---|\n| **1** | `2` |",
            use_adaptive_cards=True,
        )
        self.assertEqual(payload["summary"], "Report a b 1 2")
        self.assertNotIn(
            "summary",
            format_teams_activity_payload("plain", use_adaptive_cards=False),
        )

    def test_format_teams_activity_payload(self):
        payload = format_teams_activity_payload(
            "# Title\nDetails",
            use_adaptive_cards=True,
            title="Card Title",
            actions=[{"type": "Action.Submit", "title": "Remediate"}],
        )
        self.assertEqual(payload["type"], "message")
        self.assertIn("attachments", payload)
        self.assertEqual(
            payload["attachments"][0]["contentType"],
            "application/vnd.microsoft.card.adaptive",
        )
        self.assertEqual(len(payload["attachments"][0]["content"]["actions"]), 1)

        plain_payload = format_teams_activity_payload(
            "Plain notification", use_adaptive_cards=False
        )
        self.assertEqual(plain_payload["type"], "message")
        self.assertEqual(plain_payload["text"], "Plain notification")
        self.assertNotIn("attachments", plain_payload)

    def test_install_noop_without_relay_url(self):
        os.environ["TEAMS_RELAY_URL"] = ""
        teams_relay_patch.install()

    def test_plugin_adapter_registers_teams_platform(self):
        plugin_dir = (
            Path(__file__).resolve().parents[2]
            / "chat"
            / "plugins"
            / "platforms"
            / "teams"
        )
        sys.path.insert(0, str(plugin_dir.parent))
        self.addCleanup(sys.path.remove, str(plugin_dir.parent))
        from teams import adapter as teams_plugin_adapter

        registered = []

        class FakePluginContext:
            def register_platform(self, **kwargs):
                registered.append(kwargs)

        teams_plugin_adapter.register(FakePluginContext())
        self.assertEqual(len(registered), 1)
        self.assertEqual(registered[0]["name"], "teams")
        self.assertEqual(registered[0]["label"], "Microsoft Teams")
        # Hermes' core authorizer reads the allowlist through these entry
        # fields; a real tenant answered every sender with the pairing prompt
        # while they were missing (live test, 2026-11-12).
        self.assertEqual(registered[0]["allowed_users_env"], "TEAMS_ALLOWED_USERS")
        self.assertEqual(registered[0]["allow_all_env"], "TEAMS_ALLOW_ALL_USERS")
        # The cron scheduler reads the home channel through this field; a real
        # tenant got no proactive reports while it was missing (2026-11-12).
        self.assertEqual(registered[0]["cron_deliver_env_var"], "TEAMS_HOME_CHANNEL")

    def test_the_build_time_contract_pins_this_senders_shape(self):
        # deploy/docker/patches/verify_slack_relay_registry_contract.py checks
        # the sender's shape against the image's Hermes at build time; the pin
        # it holds is this function's shape, so the two cannot drift apart.
        import importlib
        import inspect

        patches_dir = str(Path(__file__).resolve().parents[3] / "deploy" / "docker" / "patches")
        sys.path.insert(0, patches_dir)
        try:
            contract = importlib.import_module("verify_slack_relay_registry_contract")
        finally:
            sys.path.remove(patches_dir)
        from gateway.platform_registry import platform_registry

        teams_relay_patch.install()
        entry = platform_registry.get("teams")
        self.assertEqual(contract.shape(entry.standalone_sender_fn), contract.UPSTREAM_SIGNATURES["teams._standalone_send"])
        # And the adapter's overrides take every parameter the fake base's
        # methods declare, the way the contract check asks of the real base.
        adapter = entry.adapter_factory({"extra": {}})
        for name in ("connect", "disconnect", "send", "send_typing", "get_chat_info"):
            base_method = getattr(type(adapter).__mro__[1], name, None)
            if base_method is None:  # the fake base declares fewer methods than Hermes'
                continue
            base_params = inspect.signature(base_method).parameters
            over = inspect.signature(getattr(type(adapter), name)).parameters
            catch_all = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in over.values())
            self.assertEqual([n for n in base_params if n not in over and not catch_all], [], name)

    async def test_teams_relay_adapter_lifecycle_and_message_processing(self):
        from gateway.platform_registry import PlatformRegistry, platform_registry

        teams_relay_patch.install()
        entry = platform_registry.get("teams")
        self.assertIsNotNone(entry)
        # The fallback entry carries what Hermes' authorizer, cron scheduler
        # and splitter read, the same values as the plugin registration.
        self.assertEqual(entry.max_message_length, teams_relay_patch.TEAMS_MAX_MESSAGE_LENGTH)
        self.assertEqual(entry.allowed_users_env, "TEAMS_ALLOWED_USERS")
        self.assertEqual(entry.allow_all_env, "TEAMS_ALLOW_ALL_USERS")
        self.assertEqual(entry.cron_deliver_env_var, "TEAMS_HOME_CHANNEL")

        registry = PlatformRegistry()
        adapter = registry.create_adapter(
            "teams", config={"extra": {"adaptive_cards": True}}
        )
        self.assertIsNotNone(adapter)
        self.assertEqual(adapter.platform.value, "teams")

        handled_messages = []

        async def fake_handler(chat_id, text, metadata):
            handled_messages.append((chat_id, text, metadata))

        adapter.set_handler(fake_handler)
        adapter.allow_all_users = False
        adapter.allowed_users = {"aad-user-456"}

        activity = {
            "type": "message",
            "id": "act-12345",
            "text": "run fleet audit",
            "serviceUrl": "https://smba.trafficmanager.net/teams/",
            "conversation": {"id": "conv-9876", "tenantId": "tenant-1"},
            "from": {"id": "29:user-456", "aadObjectId": "aad-user-456", "name": "Admin"},
        }

        with mock.patch("urllib.request.OpenerDirector.open") as mock_urlopen:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"status": "ok"}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp

            await adapter._process_activity(activity)

        self.assertEqual(len(handled_messages), 1)
        conv_id, text, meta = handled_messages[0]
        self.assertEqual(conv_id, "conv-9876")
        self.assertEqual(text, "run fleet audit")
        self.assertEqual(meta["activityId"], "act-12345")
        self.assertEqual(meta["tenantId"], "tenant-1")

    async def test_base_platform_adapter_handle_message_and_platform_config_object(self):
        from gateway.config import PlatformConfig
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        registry = PlatformRegistry()
        cfg = PlatformConfig(
            enabled=True,
            extra={"adaptive_cards": False},
            typing_status_text="Custom thinking…",
        )
        adapter = registry.create_adapter("teams", cfg)
        self.assertFalse(adapter.adaptive_cards)
        self.assertEqual(adapter.typing_status_text, "Custom thinking…")
        adapter.allow_all_users = True

        received_events = []

        async def on_message_event(event):
            received_events.append(event)

        adapter.set_message_handler(on_message_event)

        activity = {
            "type": "message",
            "id": "act-777",
            "text": "check pods",
            "serviceUrl": "https://smba.trafficmanager.net/teams/",
            "conversation": {"id": "conv-777"},
            "from": {"id": "29:u1", "aadObjectId": "aad-u1", "name": "Alice"},
            "channelData": {"tenant": {"id": "tenant-1"}},
        }

        with mock.patch("urllib.request.OpenerDirector.open") as mock_urlopen:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"status": "ok"}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp

            await adapter._process_activity(activity)

        self.assertEqual(len(received_events), 1)
        self.assertEqual(received_events[0].text, "check pods")
        self.assertEqual(received_events[0].message_id, "act-777")
        self.assertEqual(received_events[0].source["platform"], "teams")
        # The activity id is per message: as thread_id it would key a new
        # session per message and mark every DM as a shared thread.
        self.assertIsNone(received_events[0].source["thread_id"])
        self.assertEqual(received_events[0].source["chat_type"], "channel")

        for conversation_type, chat_type in (
            ("personal", "dm"),
            ("groupChat", "group"),
            ("channel", "channel"),
            ("unknownType", "channel"),
        ):
            received_events.clear()
            typed = dict(
                activity,
                id=f"act-{conversation_type}",
                conversation={"id": "conv-777", "conversationType": conversation_type},
            )
            with mock.patch("urllib.request.OpenerDirector.open") as mock_urlopen:
                mock_resp = mock.MagicMock()
                mock_resp.read.return_value = json.dumps({"status": "ok"}).encode("utf-8")
                mock_resp.__enter__.return_value = mock_resp
                mock_urlopen.return_value = mock_resp
                await adapter._process_activity(typed)
            self.assertEqual(len(received_events), 1, conversation_type)
            self.assertEqual(received_events[0].source["chat_type"], chat_type, conversation_type)
            self.assertIsNone(received_events[0].source["thread_id"], conversation_type)

    async def test_send_and_send_typing(self):
        from gateway.platforms.base import SendResult
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        registry = PlatformRegistry()
        adapter = registry.create_adapter("teams")

        with mock.patch("urllib.request.OpenerDirector.open") as mock_urlopen:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps(
                {"response": {"id": "msg-1"}}
            ).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp

            res = await adapter.send(
                chat_id="conv-123",
                content="Fleet audit passing",
                reply_to="reply-thread-1",
                metadata={
                    "title": "Audit Pass",
                    "serviceUrl": "https://smba.trafficmanager.net/teams/",
                },
            )
            self.assertIsInstance(res, SendResult)
            self.assertTrue(res.success)
            self.assertEqual(res.message_id, "msg-1")
            self.assertEqual(res.raw_response, {"response": {"id": "msg-1"}})
            # The post waits out the broker's token leg plus its Bot Framework leg.
            self.assertEqual(
                mock_urlopen.call_args.kwargs["timeout"],
                teams_relay_patch.TEAMS_RELAY_REQUEST_TIMEOUT_SECONDS,
            )
            self.assertGreater(teams_relay_patch.TEAMS_RELAY_REQUEST_TIMEOUT_SECONDS, 20 + 30)

            await adapter.send_typing(
                "conv-123", metadata={"serviceUrl": "https://smba.trafficmanager.net/teams/"}
            )
            # Fire-and-forget: its worker must not block for the relay timeout.
            self.assertEqual(
                mock_urlopen.call_args.kwargs["timeout"],
                teams_relay_patch.TEAMS_TYPING_REQUEST_TIMEOUT_SECONDS,
            )
            self.assertEqual(
                await adapter.get_chat_info("19:abc@thread.tacv2"),
                {
                    "name": "19:abc@thread.tacv2",
                    "type": "channel",
                    "chat_id": "19:abc@thread.tacv2",
                },
            )
            self.assertEqual(
                await adapter.get_chat_info("a:1-personal-chat"),
                {
                    "name": "a:1-personal-chat",
                    "type": "dm",
                    "chat_id": "a:1-personal-chat",
                },
            )

    async def test_send_failure_returns_failed_send_result(self):
        from gateway.platforms.base import SendResult
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams")

        rejected = urllib.error.HTTPError(
            "http://relay/v1/chat/teams/api", 400, "Bad Request", {}, None
        )
        for error in (rejected, urllib.error.URLError("connection refused")):
            with mock.patch("urllib.request.OpenerDirector.open", side_effect=error):
                res = await adapter.send(chat_id="conv-123", content="hello")
            self.assertIsInstance(res, SendResult)
            self.assertFalse(res.success)
            self.assertTrue(res.error)

    async def test_relay_loop_acks_processed_event_and_nacks_failed_event(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        registry = PlatformRegistry()
        adapter = registry.create_adapter("teams")
        adapter.allow_all_users = True

        handled = []

        async def handler(chat_id, text, metadata):
            handled.append((chat_id, text, metadata))

        adapter.set_handler(handler)

        valid_activity = {
            "type": "message",
            "id": "act-loop-1",
            "text": "hello from loop",
            "serviceUrl": "https://smba.trafficmanager.net/teams/",
            "conversation": {"id": "conv-loop-1"},
            "from": {"id": "29:u-loop", "name": "Operator"},
        }

        requests_seen = []

        def fake_urlopen_ack(req, timeout=35):
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            requests_seen.append((req.get_method(), req.full_url, body))
            resp = mock.MagicMock()
            if req.full_url.endswith("/v1/chat/teams/events") and req.get_method() == "GET":
                adapter._running = False
                resp.read.return_value = json.dumps(
                    {"event": {"receipt": "r-ack-1", "event": valid_activity}}
                ).encode("utf-8")
            else:
                resp.read.return_value = json.dumps({"settled": True}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        adapter._running = True
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen_ack):
            await adapter._relay_loop()

        self.assertEqual(len(handled), 1)
        self.assertEqual(handled[0][1], "hello from loop")
        ack_calls = [
            (method, url, body)
            for method, url, body in requests_seen
            if url.endswith("/v1/chat/teams/events/ack")
        ]
        self.assertEqual(
            ack_calls,
            [("POST", "http://127.0.0.1:8642/v1/chat/teams/events/ack", {"receipt": "r-ack-1"})],
        )

        # Now verify that when _process_activity raises, _relay_loop nacks the receipt
        requests_seen.clear()

        def fake_urlopen_nack(req, timeout=35):
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            requests_seen.append((req.get_method(), req.full_url, body))
            resp = mock.MagicMock()
            if req.full_url.endswith("/v1/chat/teams/events") and req.get_method() == "GET":
                adapter._running = False
                resp.read.return_value = json.dumps(
                    {"event": {"receipt": "r-nack-1", "event": valid_activity}}
                ).encode("utf-8")
            else:
                resp.read.return_value = json.dumps({"settled": True}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        adapter._running = True
        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen_nack),
            mock.patch.object(
                adapter, "_process_activity", side_effect=RuntimeError("boom")
            ),
        ):
            await adapter._relay_loop()

        nack_calls = [
            (method, url, body)
            for method, url, body in requests_seen
            if url.endswith("/v1/chat/teams/events/nack")
        ]
        self.assertEqual(
            nack_calls,
            [("POST", "http://127.0.0.1:8642/v1/chat/teams/events/nack", {"receipt": "r-nack-1"})],
        )

    async def test_unauthorized_tenant_rejected(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        registry = PlatformRegistry()
        adapter = registry.create_adapter("teams")
        adapter.configured_tenant_id = "allowed-tenant-only"
        adapter.allow_all_users = True

        handled = []
        adapter.set_handler(lambda c, t, m: handled.append(t))

        unauthorized_activity = {
            "type": "message",
            "text": "should be rejected by tenant gate",
            "serviceUrl": "https://smba.trafficmanager.net/teams/",
            "channelData": {"tenant": {"id": "unauthorized-tenant"}},
            "from": {"id": "user-1"},
            "conversation": {"id": "conv-1"},
        }
        with mock.patch("urllib.request.OpenerDirector.open") as mock_urlopen:
            await adapter._process_activity(unauthorized_activity)
            self.assertEqual(handled, [])
            mock_urlopen.assert_not_called()

            # Control: identical activity with the allowed tenant passes the gate
            # (its sender's member record names that tenant too).
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"response": {"sameTenant": True}}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp

            allowed_activity = {
                **unauthorized_activity,
                "channelData": {"tenant": {"id": "allowed-tenant-only"}},
            }
            await adapter._process_activity(allowed_activity)
            self.assertEqual(handled, ["should be rejected by tenant gate"])

    async def test_unauthorized_user_rejected_and_warned(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        registry = PlatformRegistry()
        adapter = registry.create_adapter("teams")
        adapter.allow_all_users = False
        adapter.allowed_users = {"allowed-admin@domain.com"}

        handled = []
        adapter.set_handler(lambda c, t, m: handled.append(t))

        # Display name equals allowed-admin@domain.com, but id/aad/email do not -> MUST reject!
        activity = {
            "type": "message",
            "text": "secret command",
            "from": {
                "id": "29:user-unknown",
                "name": "allowed-admin@domain.com",
                "email": "eve@domain.com",
            },
            "conversation": {"id": "conv-2"},
            "serviceUrl": "https://smba.trafficmanager.net/teams/",
        }

        with mock.patch("urllib.request.OpenerDirector.open") as mock_urlopen:
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"status": "ok"}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp

            await adapter._process_activity(activity)
            self.assertEqual(handled, [])
            self.assertEqual(mock_urlopen.call_count, 1)
            sent_req = mock_urlopen.call_args[0][0]
            sent_body = sent_req.data.decode("utf-8")
            self.assertIn("not authorized", sent_body)
            self.assertNotIn('"typing"', sent_body)

            # Control: when email matches the allowlist, the message is dispatched
            allowed_activity = {
                **activity,
                "from": {
                    "id": "29:user-unknown",
                    "name": "Admin",
                    "email": "allowed-admin@domain.com",
                },
            }
            await adapter._process_activity(allowed_activity)
            self.assertEqual(handled, ["secret command"])

    async def test_malformed_activity_and_untrusted_service_url_dropped(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        registry = PlatformRegistry()
        adapter = registry.create_adapter("teams")
        adapter.allow_all_users = True

        handled = []
        adapter.set_handler(lambda c, t, m: handled.append(t))

        base_valid = {
            "type": "message",
            "text": "valid text",
            "serviceUrl": "https://smba.trafficmanager.net/teams/",
            "conversation": {"id": "conv-1"},
            "from": {"id": "u1"},
        }

        with mock.patch("urllib.request.OpenerDirector.open") as mock_urlopen:
            for bad_override in (
                {"channelData": "bad"},
                {"from": "bad"},
                {"conversation": "bad"},
                {"text": 12345},
                {"serviceUrl": "https://attacker.trafficmanager.net/"},
                {"serviceUrl": "https://smba.trafficmanager.net/teams?query=1"},
                {"serviceUrl": "https://smba.trafficmanager.net/teams#frag"},
            ):
                bad_activity = {**base_valid, **bad_override}
                await adapter._process_activity(bad_activity)
            self.assertEqual(handled, [])
            mock_urlopen.assert_not_called()

            # Control: base_valid itself passes and dispatches
            mock_resp = mock.MagicMock()
            mock_resp.read.return_value = json.dumps({"status": "ok"}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp

            await adapter._process_activity(base_valid)
            self.assertEqual(handled, ["valid text"])

    async def test_non_message_ignored(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        registry = PlatformRegistry()
        adapter = registry.create_adapter("teams")

        handled = []
        adapter.set_handler(lambda c, t, m: handled.append(t))
        await adapter._process_activity({"type": "conversationUpdate"})
        self.assertEqual(len(handled), 0)

    async def test_connect_waits_for_sidecar_and_disconnects(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        registry = PlatformRegistry()
        adapter = registry.create_adapter("teams")

        call_count = 0

        def fake_urlopen(req, timeout=35):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 503, "Service Unavailable", hdrs=None, fp=None
                )
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps({"settled": False}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen),
            mock.patch("asyncio.sleep", new=mock.AsyncMock()),
        ):
            self.assertTrue(await adapter.connect())
            self.assertGreaterEqual(call_count, 2)
            self.assertTrue(adapter._running)
            await adapter.disconnect()
            self.assertFalse(adapter._running)

        # The broker answers the empty-receipt probe 404 once its relay is up:
        # that is the ready signal, read off the converted error's status.
        import io

        ready = urllib.error.HTTPError(
            "http://127.0.0.1:8642/v1/chat/teams/events/ack",
            404,
            "Not Found",
            {},
            io.BytesIO(b'{"settled": false}'),
        )
        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=ready) as probe,
            mock.patch("asyncio.sleep", new=mock.AsyncMock()) as slept,
        ):
            self.assertTrue(await adapter.connect())
            self.assertEqual(probe.call_count, 1)
            slept.assert_not_awaited()
            await adapter.disconnect()

    async def test_standalone_send_returns_the_cause_and_never_raises(self):
        """The registry's cron path expects ``success`` or ``error`` back; the
        broker's ``teams`` object is what names the cause."""
        import io
        from gateway.platform_registry import platform_registry

        teams_relay_patch.install()
        sender = platform_registry.get("teams").standalone_sender_fn
        body = json.dumps({"error": "Teams operation failed", "detail": "HTTP 403: BotNotInConversationRoster",
                           "teams": {"status": 403, "code": "BotNotInConversationRoster", "message": "not in roster"}}).encode()
        err = urllib.error.HTTPError("http://127.0.0.1:8642/v1/chat/teams/api", 502, "Bad Gateway", {}, io.BytesIO(body))
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=err):
            res = await sender(None, "conv-1", "hello")
        self.assertIn("BotNotInConversationRoster", res["error"])
        self.assertNotIn("success", res)

        with mock.patch("urllib.request.OpenerDirector.open") as mock_urlopen:
            self.assertEqual(await sender(None, "conv-1", "   "), {"success": True, "platform": "teams", "skipped": "empty_text"})
            self.assertEqual(
                await sender(None, "conv-1", "", media_files=["/tmp/a.png"]),
                {"success": True, "platform": "teams", "skipped": "empty_text", "media_omitted": 1},
            )
            mock_urlopen.assert_not_called()

        # The send tool hands the files over with the last chunk after warning
        # they are omitted: the text still posts, the files do not.
        posted = []

        def fake_urlopen(req, timeout=None):
            del timeout
            posted.append(json.loads(req.data)["payload"])
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps({"id": "m-9"}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen):
            res = await sender(None, "conv-1", "report", media_files=["/tmp/a.png"])
        self.assertEqual(res, {"success": True, "message_id": "m-9", "media_omitted": 1})
        self.assertEqual(len(posted), 1)

    async def test_send_drops_to_plain_text_when_the_card_is_over_the_byte_cap(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams")
        self.assertEqual(adapter.MAX_MESSAGE_LENGTH, teams_relay_patch.TEAMS_MAX_MESSAGE_LENGTH)
        self.assertTrue(adapter.splits_long_messages)

        # 7000 characters as 7-character lines: a card is several times the text.
        chunk = "\n".join(["- %04d" % i for i in range(1000)])[:7000]
        big = teams_relay_patch.fit_activity_to_cap(
            chunk, use_adaptive_cards=True, title="Audit", actions=None
        )
        self.assertNotIn("attachments", big)
        self.assertEqual(big["text"], chunk)
        self.assertLessEqual(
            teams_relay_patch.activity_size_bytes(big), teams_relay_patch.TEAMS_MAX_ACTIVITY_BYTES
        )

        sent = []

        def fake_urlopen(req, timeout=None):
            del timeout
            sent.append(json.loads(req.data))
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps({"id": "m"}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen):
            await adapter.send("conv-1", "# short\n- one line")
        self.assertIn("attachments", sent[0]["payload"])

    def test_fit_truncates_text_that_no_form_can_fit_to_the_longest_prefix(self):
        """Over 21,000 CJK characters are 63 KB of UTF-8: over the cap as a card
        and as plain text, so the text is cut to the longest prefix that fits
        with the marker. Newlines and quotes cost two bytes each once
        serialized, and the reply id rides along: the cap is measured on
        exactly what is posted."""
        cjk = "\n".join(['集群"状态"报告。' * 5 for _ in range(460)])  # 21,159 characters
        payload = teams_relay_patch.fit_activity_to_cap(
            cjk,
            use_adaptive_cards=True,
            title=None,
            actions=None,
            extra={"replyToId": "1697000000000"},
        )
        cap = teams_relay_patch.TEAMS_MAX_ACTIVITY_BYTES
        marker = teams_relay_patch.TEAMS_TRUNCATION_MARKER
        self.assertNotIn("attachments", payload)
        self.assertEqual(payload["replyToId"], "1697000000000")
        self.assertTrue(payload["text"].endswith(marker))
        kept = payload["text"][: -len(marker)]
        self.assertTrue(cjk.startswith(kept))
        self.assertLessEqual(teams_relay_patch.activity_size_bytes(payload), cap)
        # The longest prefix: one more character would not fit.
        one_more = dict(payload, text=cjk[: len(kept) + 1] + marker)
        self.assertGreater(teams_relay_patch.activity_size_bytes(one_more), cap)

    async def test_send_splits_a_long_reply_and_posts_every_chunk_under_the_cap(self):
        """The final-text path hands ``send`` the whole reply; ``send`` splits
        it at the chunk length and posts each piece, none of them cut."""
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams")
        sent = []

        def fake_urlopen(req, timeout=None):
            del timeout
            sent.append(json.loads(req.data)["payload"])
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps({"id": "m-%d" % len(sent)}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        report = "\n".join(["finding %05d: cgroup pressure on node pool a" % i for i in range(700)])
        self.assertGreater(len(report), 2 * teams_relay_patch.TEAMS_MAX_MESSAGE_LENGTH)
        adapter.adaptive_cards = False
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen):
            res = await adapter.send("conv-1", report, reply_to="1697000000000")
        self.assertTrue(res.success)
        self.assertEqual(res.message_id, "m-%d" % len(sent))
        self.assertGreaterEqual(len(sent), 3)
        for payload in sent:
            self.assertEqual(payload["replyToId"], "1697000000000")
            self.assertLessEqual(len(payload["text"]), teams_relay_patch.TEAMS_MAX_MESSAGE_LENGTH)
            self.assertLessEqual(
                teams_relay_patch.activity_size_bytes(payload),
                teams_relay_patch.TEAMS_MAX_ACTIVITY_BYTES,
            )
            self.assertNotIn(teams_relay_patch.TEAMS_TRUNCATION_MARKER, json.dumps(payload))
        # The pieces are the base splitter's own, in order and none dropped.
        self.assertEqual(
            [p["text"] for p in sent],
            adapter.truncate_message(report, teams_relay_patch.TEAMS_MAX_MESSAGE_LENGTH),
        )

    async def test_send_replaces_a_lone_surrogate_instead_of_raising(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams")
        sent = []

        def fake_urlopen(req, timeout=None):
            del timeout
            sent.append(json.loads(req.data)["payload"])
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps({"id": "m"}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        adapter.adaptive_cards = False
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen):
            res = await adapter.send("conv-1", "ok \ud83d done")
        self.assertTrue(res.success)
        self.assertEqual(sent[0]["text"], "ok ? done")
        sent[0]["text"].encode("utf-8")

    async def test_send_typing_skips_a_tick_while_one_is_in_flight(self):
        """Driven as the base's typing loop drives it: cancelled at a short
        wait while the worker is still posting. The mark outlives the
        cancelled coroutine, so the next tick is skipped until the post ends."""
        import threading
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams")
        entered = {
            _TYPING_PRIMARY_CONVERSATION_ID: threading.Event(),
            _TYPING_SECONDARY_CONVERSATION_ID: threading.Event(),
        }
        release = {
            _TYPING_PRIMARY_CONVERSATION_ID: threading.Event(),
            _TYPING_SECONDARY_CONVERSATION_ID: threading.Event(),
        }
        release[_TYPING_SECONDARY_CONVERSATION_ID].set()
        self.addCleanup(release[_TYPING_PRIMARY_CONVERSATION_ID].set)
        finished = []
        calls = []
        real_to_thread = asyncio.to_thread

        async def track_to_thread(func, /, *args, **kwargs):
            done = threading.Event()
            finished.append(done)

            def run_worker():
                try:
                    return func(*args, **kwargs)
                finally:
                    done.set()

            return await real_to_thread(run_worker)

        def slow_urlopen(req, timeout=None):
            del timeout
            conv = json.loads(req.data)["endpoint"].split("/")[2]
            calls.append(conv)
            entered[conv].set()
            release[conv].wait(_TYPING_WORKER_WAIT_SECONDS)
            resp = mock.MagicMock()
            resp.read.return_value = b"{}"
            resp.__enter__.return_value = resp
            return resp

        meta = {"serviceUrl": "https://smba.trafficmanager.net/teams/"}
        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=slow_urlopen),
            mock.patch(_TYPING_TO_THREAD_PATCH_TARGET, side_effect=track_to_thread),
        ):
            first_tick = asyncio.create_task(
                adapter.send_typing(_TYPING_PRIMARY_CONVERSATION_ID, metadata=meta)
            )
            await asyncio.sleep(0)
            self.assertTrue(
                entered[_TYPING_PRIMARY_CONVERSATION_ID].wait(_TYPING_WORKER_WAIT_SECONDS)
            )
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(first_tick, timeout=_TYPING_CANCEL_TIMEOUT_SECONDS)
            self.assertIn(_TYPING_PRIMARY_CONVERSATION_ID, adapter._typing_in_flight)
            await adapter.send_typing(
                _TYPING_PRIMARY_CONVERSATION_ID, metadata=meta
            )  # next tick: skipped
            await adapter.send_typing(
                _TYPING_SECONDARY_CONVERSATION_ID, metadata=meta
            )  # another conversation: posts
            self.assertEqual(
                calls,
                [_TYPING_PRIMARY_CONVERSATION_ID, _TYPING_SECONDARY_CONVERSATION_ID],
            )
            release[_TYPING_PRIMARY_CONVERSATION_ID].set()
            self.assertTrue(finished[0].wait(_TYPING_WORKER_WAIT_SECONDS))
            self.assertEqual(adapter._typing_in_flight, {})
            await adapter.send_typing(
                _TYPING_PRIMARY_CONVERSATION_ID, metadata=meta
            )  # the slot is free again
        self.assertEqual(
            calls,
            [
                _TYPING_PRIMARY_CONVERSATION_ID,
                _TYPING_SECONDARY_CONVERSATION_ID,
                _TYPING_PRIMARY_CONVERSATION_ID,
            ],
        )

    async def test_a_typing_tick_cancelled_while_queued_does_not_silence_the_conversation(self):
        """With the executor busy, the base cancels a tick before its worker
        ever runs, so nothing clears the mark; it expires with the post's
        timeout instead, and the next tick posts."""
        import concurrent.futures
        import threading
        import time
        from gateway.platform_registry import PlatformRegistry

        loop = asyncio.get_running_loop()
        previous_executor = getattr(loop, _LOOP_DEFAULT_EXECUTOR_ATTR, None)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        loop.set_default_executor(pool)
        busy_started = threading.Event()
        busy = threading.Event()
        self.addCleanup(pool.shutdown, wait=False)
        self.addCleanup(setattr, loop, _LOOP_DEFAULT_EXECUTOR_ATTR, previous_executor)
        self.addCleanup(busy.set)
        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams")
        calls = []

        def hold_worker():
            busy_started.set()
            busy.wait(_TYPING_WORKER_WAIT_SECONDS)

        def fake_urlopen(req, timeout=None):
            del timeout
            calls.append(req.full_url)
            resp = mock.MagicMock()
            resp.read.return_value = b"{}"
            resp.__enter__.return_value = resp
            return resp

        meta = {"serviceUrl": "https://smba.trafficmanager.net/teams/"}
        loop.run_in_executor(None, hold_worker)  # the only worker is taken
        self.assertTrue(busy_started.wait(_TYPING_WORKER_WAIT_SECONDS))
        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen),
            mock.patch.object(
                teams_relay_patch,
                _TYPING_TIMEOUT_ATTR,
                _TYPING_SHORT_DEADLINE_SECONDS,
            ),
        ):
            queued_tick = asyncio.create_task(
                adapter.send_typing(_TYPING_PRIMARY_CONVERSATION_ID, metadata=meta)
            )
            await asyncio.sleep(0)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(queued_tick, timeout=_TYPING_CANCEL_TIMEOUT_SECONDS)
            self.assertEqual(calls, [])  # cancelled while queued: the worker never ran
            self.assertIn(_TYPING_PRIMARY_CONVERSATION_ID, adapter._typing_in_flight)
            while (
                time.monotonic()
                <= adapter._typing_in_flight[_TYPING_PRIMARY_CONVERSATION_ID]
            ):
                await asyncio.sleep(_TYPING_DEADLINE_EXPIRY_SLEEP_SECONDS)  # the mark expires with the post's timeout
            busy.set()
            await adapter.send_typing(_TYPING_PRIMARY_CONVERSATION_ID, metadata=meta)
        self.assertEqual(len(calls), 1)
        self.assertEqual(adapter._typing_in_flight, {})

    def test_relayed_teams_error_reads_the_brokers_error_field(self):
        import io

        body = json.dumps({"error": "Teams relay refuses endpoint: v3/conversations/x/members"}).encode()
        err = urllib.error.HTTPError("http://127.0.0.1:8642/v1/chat/teams/api", 400, "Bad Request", {}, io.BytesIO(body))
        converted = teams_relay_patch.relayed_teams_error(err)
        self.assertEqual(converted.status, 400)
        self.assertEqual(str(converted), "HTTP 400: Teams relay refuses endpoint: v3/conversations/x/members")

    def test_relayed_teams_error_keeps_the_reason_when_microsoft_sent_no_words(self):
        import io

        def relayed(answer):
            body = json.dumps(answer).encode()
            err = urllib.error.HTTPError("http://127.0.0.1:8642/v1/chat/teams/api", 502, "Bad Gateway", {}, io.BytesIO(body))
            return str(teams_relay_patch.relayed_teams_error(err))

        # A Microsoft fault with a non-JSON body: the broker's ``teams`` object
        # holds the status alone, and the reason is in its ``detail``.
        self.assertEqual(
            relayed({"error": "Teams operation failed", "detail": "HTTP 503: Service Unavailable", "teams": {"status": 503}}),
            "HTTP 502: Teams operation failed HTTP 503: Service Unavailable",
        )
        # Microsoft's own words win when it gave any.
        self.assertEqual(
            relayed({"error": "Teams operation failed", "detail": "x", "teams": {"status": 403, "code": "BotNotInConversationRoster", "message": "not in roster"}}),
            "HTTP 502: 403 BotNotInConversationRoster not in roster",
        )

    async def test_a_full_chunk_of_four_byte_characters_is_posted_whole(self):
        """The chunkers count characters and the cap counts bytes: a chunk of
        ``MAX_MESSAGE_LENGTH`` four-byte characters, with a reply id, must fit
        as plain text, or a multi-chunk non-Latin reply loses the tail of
        every chunk."""
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams")
        sent = []

        def fake_urlopen(req, timeout=None):
            del timeout
            sent.append(json.loads(req.data))
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps({"id": "m"}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        chunk = "\U0001F600" * adapter.MAX_MESSAGE_LENGTH
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_urlopen):
            await adapter.send("conv-1", chunk, reply_to="1697000000000")
        payload = sent[0]["payload"]
        wire = json.dumps(payload, ensure_ascii=False)
        self.assertIn(chunk, wire)  # whole, as a card or as text
        self.assertNotIn(teams_relay_patch.TEAMS_TRUNCATION_MARKER, wire)
        self.assertEqual(payload["replyToId"], "1697000000000")
        self.assertLessEqual(
            teams_relay_patch.activity_size_bytes(payload),
            teams_relay_patch.TEAMS_MAX_ACTIVITY_BYTES,
        )

    async def test_a_typing_post_that_outlives_its_deadline_clears_only_its_own_mark(self):
        """A dribbling broker lets a post end after its deadline; by then a
        later tick holds the mark, and the old worker must not clear it."""
        import threading
        import time
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams")
        entered = [threading.Event(), threading.Event()]
        releases = [threading.Event(), threading.Event()]
        finished = [threading.Event(), threading.Event()]
        for release in releases:
            self.addCleanup(release.set)
        calls = []
        real_to_thread = asyncio.to_thread
        worker_count = 0

        async def track_to_thread(func, /, *args, **kwargs):
            nonlocal worker_count
            index = worker_count
            worker_count += 1

            def run_worker():
                try:
                    return func(*args, **kwargs)
                finally:
                    finished[index].set()

            return await real_to_thread(run_worker)

        def slow_urlopen(req, timeout=None):
            del timeout
            index = len(calls)
            calls.append(req.full_url)
            entered[index].set()
            releases[index].wait(_TYPING_WORKER_WAIT_SECONDS)
            resp = mock.MagicMock()
            resp.read.return_value = b"{}"
            resp.__enter__.return_value = resp
            return resp

        meta = {"serviceUrl": "https://smba.trafficmanager.net/teams/"}
        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=slow_urlopen),
            mock.patch(_TYPING_TO_THREAD_PATCH_TARGET, side_effect=track_to_thread),
        ):
            with mock.patch.object(
                teams_relay_patch,
                _TYPING_TIMEOUT_ATTR,
                _TYPING_SHORT_DEADLINE_SECONDS,
            ):
                tick_a = asyncio.create_task(
                    adapter.send_typing(_TYPING_PRIMARY_CONVERSATION_ID, metadata=meta)
                )
                await asyncio.sleep(0)
                self.assertTrue(entered[0].wait(_TYPING_WORKER_WAIT_SECONDS))
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(tick_a, timeout=_TYPING_CANCEL_TIMEOUT_SECONDS)
                while (
                    time.monotonic()
                    <= adapter._typing_in_flight[_TYPING_PRIMARY_CONVERSATION_ID]
                ):
                    await asyncio.sleep(_TYPING_DEADLINE_EXPIRY_SLEEP_SECONDS)  # tick A's mark expires while its worker still posts
            tick_b = asyncio.create_task(
                adapter.send_typing(_TYPING_PRIMARY_CONVERSATION_ID, metadata=meta)
            )
            await asyncio.sleep(0)
            self.assertTrue(entered[1].wait(_TYPING_WORKER_WAIT_SECONDS))
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(tick_b, timeout=_TYPING_CANCEL_TIMEOUT_SECONDS)
            self.assertEqual(len(calls), 2)  # tick B posted
            releases[0].set()  # worker A ends after its deadline
            self.assertTrue(finished[0].wait(_TYPING_WORKER_WAIT_SECONDS))
            self.assertIn(
                _TYPING_PRIMARY_CONVERSATION_ID, adapter._typing_in_flight
            )  # B's mark survives A's finally
            await adapter.send_typing(
                _TYPING_PRIMARY_CONVERSATION_ID, metadata=meta
            )  # tick C: skipped, B still posting
            self.assertEqual(len(calls), 2)
            releases[1].set()
            self.assertTrue(finished[1].wait(_TYPING_WORKER_WAIT_SECONDS))
        self.assertEqual(adapter._typing_in_flight, {})

    async def test_send_reports_a_failure_on_a_later_chunk_without_hiding_the_earlier_posts(self):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams")
        adapter.adaptive_cards = False
        sent = []

        def flaky_urlopen(req, timeout=None):
            del timeout
            sent.append(json.loads(req.data)["payload"]["text"])
            if len(sent) == 2:
                raise urllib.error.URLError("connection refused")
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps({"id": "m-%d" % len(sent)}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        report = "\n".join(["line %05d" % i for i in range(2000)])  # three chunks
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=flaky_urlopen):
            res = await adapter.send("conv-1", report)
        self.assertFalse(res.success)
        self.assertIn("connection refused", res.error)
        self.assertEqual(len(sent), 2)  # the first chunk posted, the second failed, the third never went


class _GuardRelay:
    """A broker stand-in: records each relayed call and answers the member read."""

    def __init__(self, member):
        # member(endpoint) -> the relay's ``response`` object, or raises.
        self.member = member
        self.calls: list[dict] = []

    def open(self, req, timeout=None):
        body = json.loads(req.data)
        body["_timeout"] = timeout
        self.calls.append(body)
        answer = {"id": "1"}
        if body.get("method") == "GET":
            answer = self.member(body["endpoint"])
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.read.return_value = json.dumps({"response": answer}).encode("utf-8")
        return resp

    def reads(self):
        return [c for c in self.calls if c.get("method") == "GET"]

    def texts(self):
        return [
            c["payload"]["text"]
            for c in self.calls
            if c.get("method") == "POST" and c["payload"].get("type") == "message"
        ]


def _guard_activity(conversation, conversation_type, text="hi", **sender):
    sender = sender or {"id": _GUARD_USER, "aadObjectId": _GUARD_AAD}
    conv = {"id": conversation, "tenantId": _GUARD_TENANT}
    if conversation_type:
        conv["conversationType"] = conversation_type
    return {
        "type": "message",
        "id": f"act-{next(_GUARD_ACTIVITY_IDS)}",
        "text": text,
        "serviceUrl": _GUARD_SERVICE_URL,
        "conversation": conv,
        "from": sender,
    }


def _guard_again(activity):
    """The same message as a new activity: ``activity`` under an id of its own."""
    return dict(activity, id=f"act-{next(_GUARD_ACTIVITY_IDS)}")


class _TeamsGuardCase(unittest.IsolatedAsyncioTestCase):
    """An adapter of an install with a tenant set and every user allowed,
    over a relay stand-in."""

    def setUp(self):
        super().setUp()
        self._saved_env = {key: os.environ.get(key) for key in _TEAMS_ENV_KEYS}
        for key in _TEAMS_ENV_KEYS:
            os.environ.pop(key, None)
        os.environ["TEAMS_RELAY_URL"] = "http://127.0.0.1:8642"
        os.environ["TEAMS_TENANT_ID"] = _GUARD_TENANT
        os.environ["TEAMS_ALLOW_ALL_USERS"] = "true"

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        super().tearDown()

    def _adapter(self, member):
        from gateway.platform_registry import PlatformRegistry

        teams_relay_patch.install()
        adapter = PlatformRegistry().create_adapter("teams", config={"extra": {"adaptive_cards": False}})
        self.handled: list[str] = []
        adapter.set_handler(lambda c, t, m: self.handled.append(t))
        relay = _GuardRelay(member)
        patcher = mock.patch("urllib.request.OpenerDirector.open", side_effect=relay.open)
        patcher.start()
        self.addCleanup(patcher.stop)
        return adapter, relay

    @staticmethod
    def _of_tenant(same):
        return lambda endpoint: {"id": _GUARD_USER, "aadObjectId": _GUARD_AAD, "sameTenant": same}


class TestTeamsSenderTenant(_TeamsGuardCase):
    """Where every user is allowed, the sender's own tenant is read, as the
    A2A gateway's Teams adapter reads it (a2a/gateway/teams_tenant_test.go)."""

    async def test_same_tenant_sender_is_served_on_one_read(self):
        thread = _GUARD_CHANNEL + ";messageid=1700000000000"
        for name, conversation, kind, asked in (
            ("channel", thread, "channel", _GUARD_CHANNEL),
            ("group chat", _GUARD_GROUP_CHAT, "groupChat", _GUARD_GROUP_CHAT),
        ):
            with self.subTest(name):
                adapter, relay = self._adapter(self._of_tenant(True))
                for n in range(3):
                    await adapter._process_activity(_guard_activity(conversation, kind, text=f"hi {n}"))
                self.assertEqual(self.handled, ["hi 0", "hi 1", "hi 2"])
                reads = relay.reads()
                self.assertEqual(len(reads), 1, reads)
                timeout = reads[0].pop("_timeout")
                self.assertEqual(timeout, getattr(teams_relay_patch, _GUARD_TIMEOUT_ATTR))
                # The read carries its address and nothing else: a thread asks its channel.
                self.assertEqual(
                    reads[0],
                    {
                        "serviceUrl": _GUARD_SERVICE_URL,
                        "endpoint": f"v3/conversations/{asked}/members/{_GUARD_USER}",
                        "method": "GET",
                    },
                )
                self.assertEqual(relay.texts(), [])

    async def test_other_tenant_sender_gets_no_turn_and_one_notice(self):
        thread = _GUARD_CHANNEL + ";messageid=1700000000000"
        for name, conversation, kind in (
            ("channel", thread, "channel"),
            ("group chat", _GUARD_GROUP_CHAT, "groupChat"),
        ):
            with self.subTest(name):
                adapter, relay = self._adapter(self._of_tenant(False))
                for _ in range(3):
                    await adapter._process_activity(_guard_activity(conversation, kind))
                self.assertEqual(self.handled, [])
                self.assertEqual(len(relay.reads()), 1)
                self.assertEqual(
                    relay.texts(),
                    [
                        "⛔ I only take asks from members of this organization, and your account "
                        "belongs to another one, so I can't answer you here. "
                        f"Your user id is {_GUARD_AAD}. To be admitted, ask an admin of this "
                        "install to add it to its allowed Teams users."
                    ],
                )
                # One line where they wrote, and no typing indicator for a refused sender.
                posts = [c for c in relay.calls if c.get("method") == "POST"]
                self.assertEqual([c["endpoint"] for c in posts], [f"v3/conversations/{conversation}/activities"])
                self.assertNotIn(_GUARD_TENANT, json.dumps(posts))

    async def test_other_tenant_notice_is_per_sender_and_conversation(self):
        adapter, relay = self._adapter(self._of_tenant(False))
        other = {"id": "29:2xyz", "aadObjectId": "aad-2xyz"}
        await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"))
        await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat", **other))
        await adapter._process_activity(_guard_activity(_GUARD_CHANNEL, "channel"))
        await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"))
        self.assertEqual(self.handled, [])
        self.assertEqual(len(relay.texts()), 3)
        self.assertEqual(len(relay.reads()), 3)

    async def test_other_tenant_notice_without_an_object_id_names_no_id(self):
        adapter, relay = self._adapter(self._of_tenant(False))
        await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat", id=_GUARD_USER))
        self.assertEqual(self.handled, [])
        self.assertEqual(relay.texts(), [teams_relay_patch.TEAMS_FOREIGN_NOTICE_TEXT])
        self.assertNotIn(_GUARD_USER, relay.texts()[0])

    async def test_unreadable_sender_gets_no_turn_and_no_notice(self):
        def refused(endpoint):
            raise urllib.error.HTTPError("http://relay", 400, "Bad Request", {}, None)

        def unreachable(endpoint):
            raise urllib.error.URLError("connection refused")

        for name, member in (
            ("no flag", lambda endpoint: {"id": _GUARD_USER}),
            ("a flag that is not a boolean", lambda endpoint: {"sameTenant": "true"}),
            ("not an object", lambda endpoint: ["sameTenant"]),
            ("the relay refuses the read", refused),
            ("the relay does not answer", unreachable),
        ):
            with self.subTest(name):
                adapter, relay = self._adapter(member)
                with self.assertLogs("teams-relay-patch", level="WARNING") as logs:
                    for _ in range(2):
                        await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"))
                self.assertEqual(self.handled, [])
                self.assertEqual(relay.texts(), [])
                # Nothing is posted, the typing indicator included.
                self.assertEqual([c for c in relay.calls if c.get("method") != "GET"], [])
                # A failed read is never kept: each message asks again.
                self.assertEqual(len(relay.reads()), 2)
                self.assertEqual(len(logs.records), 2)
                self.assertIn(_GUARD_AAD, logs.output[0])

    async def test_a_sender_read_that_never_answers_refuses(self):
        import threading

        release = threading.Event()
        self.addCleanup(release.set)

        def never(endpoint):
            release.wait(_TYPING_WORKER_WAIT_SECONDS)
            return {"sameTenant": True}

        adapter, relay = self._adapter(never)
        with mock.patch.object(teams_relay_patch, _GUARD_TIMEOUT_ATTR, _GUARD_SHORT_TIMEOUT_SECONDS):
            with self.assertLogs("teams-relay-patch", level="WARNING"):
                await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"))
        self.assertEqual(self.handled, [])
        self.assertEqual(relay.texts(), [])
        release.set()

    async def test_a_sender_id_that_cannot_be_read_refuses_without_a_call(self):
        for member in ("29:1/abc", "29:1 abc", "29:1?abc", "29:1#abc", "29:1%2fabc", "29:1\\abc"):
            with self.subTest(member):
                adapter, relay = self._adapter(self._of_tenant(True))
                with self.assertLogs("teams-relay-patch", level="WARNING"):
                    await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat", id=member))
                self.assertEqual(self.handled, [])
                self.assertEqual(relay.calls, [])

    async def test_a_sender_without_a_bot_framework_id_is_read_by_the_object_id(self):
        adapter, relay = self._adapter(self._of_tenant(True))
        await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat", aadObjectId=_GUARD_AAD))
        self.assertEqual(self.handled, ["hi"])
        self.assertEqual(
            [c["endpoint"] for c in relay.reads()],
            [f"v3/conversations/{_GUARD_GROUP_CHAT}/members/{_GUARD_AAD}"],
        )

    async def test_a_sender_read_without_a_service_url_uses_the_conversations(self):
        regional = "https://smba.trafficmanager.net/emea/"
        adapter, relay = self._adapter(self._of_tenant(True))
        adapter._service_urls[_GUARD_GROUP_CHAT] = regional
        activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
        del activity["serviceUrl"]
        await adapter._process_activity(activity)
        self.assertEqual(self.handled, ["hi"])
        self.assertEqual([c["serviceUrl"] for c in relay.reads()], [regional])
        # With none remembered either, the default.
        await adapter._process_activity(
            dict(_guard_again(activity), conversation={"id": _GUARD_CHANNEL, "tenantId": _GUARD_TENANT})
        )
        self.assertEqual(relay.reads()[-1]["serviceUrl"], teams_relay_patch.default_service_url())

    async def test_a_notice_without_a_service_url_goes_where_the_read_went(self):
        regional = "https://smba.trafficmanager.net/emea/"
        adapter, relay = self._adapter(self._of_tenant(False))
        adapter._service_urls[_GUARD_GROUP_CHAT] = regional
        activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
        del activity["serviceUrl"]
        await adapter._process_activity(activity)
        self.assertEqual(self.handled, [])
        self.assertEqual(len(relay.texts()), 1)
        # The read and the notice, both through the conversation's remembered URL.
        self.assertEqual([(c["method"], c["serviceUrl"]) for c in relay.calls], [("GET", regional), ("POST", regional)])

    async def test_the_sender_is_checked_where_the_conversation_type_is_absent(self):
        adapter, relay = self._adapter(self._of_tenant(False))
        await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, ""))
        self.assertEqual(self.handled, [])
        self.assertEqual(len(relay.reads()), 1)

    async def test_the_senders_tenant_is_not_read_where_it_is_not_needed(self):
        def personal(adapter):
            return _guard_activity("a:1personal", "personal")

        def personal_in_another_case(adapter):
            return _guard_activity("a:1personal", "Personal")

        def with_a_list(adapter):
            # The list admits by the Bot Framework id, so only allow-all being
            # off keeps the read away (the object-id exemption does not apply).
            adapter.allow_all_users = False
            adapter.allowed_users = {_GUARD_USER}
            return _guard_activity(_GUARD_GROUP_CHAT, "groupChat")

        def no_tenant(adapter):
            adapter.configured_tenant_id = None
            return _guard_activity(_GUARD_GROUP_CHAT, "groupChat")

        def listed_object_id(adapter):
            # Listed beside allow-all, and sent in another letter case than the
            # list keeps: the install's own word.
            adapter.allowed_users = parse_allowed_users(_GUARD_AAD)
            return _guard_activity(_GUARD_GROUP_CHAT, "groupChat", id=_GUARD_USER, aadObjectId=_GUARD_AAD.upper())

        for arrange in (
            personal,
            personal_in_another_case,
            with_a_list,
            no_tenant,
            listed_object_id,
        ):
            with self.subTest(arrange.__name__):
                # Any read would say another tenant: being served shows none was made.
                adapter, relay = self._adapter(self._of_tenant(False))
                await adapter._process_activity(arrange(adapter))
                self.assertEqual(self.handled, ["hi"])
                self.assertEqual(relay.reads(), [])

    async def test_a_conversation_typed_personal_without_the_personal_id_is_read(self):
        # A personal chat has the type and the id's form both, as the gateway
        # takes it: the type alone, or a type the gateway does not fold to
        # "personal", exempts nobody.
        thread = _GUARD_CHANNEL + ";messageid=1700000000000"
        for name, conversation, kind, asked in (
            ("channel", _GUARD_CHANNEL, "personal", _GUARD_CHANNEL),
            ("channel thread", thread, "personal", _GUARD_CHANNEL),
            ("group chat", _GUARD_GROUP_CHAT, "Personal", _GUARD_GROUP_CHAT),
            ("personal id in another case", "A:1personal", "personal", "A:1personal"),
            ("padded type", "a:1personal", " personal ", "a:1personal"),
            ("another type", "a:1personal", "groupChat", "a:1personal"),
        ):
            with self.subTest(name):
                adapter, relay = self._adapter(self._of_tenant(False))
                await adapter._process_activity(_guard_activity(conversation, kind))
                self.assertEqual(self.handled, [])
                self.assertEqual(
                    [c["endpoint"] for c in relay.reads()],
                    [f"v3/conversations/{asked}/members/{_GUARD_USER}"],
                )

    async def test_a_thread_suffix_in_any_letter_case_asks_the_channel(self):
        # Bot Framework writes ";messageid=", Microsoft's deep links "messageId":
        # every spelling asks the channel, and the threads share one answer.
        suffixes = (";messageid=17", ";messageId=18", ";MESSAGEID=19", ";messageİd=20")
        for suffix in suffixes:
            with self.subTest(suffix):
                adapter, relay = self._adapter(self._of_tenant(True))
                await adapter._process_activity(_guard_activity(_GUARD_CHANNEL + suffix, "channel"))
                self.assertEqual(self.handled, ["hi"])
                self.assertEqual(
                    [c["endpoint"] for c in relay.reads()],
                    [f"v3/conversations/{_GUARD_CHANNEL}/members/{_GUARD_USER}"],
                )
        adapter, relay = self._adapter(self._of_tenant(False))
        for suffix in suffixes:
            await adapter._process_activity(_guard_activity(_GUARD_CHANNEL + suffix, "channel"))
        self.assertEqual(self.handled, [])
        self.assertEqual(len(relay.reads()), 1)
        self.assertEqual(len(relay.texts()), 1)

    async def test_the_thread_cut_counts_the_ids_own_characters(self):
        # "İ" (U+0130) lowers to two characters, so an index into the lowered
        # id cuts one character late: the read would keep the ";".
        channel = "19:İİ@thread.tacv2"
        adapter, relay = self._adapter(self._of_tenant(True))
        await adapter._process_activity(_guard_activity(channel + ";messageId=17", "channel"))
        self.assertEqual(self.handled, ["hi"])
        self.assertEqual(
            [c["endpoint"] for c in relay.reads()],
            [f"v3/conversations/{channel}/members/{_GUARD_USER}"],
        )

    def test_thread_token_index_is_the_gateways(self):
        # The cases of TestTeamsThreadTokenIndex (a2a/gateway/teams_test.go),
        # counted in characters where Go counts bytes.
        for name, conversation, head in (
            ("no marker", "19:abc@thread.tacv2", None),
            ("empty id", "", None),
            ("shorter than the marker", ";message", None),
            ("lower-case marker", "19:abc@thread.tacv2;messageid=17", "19:abc@thread.tacv2"),
            ("mixed-case marker", "19:abc@thread.tacv2;MessageId=17", "19:abc@thread.tacv2"),
            ("upper-case marker", "19:abc@thread.tacv2;MESSAGEID=17", "19:abc@thread.tacv2"),
            ("two markers", "19:a;messageId=1;messageid=2", "19:a"),
            ("marker at the very end", "19:abc;messageid=", "19:abc"),
            ("marker only", ";messageid=", ""),
            ("a character before the marker whose lower case is longer", "19:İ@thread.tacv2;messageId=17", "19:İ@thread.tacv2"),
            ("the marker's i as U+0130", "19:abc;messageİd=17", "19:abc"),
        ):
            with self.subTest(name):
                at = teams_relay_patch.thread_token_index(conversation)
                if head is None:
                    self.assertEqual(at, -1)
                else:
                    self.assertEqual((at, conversation[:at]), (len(head), head))

    async def test_a_listed_bot_framework_id_is_still_read(self):
        # The exemption takes the Entra object id alone, as the gateway's does.
        adapter, relay = self._adapter(self._of_tenant(False))
        adapter.allowed_users = {_GUARD_USER}
        await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"))
        self.assertEqual(self.handled, [])
        self.assertEqual(len(relay.reads()), 1)

    async def test_the_senders_tenant_is_kept_for_its_ttl(self):
        ttl = teams_relay_patch.TEAMS_SENDER_TENANT_TTL_SECONDS
        self.assertEqual(ttl, 300)
        for same in (True, False):
            with self.subTest(same=same):
                adapter, relay = self._adapter(self._of_tenant(same))
                clock = [1000.0]
                adapter._now = lambda: clock[0]
                activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
                await adapter._process_activity(activity)
                clock[0] += ttl - 1
                await adapter._process_activity(_guard_again(activity))
                self.assertEqual(len(relay.reads()), 1)
                clock[0] += 1
                await adapter._process_activity(_guard_again(activity))
                self.assertEqual(len(relay.reads()), 2)
                self.assertEqual(len(self.handled), 3 if same else 0)
                # The notice's memory does not expire with the answer.
                self.assertEqual(len(relay.texts()), 0 if same else 1)

    async def test_an_expired_answer_is_not_served_when_the_new_read_fails(self):
        answers = [{"sameTenant": True}, {"id": _GUARD_USER}]
        adapter, relay = self._adapter(lambda endpoint: answers[min(len(relay.reads()), len(answers)) - 1])
        clock = [1000.0]
        adapter._now = lambda: clock[0]
        activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
        await adapter._process_activity(activity)
        self.assertEqual(self.handled, ["hi"])
        clock[0] += teams_relay_patch.TEAMS_SENDER_TENANT_TTL_SECONDS
        with self.assertLogs("teams-relay-patch", level="WARNING"):
            await adapter._process_activity(_guard_again(activity))
        # The kept same-tenant answer is too old to serve, and the read that
        # would replace it carries no flag: no turn.
        self.assertEqual(len(relay.reads()), 2)
        self.assertEqual(self.handled, ["hi"])
        self.assertEqual(relay.texts(), [])

    async def test_a_notice_post_that_never_answers_does_not_hold_the_loop(self):
        import threading
        import time

        served = {"id": "29:2xyz", "aadObjectId": "aad-2xyz"}
        adapter, relay = self._adapter(
            lambda endpoint: {"sameTenant": endpoint.endswith("/" + served["id"])}
        )
        release = threading.Event()
        self.addCleanup(release.set)
        answer = relay.open
        notice_timeouts: list[float] = []

        def stalled_notice(req, timeout=None):
            body = json.loads(req.data)
            if body.get("method") == "POST" and body["payload"].get("type") == "message":
                # A broker that never answers: the request ends at its own
                # timeout, as a socket's does, when that comes first.
                notice_timeouts.append(timeout)
                if not release.wait(min(timeout, _TYPING_WORKER_WAIT_SECONDS)) and timeout <= _TYPING_WORKER_WAIT_SECONDS:
                    raise TimeoutError("timed out")
            return answer(req, timeout=timeout)

        started = time.monotonic()
        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=stalled_notice),
            mock.patch.object(teams_relay_patch, _GUARD_NOTICE_TIMEOUT_ATTR, _GUARD_SHORT_TIMEOUT_SECONDS),
        ):
            with self.assertLogs("teams-relay-patch", level="WARNING") as logs:
                await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"))
            # The bound is on the request itself, so the worker thread ends with it.
            self.assertEqual(notice_timeouts, [_GUARD_SHORT_TIMEOUT_SECONDS])
            self.assertLess(time.monotonic() - started, _TYPING_WORKER_WAIT_SECONDS)
            self.assertTrue(any("Could not tell" in line for line in logs.output), logs.output)
            # The loop takes the next activity, and the refused sender is not told again.
            await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat", **served))
            self.assertEqual(self.handled, ["hi"])
            await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"))
            release.set()
        self.assertEqual(self.handled, ["hi"])
        self.assertEqual(len(notice_timeouts), 1)
        self.assertEqual(teams_relay_patch.TEAMS_FOREIGN_NOTICE_TIMEOUT_SECONDS, 5)

    async def test_the_senders_tenant_memory_evicts_the_oldest(self):
        adapter, relay = self._adapter(self._of_tenant(True))
        with mock.patch.object(teams_relay_patch, "TEAMS_SENDER_TENANT_CACHE_MAX", 2):
            for user in ("29:a", "29:b", "29:c", "29:b", "29:a"):
                await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat", id=user))
        self.assertEqual(len(adapter._sender_tenants), 2)
        # a, b, c are read; c's arrival evicted a, so a is read again and b is not.
        self.assertEqual(
            [c["endpoint"].rsplit("/", 1)[1] for c in relay.reads()],
            ["29:a", "29:b", "29:c", "29:a"],
        )

    async def test_the_foreign_notice_memory_is_bounded(self):
        adapter, relay = self._adapter(self._of_tenant(False))
        with mock.patch.object(teams_relay_patch, "TEAMS_FOREIGN_NOTICES_MAX", 2):
            for user in ("29:a", "29:b", "29:c"):
                await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat", id=user))
        self.assertLessEqual(len(adapter._foreign_noticed), 2)
        self.assertEqual(len(relay.texts()), 3)

    async def test_a_failed_notice_is_logged_and_not_retried(self):
        adapter, relay = self._adapter(self._of_tenant(False))
        answer = relay.open

        def failing_post(req, timeout=None):
            if json.loads(req.data).get("method") == "POST":
                raise urllib.error.URLError("connection refused")
            return answer(req, timeout=timeout)

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=failing_post):
            with self.assertLogs("teams-relay-patch", level="WARNING"):
                await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"))
        await adapter._process_activity(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"))
        self.assertEqual(self.handled, [])
        self.assertEqual(relay.texts(), [])

    def test_the_notice_and_the_bounds_are_the_gateways(self):
        # The A2A gateway's Teams adapter refuses the same sender with the same
        # words and bounds; its constants are read from the Go source.
        source = _GUARD_GATEWAY_SOURCE.read_text(encoding="utf-8")

        def go_string(name):
            import re

            match = re.search(rf"^\t{name}\s*=\s*((?:\"(?:[^\"\\\n]|\\.)*\"(?:\s*\+\s*)?)+)$", source, re.MULTILINE)
            self.assertIsNotNone(match, name)
            return "".join(json.loads(part) for part in re.findall(r"\"(?:[^\"\\\n]|\\.)*\"", match.group(1)))

        def go_literal(name, source=source):
            import re

            match = re.search(rf"^(?:var |\t){name}\s*=\s*(.+)$", source, re.MULTILINE)
            self.assertIsNotNone(match, name)
            return match.group(1).strip()

        self.assertEqual(teams_relay_patch.TEAMS_FOREIGN_NOTICE_TEXT, go_string("teamsForeignNoticeText"))
        self.assertEqual(
            teams_relay_patch.TEAMS_FOREIGN_NOTICE_ID_TEXT.format(user="%s"),
            go_string("teamsForeignNoticeIDText"),
        )
        self.assertEqual(teams_relay_patch.TEAMS_FOREIGN_NOTICE_ENTRY_TEXT, go_string("teamsForeignNoticeEntryText"))
        self.assertEqual(go_literal("teamsSenderTenantTTL"), "5 * time.Minute")
        self.assertEqual(teams_relay_patch.TEAMS_SENDER_TENANT_TTL_SECONDS, 5 * 60)
        self.assertEqual(teams_relay_patch.TEAMS_SENDER_TENANT_CACHE_MAX, int(go_literal("teamsSenderTenantCap")))
        self.assertEqual(teams_relay_patch.TEAMS_FOREIGN_NOTICES_MAX, int(go_literal("teamsForeignNoticesCap")))
        # The read's bound is the gateway's members-read budget, which lives in teams.go.
        self.assertEqual(go_literal("teamsSenderTenantTimeout"), "teamsRosterTimeout")
        self.assertEqual(
            go_literal("teamsRosterTimeout", _GUARD_GATEWAY_TEAMS_SOURCE.read_text(encoding="utf-8")),
            "5 * time.Second",
        )
        self.assertEqual(teams_relay_patch.TEAMS_SENDER_TENANT_TIMEOUT_SECONDS, 5)


class TestTeamsRepeatedActivity(_TeamsGuardCase):
    """An activity delivered twice is handled once, as the A2A gateway's Teams
    adapter handles it (seenLocked in a2a/gateway/teams.go)."""

    async def test_a_repeated_id_is_handled_once(self):
        adapter, relay = self._adapter(self._of_tenant(True))
        activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
        await adapter._process_activity(activity)
        calls = list(relay.calls)
        with self.assertLogs("teams-relay-patch", level="INFO") as logs:
            await adapter._process_activity(dict(activity))
        self.assertEqual(self.handled, ["hi"])
        # The repeat reaches the relay for nothing: no read, no typing indicator, no post.
        self.assertEqual(relay.calls, calls)
        self.assertEqual(
            [(r.levelname, r.getMessage()) for r in logs.records],
            [("INFO", f"Ignoring a repeated Teams activity: id={activity['id']}")],
        )

    async def test_different_ids_are_both_handled(self):
        adapter, _ = self._adapter(self._of_tenant(True))
        activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
        await adapter._process_activity(activity)
        await adapter._process_activity(_guard_again(activity))
        self.assertEqual(self.handled, ["hi", "hi"])

    async def test_an_activity_without_an_id_is_never_a_repeat(self):
        for name, change in (
            ("absent", lambda a: a.pop("id")),
            ("empty", lambda a: a.update(id="")),
            ("null", lambda a: a.update(id=None)),
        ):
            with self.subTest(name):
                adapter, _ = self._adapter(self._of_tenant(True))
                activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
                change(activity)
                for _ in range(3):
                    await adapter._process_activity(dict(activity))
                self.assertEqual(self.handled, ["hi", "hi", "hi"])
                self.assertEqual(adapter._seen_activities, {})

    async def test_the_seen_ids_evict_the_oldest_at_the_cap(self):
        go = _GUARD_GATEWAY_TEAMS_SOURCE.read_text(encoding="utf-8")
        cap = re.search(r"^\s*teamsSeenCap\s*=\s*(\d+)$", go, re.MULTILINE)
        self.assertEqual(teams_relay_patch.TEAMS_SEEN_ACTIVITIES_MAX, 2048)
        self.assertEqual(teams_relay_patch.TEAMS_SEEN_ACTIVITIES_MAX, int(cap.group(1)))
        adapter, _ = self._adapter(self._of_tenant(True))
        first, second, third = (_guard_activity(_GUARD_GROUP_CHAT, "groupChat", text=t) for t in ("1", "2", "3"))
        with mock.patch.object(teams_relay_patch, "TEAMS_SEEN_ACTIVITIES_MAX", 2):
            for activity in (first, second, third):
                await adapter._process_activity(activity)
            self.assertEqual(list(adapter._seen_activities), [second["id"], third["id"]])
            # The two kept are repeats; the evicted one is taken again, which evicts the next oldest.
            for activity in (second, third, first):
                await adapter._process_activity(activity)
            self.assertEqual(self.handled, ["1", "2", "3", "1"])
            self.assertEqual(list(adapter._seen_activities), [third["id"], first["id"]])

    async def test_a_repeat_makes_no_second_member_read(self):
        # A failed read is never kept, so only the repeat check stops the second read.
        adapter, relay = self._adapter(lambda endpoint: {"id": _GUARD_USER})
        activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
        with self.assertLogs("teams-relay-patch", level="WARNING"):
            await adapter._process_activity(activity)
            await adapter._process_activity(dict(activity))
        self.assertEqual(len(relay.reads()), 1)
        self.assertEqual(self.handled, [])
        # A new activity from the same sender is read again.
        with self.assertLogs("teams-relay-patch", level="WARNING"):
            await adapter._process_activity(_guard_again(activity))
        self.assertEqual(len(relay.reads()), 2)

    async def test_a_repeat_makes_no_second_notice(self):
        # The notice to a sender off the allowlist has no memory of its own.
        adapter, relay = self._adapter(self._of_tenant(True))
        adapter.allow_all_users = False
        adapter.allowed_users = {"someone-else"}
        activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
        await adapter._process_activity(activity)
        await adapter._process_activity(dict(activity))
        self.assertEqual(relay.texts(), ["Sorry, you are not authorized to interact with this platform agent."])
        self.assertEqual(self.handled, [])
        await adapter._process_activity(_guard_again(activity))
        self.assertEqual(len(relay.texts()), 2)

    async def test_a_refused_activity_is_not_remembered(self):
        # An activity the tenant or serviceUrl check refuses leaves no id behind.
        adapter, _ = self._adapter(self._of_tenant(True))
        foreign = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
        foreign["conversation"]["tenantId"] = "tenant-other"
        elsewhere = dict(_guard_activity(_GUARD_GROUP_CHAT, "groupChat"), serviceUrl="https://example.com/")
        with self.assertLogs("teams-relay-patch", level="WARNING"):
            await adapter._process_activity(foreign)
            await adapter._process_activity(elsewhere)
        self.assertEqual(adapter._seen_activities, {})

    async def test_an_activity_whose_handling_failed_is_taken_again(self):
        adapter, _ = self._adapter(self._of_tenant(True))
        activity = _guard_activity(_GUARD_GROUP_CHAT, "groupChat")
        outcomes = [RuntimeError("boom"), None]

        def handler(conversation, text, metadata):
            outcome = outcomes.pop(0)
            if outcome is not None:
                raise outcome
            self.handled.append(text)

        adapter.set_handler(handler)
        settled = []

        def relay_open(req, timeout=None):
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            answer = {"response": {"id": _GUARD_USER, "sameTenant": True}}
            if req.full_url.endswith("/v1/chat/teams/events") and req.get_method() == "GET":
                # The relay delivers the activity, and again after its nack.
                adapter._running = not settled
                answer = {"event": {"receipt": "r-1", "event": activity}}
            elif "/v1/chat/teams/events/" in req.full_url:
                settled.append(req.full_url.rsplit("/", 1)[-1])
            resp.read.return_value = json.dumps(answer).encode("utf-8")
            return resp

        adapter._running = True
        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=relay_open),
            mock.patch("teams_relay_patch.asyncio.sleep", new=mock.AsyncMock()),
            self.assertLogs("teams-relay-patch", level="WARNING"),
        ):
            await adapter._relay_loop()
        self.assertEqual(settled, ["nack", "ack"])
        self.assertEqual(self.handled, ["hi"])
        self.assertEqual(list(adapter._seen_activities), [activity["id"]])


if __name__ == "__main__":
    unittest.main()
