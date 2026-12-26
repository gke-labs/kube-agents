"""Host tests for the KAGE_SLACK_UX incident-triage patch. No Hermes install required.

Run: python3 -m pytest deploy/docker/patches/test_slack_ux_incident.py

The notifier fixture is ``_send_event`` as ``apply_kanban_progress_lines``
leaves it, which is where the anchor lives. With the flag off the patched
call site hands ``_progress_deliver`` the notifier's own adapter, which is the
flag-off identity for this surface. The runtime is driven with a stub adapter
and a routing database written the way ``session_kv_server`` writes it.
"""

import asyncio
import json
import os
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[2] / "agents" / "platform" / "scripts"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(SCRIPTS))

import slack_presenter as presenter

import apply_slack_ux_incident as applier
import kanban_notifier
import slack_ux_clicks as clicks
import slack_ux_incident as runtime
from apply_kanban_progress_lines import SEND_PATCHED
import kanban_progress_lines

CHANNEL = "C0KAGE"
ALERT_TS = "1700000000.000100"
LOGS_URL = "https://console.cloud.google.com/logs/query;query=x"
WORKLOADS_URL = "https://console.cloud.google.com/kubernetes/workload/overview"

REPORT = (
    "## What's wrong\n\n"
    "payments-api in seeded-debug keeps crashing: secret payments-db-creds has been missing since 14:02. "
    "Nothing else changed.\n\n"
    "## Why\n\n"
    "- The container exits reading `payments-db-creds`, which **no longer exists**.\n\n"
    "## What to do\n\n"
    "- **Option A (Roll back to 14:02):** Revert the Deployment to revision 7.\n"
    "- **Option B (Restore the secret):** Recreate payments-db-creds from the GitOps repo.\n"
    "- ✅ **Recommended: Option B** — it fixes the cause rather than hiding it.\n"
    "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with the recommended fix, "
    "or name one directly with **'apply Option A'** / **'apply Option B'**.\n\n"
    f"🔗 [GKE Workloads]({WORKLOADS_URL}) | [Cloud Logs]({LOGS_URL})\n"
)

SINGLE = (
    "## What's wrong\n\nThe quota for n2 CPUs in us-central1 is exhausted.\n\n"
    "## Why\n\n- Scale-up fails with QUOTA_EXCEEDED.\n\n"
    "## What to do\n\n"
    "- **Proposed fix (Lower the node pool max):** Set max nodes to 4 in the GitOps repo.\n"
    "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with this fix.\n"
)

DRIFT = (
    "## What's wrong\n\n"
    "checkout-gateway's autoscaler on seeded-b was changed outside Git.\n\n"
    "maxReplicas went from 10 to 3 at 13:38 (ops-oncall@). Nothing is failing yet, but it can't scale past 3 "
    "under load.\n\n"
    "## Why\n\n"
    "```diff\n- maxReplicas: 10\n+ maxReplicas: 3\n```\n\n"
    "- The live HPA has `maxReplicas: 3`; the GitOps manager last set 10.\n\n"
    "## What to do\n\n"
    "- **Option A (Put Git's version back):** Re-sync the HPA to the manifest in Git.\n"
    "- **Option B (Keep it · update Git):** Change maxReplicas to 3 in the manifest.\n"
    "- ✅ **Recommended: Option A** — 3 replicas cannot absorb peak load.\n"
    "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with the recommended fix, "
    "or name one directly with **'apply Option A'** / **'apply Option B'**.\n"
)
DRIFT_DETAIL = "maxReplicas went from 10 to 3 at 13:38 (ops-oncall@). Nothing is failing yet, but it can't scale past 3 under load."

NOTIFIER = '''\
"""Fixture standing in for gateway/kanban_watchers_notifier.py after apply_kanban_progress_lines."""
calls = []


async def _progress_deliver(runner, adapter, sub, kind, ev, msg, metadata, header, board, title=None):
    calls.append(adapter)


class Watcher:
    def __init__(self, adapter, task, sub):
        self.runner = object()
        self.adapter = adapter
        self.task = task
        self.sub = sub
        self.platform_str = "slack"
        self.progress_header = ""
        self.board_slug = "default"
        self.title = "t1"

    async def _send_event(self, ev, msg):
        sub, adapter = self.sub, self.adapter
        metadata = {}
''' + SEND_PATCHED


class _Client:
    def __init__(self, log, fail=False):
        self.log = log
        self.fail = fail

    async def chat_update(self, **kwargs):
        if self.fail:
            raise RuntimeError("message_not_found")
        self.log.append(("chat_update", kwargs))


class _Adapter:
    def __init__(self, fail_update=False):
        self.log = []
        self.fail_update = fail_update
        self.name = "slack-adapter"

    def _client_for(self, chat_id, metadata):
        self.client_metadata = metadata
        return _Client(self.log, self.fail_update)

    async def send(self, chat_id, content, metadata=None):
        self.log.append(("send", chat_id, content, metadata))
        return SimpleNamespace(success=True, message_id="1700000000.000900")


def _texts(block):
    return "".join(e.get("text", "") for s in block["elements"] for e in s["elements"])


def _render_blocks(markdown, mrkdwn_fn=None):
    """Stands in for block_kit.render_blocks: one section per paragraph, a ``---`` paragraph a divider."""
    fmt = mrkdwn_fn or (lambda s: s)
    return [
        {"type": "divider"} if p == "---" else {"type": "section", "text": {"type": "mrkdwn", "text": fmt(p)}}
        for p in markdown.split("\n\n") if p
    ]


BLOCK_KIT = SimpleNamespace(render_blocks=_render_blocks, sanitize_blocks=lambda blocks: blocks)


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        runtime._edited.clear()
        self.block_kit = mock.patch.object(runtime, "_load_block_kit", return_value=BLOCK_KIT)
        self.block_kit.start()
        self.addCleanup(self.block_kit.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "session_kv.db")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE session_metadata (session_id TEXT PRIMARY KEY, metadata TEXT)")
            conn.execute(
                "CREATE TABLE incidents (chat_id TEXT NOT NULL, thread_id TEXT NOT NULL, report TEXT, "
                "PRIMARY KEY (chat_id, thread_id))"
            )
            conn.commit()
        self.route("k8s-evt-0000abcd", "slack", CHANNEL, ALERT_TS)
        gateway = types.ModuleType("gateway")
        self.modules = mock.patch.dict(
            sys.modules, {"gateway": gateway, "gateway.kanban_notifier": kanban_notifier}
        )
        self.modules.start()
        self.env = mock.patch.dict(os.environ, {"KAGE_SLACK_UX": "1", "SESSION_KV_DB_PATH": self.db})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.modules.stop()
        self.tmp.cleanup()

    def route(self, session_id, platform, chat_id, thread_id):
        meta = {"platform": platform, "chat_id": chat_id, "thread_id": thread_id}
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT OR REPLACE INTO session_metadata VALUES (?, ?)", (session_id, json.dumps(meta)))
            conn.commit()

    def wrap(self, adapter, platform="slack", kind="completed", result=REPORT, thread=ALERT_TS):
        return runtime.adapter_for(
            adapter, platform, SimpleNamespace(kind=kind), SimpleNamespace(result=result),
            {"chat_id": CHANNEL, "thread_id": thread},
        )

    def deliver(self, adapter, result=REPORT):
        wrapped = self.wrap(adapter, result=result)
        self.assertIsNot(wrapped, adapter)
        res = asyncio.run(wrapped.send(CHANNEL, "the report", metadata={"thread_id": ALERT_TS}))
        return wrapped, res

    def test_flag_on_the_patched_notifier_edits_the_alert_through_the_real_deliver(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "gateway").mkdir()
            (root / applier.RELATIVE).write_text(NOTIFIER)
            applier.apply(root)
            patched = (root / applier.RELATIVE).read_text()
        namespace = {}
        with mock.patch.dict(sys.modules, {"gateway.slack_ux_incident": runtime}):
            exec(compile(patched, "notifier", "exec"), namespace)  # noqa: S102 — the fixture under test
        namespace["_progress_deliver"] = kanban_progress_lines.deliver
        adapter = _Adapter()
        sub = {"chat_id": CHANNEL, "thread_id": ALERT_TS, "task_id": "t1", "platform": "slack"}
        watcher = namespace["Watcher"](adapter, SimpleNamespace(result=REPORT), sub)
        watcher.runner = SimpleNamespace()  # the real deliver keeps its rolling-message map on it
        asyncio.run(watcher._send_event(SimpleNamespace(kind="completed", id=1), "the report"))
        self.assertEqual([e[0] for e in adapter.log], ["chat_update"])
        self.assertEqual(adapter.log[0][1]["ts"], ALERT_TS)

    def test_a_proposed_fix_beside_lettered_options_keeps_the_threaded_reply(self):
        report = REPORT.replace("- ✅ **Recommended", "- **Proposed fix (Restart):** Restart the pods.\n- ✅ **Recommended")
        self.assertIsNone(runtime.parse_triage(report))

    def test_a_proposed_fix_in_another_shape_beside_lettered_options_keeps_the_threaded_reply(self):
        for shape in (
            "- **Proposed fix** (Restart): Restart the pods.",
            "+ **Proposed fix (Restart)**: Restart the pods.",
            "1. **Proposed fix (Restart):** Restart the pods.",
            "**Proposed fix (Restart):** Restart the pods.",
            "- **proposed fix (Restart)**: Restart the pods.",
            "- **PROPOSED FIX (Restart)**: Restart the pods.",
            "- **Proposed fix:** Restart the pods.",
            "### Proposed fix\nRestart the pods.",
            "```\n- **Proposed fix (Restart):** Restart the pods.\n```",
        ):
            with self.subTest(shape=shape):
                report = REPORT.replace("- ✅ **Recommended", shape + "\n\n- ✅ **Recommended")
                self.assertIsNone(runtime.parse_triage(report))

    def test_two_proposed_fixes_without_options_keep_the_threaded_reply(self):
        for second in (
            "- **Proposed fix (Raise the quota):** Request 64 more CPUs.\n",
            "- **Proposed fix:** Request 64 more CPUs.\n",
            "- **proposed fix (Raise the quota):** Request 64 more CPUs.\n",
        ):
            with self.subTest(second=second):
                report = SINGLE.replace("- **To authorize:**", second + "- **To authorize:**")
                self.assertIsNone(runtime.parse_triage(report))

    def test_an_option_title_keeps_its_in_word_double_markers(self):
        triage = runtime.parse_triage(REPORT.replace("Roll back to 14:02", "Set DB__HOST and DB__PORT"))
        self.assertEqual(triage["choices"][0][:2], ("Set DB__HOST and DB__PORT", "apply Option A"))
        self.assertEqual(triage["titles"][0], "Set DB__HOST and DB__PORT")

    def test_link_labels_are_plain_and_reach_the_fallback_text(self):
        report = REPORT.replace("[GKE Workloads]", "[**GKE Workloads**]")
        triage = runtime.parse_triage(report)
        self.assertEqual(triage["links"][0][0], "GKE Workloads")
        text = runtime.fallback_text(triage)
        self.assertIn("|GKE Workloads>", text)
        self.assertIn("|Cloud Logs>", text)

    def test_flag_off_returns_the_adapter(self):
        adapter = _Adapter()
        with mock.patch.dict(os.environ, {"KAGE_SLACK_UX": "0"}):
            self.assertIs(self.wrap(adapter), adapter)

    def test_only_a_triage_report_for_an_open_slack_alert_is_taken(self):
        adapter = _Adapter()
        self.assertIs(self.wrap(adapter, platform="google_chat"), adapter)
        self.assertIs(self.wrap(adapter, kind="gave_up"), adapter)
        self.assertIs(self.wrap(adapter, result="All pods healthy; nothing to do."), adapter)
        self.assertIs(self.wrap(adapter, thread="1700000000.000555"), adapter)

    def test_a_cron_report_thread_is_never_edited(self):
        adapter = _Adapter()
        self.route("cron-daily-audit", "slack", CHANNEL, "1700000000.000777")
        self.assertIs(self.wrap(adapter, thread="1700000000.000777"), adapter)

    def test_a_thread_that_already_has_a_report_keeps_the_reply(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT INTO incidents VALUES (?, ?, ?)", (CHANNEL, ALERT_TS, "first"))
            conn.commit()
        adapter = _Adapter()
        self.assertIs(self.wrap(adapter), adapter)

    def test_the_alert_is_edited_into_the_triage(self):
        adapter = _Adapter()
        wrapped, res = self.deliver(adapter)
        self.assertEqual([e[0] for e in adapter.log], ["chat_update"])
        update = adapter.log[0][1]
        self.assertEqual((update["channel"], update["ts"]), (CHANNEL, ALERT_TS))
        self.assertTrue(res.success)
        self.assertEqual(res.message_id, ALERT_TS)
        self.assertEqual(wrapped.name, "slack-adapter")

        headline, actions, fold = update["blocks"]
        self.assertEqual(
            _texts(headline),
            "payments-api in seeded-debug keeps crashing: secret payments-db-creds has been missing since 14:02.",
        )
        buttons = actions["elements"]
        self.assertEqual(
            [b["text"]["text"] for b in buttons],
            ["Roll back to 14:02", "Restore the secret (recommended)", "GKE Workloads ↗", "Cloud Logs ↗"],
        )
        # The value is the reply a click sends: the call to action's own words.
        self.assertEqual(
            [b.get("value") for b in buttons[:2]],
            ["apply Option A", "apply Option B"],
        )
        self.assertEqual([b.get("style") for b in buttons], [None, "primary", None, None])
        self.assertEqual([b.get("url") for b in buttons[2:]], [WORKLOADS_URL, LOGS_URL])
        for button in buttons[:2]:
            self.assertRegex(button["action_id"], presenter.CHOICE_ACTION_ID_PATTERN)
        for button in buttons[2:]:
            self.assertRegex(button["action_id"], presenter.LINK_ACTION_ID_PATTERN)
        self.assertEqual(fold["type"], "container")
        self.assertEqual(fold["title"]["text"], "why · what each option does")
        self.assertIs(fold["is_collapsible"], True)
        self.assertIs(fold["default_collapsed"], True)
        self.assertIn("apply Option A", update["text"])
        # The whole report is in the text, the only place a thread read-back finds it.
        self.assertTrue(update["text"].endswith(REPORT.strip()))
        self.assertEqual(adapter.client_metadata, {"thread_id": ALERT_TS})

    def test_a_declared_next_step_is_in_neither_the_fold_nor_the_text(self):
        adapter = _Adapter()
        self.deliver(adapter, result=REPORT.rstrip() + "\n\n[next: apply option B]")
        update = adapter.log[0][1]
        self.assertNotIn("[next:", update["text"])
        self.assertNotIn("[next:", json.dumps(update["blocks"]))
        self.assertTrue(update["text"].endswith(REPORT.strip()))

    def test_a_report_at_the_result_limit_never_edits_the_alert(self):
        # A report long enough to be clipped is past the fold's limit, so the clip can never
        # leave a cut step-line fragment in an edited alert; the step line goes before the clip.
        filler = "\n\n" + "x " * kanban_notifier.RESULT_LIMIT
        adapter = _Adapter()
        self.assertIs(self.wrap(adapter, result=REPORT.rstrip() + filler + "\n\n[next: apply option B]"), adapter)
        self.assertGreater(kanban_notifier.RESULT_LIMIT, runtime.FOLD_TEXT_MAX)

    def test_under_next_a_declared_next_step_is_not_in_the_edit(self):
        class StandIn(_Adapter):
            async def send_chat(self, chat_id, content, chat, update="", metadata=None):
                self.log.append(("send_chat", chat_id, content, chat, update))
                return SimpleNamespace(success=True, error=None)

        adapter = StandIn()
        self.deliver(adapter, result=REPORT.rstrip() + "\n\n[next: apply option B]")
        (_kind, _chat_id, text, chat, _update), = adapter.log
        self.assertNotIn("[next:", text)
        self.assertNotIn("[next:", json.dumps(chat))

    def test_the_message_text_is_the_report_as_mrkdwn(self):
        adapter = _Adapter()
        adapter.format_message = lambda s: "fmt:" + s
        self.deliver(adapter)
        self.assertIn("\n\nfmt:" + REPORT.strip(), adapter.log[0][1]["text"])

    def test_the_fold_is_the_plugins_rendering_of_the_whole_report(self):
        adapter = _Adapter()
        adapter.format_message = lambda s: "fmt:" + s
        self.deliver(adapter)
        fold = adapter.log[0][1]["blocks"][-1]
        self.assertEqual(fold["child_blocks"], _render_blocks(REPORT.strip(), adapter.format_message))

    def test_a_fold_the_plugin_cannot_render_keeps_the_reply(self):
        adapter = _Adapter()
        empty = SimpleNamespace(render_blocks=lambda md, mrkdwn_fn=None: None, sanitize_blocks=lambda b: b)
        with mock.patch.object(runtime, "_load_block_kit", return_value=empty), self.assertLogs(runtime.logger) as logs:
            self.assertIs(self.wrap(adapter), adapter)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("the fold is refused: the Slack plugin rendered no blocks", logs.output[0])

    def test_a_fold_with_a_block_slack_has_not_kept_in_one_keeps_the_reply(self):
        adapter = _Adapter()
        with_table = SimpleNamespace(
            render_blocks=lambda md, mrkdwn_fn=None: [*_render_blocks(md, mrkdwn_fn), {"type": "table", "rows": []}],
            sanitize_blocks=lambda b: b,
        )
        with mock.patch.object(runtime, "_load_block_kit", return_value=with_table), self.assertLogs(runtime.logger) as logs:
            self.assertIs(self.wrap(adapter), adapter)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("the fold is refused: block types outside FOLD_CHILD_TYPES: table", logs.output[0])

    def test_the_fold_stops_at_a_closing_divider(self):
        adapter = _Adapter()
        self.deliver(adapter, result=REPORT + "\n---\n")
        fold = adapter.log[0][1]["blocks"][-1]
        self.assertEqual(fold["child_blocks"], _render_blocks(REPORT.strip()))

    def test_a_note_after_the_divider_is_in_the_text_not_the_fold(self):
        adapter = _Adapter()
        note = "Nothing was changed on the cluster."
        self.deliver(adapter, result=f"{REPORT}\n---\n\n{note}\n")
        update = adapter.log[0][1]
        self.assertEqual(update["blocks"][-1]["child_blocks"], _render_blocks(REPORT.strip()))
        self.assertTrue(update["text"].endswith(note))

    def test_a_divider_inside_a_code_fence_does_not_cut_the_fold(self):
        adapter = _Adapter()
        report = REPORT.replace("## What to do", "```yaml\n---\nkind: Secret\n```\n\n## What to do")
        self.deliver(adapter, result=report)
        fold = adapter.log[0][1]["blocks"][-1]
        self.assertEqual(fold["child_blocks"], _render_blocks(report.strip()))

    def test_a_divider_in_an_indented_fence_does_not_cut_the_fold(self):
        # block_kit opens a fence at any indent, where CommonMark reads four spaces as a code block.
        adapter = _Adapter()
        report = REPORT.replace("## What to do", "    ```\n---\n    ```\n\n## What to do")
        self.deliver(adapter, result=report)
        fold = adapter.log[0][1]["blocks"][-1]
        self.assertEqual(fold["child_blocks"], _render_blocks(report.strip()))

    def test_a_divider_in_an_indented_fence_under_a_heading_does_not_cut_the_fold(self):
        # The same block as the first lines under a heading.
        adapter = _Adapter()
        report = REPORT.replace("## Why\n\n", "## Why\n\n    ```\n---\n    ```\n\n")
        self.deliver(adapter, result=report)
        fold = adapter.log[0][1]["blocks"][-1]
        self.assertEqual(fold["child_blocks"], _render_blocks(report.strip()))

    def test_a_divider_after_a_code_span_opener_does_not_cut_the_fold(self):
        # block_kit opens a fence on a line starting with a code span's backticks.
        adapter = _Adapter()
        report = f"{REPORT}\n```kubectl get pods``` printed:\n---\n```\n"
        self.deliver(adapter, result=report)
        fold = adapter.log[0][1]["blocks"][-1]
        self.assertEqual(fold["child_blocks"], _render_blocks(report.strip()))

    def test_the_fold_stops_at_a_divider_after_a_fence_the_plugin_closes(self):
        # block_kit closes a fence on any line that starts with the opener, text after it included.
        adapter = _Adapter()
        shown = f"{REPORT}\n```\nkubectl get pods\n``` (trimmed)"
        self.deliver(adapter, result=f"{shown}\n---\n\nNothing was changed on the cluster.\n")
        fold = adapter.log[0][1]["blocks"][-1]
        self.assertEqual(fold["child_blocks"], _render_blocks(shown.strip()))

    def test_a_divider_before_the_options_keeps_the_reply_and_says_why(self):
        adapter = _Adapter()
        report = REPORT.replace("## What to do", "---\n\n## What to do")
        with self.assertLogs(runtime.logger) as logs:
            self.assertIs(self.wrap(adapter, result=report), adapter)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("the fold is refused: a divider comes before the headline, an option or a link", logs.output[0])

    def test_a_click_sends_apply_option_as_the_clicker(self):
        adapter = _Adapter()
        self.deliver(adapter)
        blocks = adapter.log[0][1]["blocks"]
        button = blocks[1]["elements"][1]
        action = {"action_id": button["action_id"], "text": button["text"], "value": button["value"]}
        self.assertEqual(clicks._shown_text(action), "Restore the secret (recommended)")
        self.assertEqual(action["value"], "apply Option B")
        answered = clicks.answered_blocks(
            blocks, lambda a: bool(presenter.CHOICE_ACTION_ID_PATTERN.search(a)), "✓ picked"
        )
        kept = [e["text"]["text"] for b in answered if b["type"] == "actions" for e in b["elements"]]
        self.assertEqual(kept, ["GKE Workloads ↗", "Cloud Logs ↗"])

    def test_under_next_the_triage_edits_the_alert_by_its_update_key(self):
        # The chat.notify stand-in has no Slack client: the edit is a
        # kube-agents.chat/v1 message under the key the watcher's alert post
        # carries, and a refusal falls back to the threaded reply.
        class StandIn(_Adapter):
            def __init__(self, accept=True):
                super().__init__()
                self.accept = accept

            async def send_chat(self, chat_id, content, chat, update="", metadata=None):
                self.log.append(("send_chat", chat_id, content, chat, update))
                return SimpleNamespace(success=self.accept, error=None if self.accept else "refused")

        adapter = StandIn()
        _wrapped, res = self.deliver(adapter)
        self.assertTrue(res.success)
        (kind, chat_id, text, chat, update), = adapter.log
        self.assertEqual((kind, chat_id, update), ("send_chat", CHANNEL, "alert-k8s-evt-0000abcd"), "the key the alert was posted under")
        self.assertEqual(chat["headline"], runtime.parse_triage(REPORT)["headline"])
        self.assertEqual([c["text"] for c in chat["choices"]], ["Roll back to 14:02", "Restore the secret"])
        # Each reply names its option and holds no word of the title.
        self.assertEqual([c["reply"] for c in chat["choices"]], ["apply Option A", "apply Option B"])
        self.assertEqual([c.get("primary", False) for c in chat["choices"]], [False, True])
        self.assertTrue(text.startswith(chat["headline"]))
        self.assertIs(self.wrap(adapter), adapter, "an alert is edited once")
        runtime._edited.clear()
        refused = StandIn(accept=False)
        self.deliver(refused)
        self.assertEqual([e[0] for e in refused.log], ["send_chat", "send"])

    def test_under_next_a_google_chat_alert_is_edited_too(self):
        # The gateway lays the triage out on Google Chat under next, so the alert in a
        # Chat space is edited by its key as a Slack one is; Hermes's own Chat adapter
        # (today, no send_chat) is left alone.
        class StandIn(_Adapter):
            async def send_chat(self, chat_id, content, chat, update="", metadata=None):
                self.log.append(("send_chat", chat_id, content, chat, update))
                return SimpleNamespace(success=True, error=None)

        space, thread = "spaces/H", "spaces/H/threads/T"
        self.route("k8s-evt-0000abcd", "google_chat", space, thread)
        adapter = StandIn()
        wrapped = runtime.adapter_for(adapter, "google_chat", SimpleNamespace(kind="completed"), SimpleNamespace(result=REPORT),
                                      {"chat_id": space, "thread_id": thread})
        self.assertIsNot(wrapped, adapter)
        res = asyncio.run(wrapped.send(space, "the report", metadata={"thread_id": thread}))
        self.assertTrue(res.success)
        (kind, chat_id, _text, chat, update), = adapter.log
        self.assertEqual((kind, chat_id, update), ("send_chat", space, "alert-k8s-evt-0000abcd"))
        self.assertEqual(chat["headline"], runtime.parse_triage(REPORT)["headline"])
        runtime._edited.clear()
        plain = _Adapter()
        self.assertIs(runtime.adapter_for(plain, "google_chat", SimpleNamespace(kind="completed"), SimpleNamespace(result=REPORT),
                                          {"chat_id": space, "thread_id": thread}), plain)

    def test_an_alert_is_edited_once_even_when_no_row_is_stored(self):
        adapter = _Adapter()
        self.deliver(adapter)
        # No incidents row was written, as when POST /v1/incidents fails.
        self.assertIs(self.wrap(adapter), adapter)

    def test_a_failed_edit_leaves_the_alert_open(self):
        self.deliver(_Adapter(fail_update=True))
        adapter = _Adapter()
        self.deliver(adapter)
        self.assertEqual([e[0] for e in adapter.log], ["chat_update"])

    def test_not_recommended_is_not_the_recommendation(self):
        for not_recommended in ("- ❌ **Not Recommended: Option A**", "- ❌ __Not Recommended: Option A__"):
            with self.subTest(line=not_recommended):
                report = REPORT.replace(
                    "- ✅ **Recommended: Option B**",
                    f"{not_recommended} — it hides the cause.\n- ✅ **Recommended: Option B**",
                )
                triage = runtime.parse_triage(report)
                self.assertEqual([rec for _label, _reply, rec in triage["choices"]], [False, True])

    def test_a_title_ending_in_the_suffix_clicks_through_to_its_apply_reply(self):
        for title in ("Roll back (recommended)", "Roll back (recommended) (recommended)"):
            with self.subTest(title=title):
                report = REPORT.replace("(Roll back to 14:02)", f"({title})")
                triage = runtime.parse_triage(report)
                label, reply, recommended = triage["choices"][0]
                self.assertEqual((label, reply, recommended), ("Roll back", "apply Option A", False))
                self.assertEqual(triage["titles"][0], "Roll back")
                self.assertEqual(clicks._incident_turn(reply), reply)

    def test_a_stray_heading_between_options_still_shows_every_option(self):
        for cut in ("# undo it with kubectl rollout undo\n", "````\n```\n# undo\n```\n````\n"):
            with self.subTest(cut=cut):
                report = REPORT.replace("- **Option B", cut + "- **Option B")
                self.assertEqual([rec for _label, _reply, rec in runtime.parse_triage(report)["choices"]], [False, True])

    def test_a_whats_wrong_opening_with_a_code_span_keeps_the_threaded_reply(self):
        lines = REPORT.split("\n")
        at = next(i for i, line in enumerate(lines) if "What's wrong" in line) + 1
        lines.insert(at, "```payments-api``` is crashlooping on OOM.\n")
        self.assertIsNone(runtime.parse_triage("\n".join(lines)))

    def test_a_whats_wrong_opening_with_a_code_span_gives_the_headline_when_the_option_part_reads_alike(self):
        # A second line of that kind in "Why": the two fence rules read the option part alike, so
        # the report has its card, and the headline is the sentence of the first line.
        lines = REPORT.split("\n")
        at = next(i for i, line in enumerate(lines) if "What's wrong" in line) + 1
        lines.insert(at, "```payments-api``` is crashlooping on OOM.\n")
        lines.insert(next(i for i, line in enumerate(lines) if "## Why" in line) + 1, "```kubectl logs``` shows the exit.")
        triage = runtime.parse_triage("\n".join(lines))
        self.assertEqual(triage["headline"], "payments-api is crashlooping on OOM.")
        self.assertEqual([rec for _label, _reply, rec in triage["choices"]], [False, True])

    def test_a_line_opening_with_a_code_span_in_the_option_part_keeps_the_threaded_reply(self):
        report = REPORT.replace("- ✅ **Recommended", "```kubectl rollout undo``` is the command.\n- ✅ **Recommended")
        self.assertIsNone(runtime.parse_triage(report))

    def test_a_block_that_the_two_fence_rules_read_alike_keeps_the_card(self):
        # Fails when the second reading refuses a report whose lines both rules mark alike.
        report = REPORT.replace("- ✅ **Recommended", "```\nkubectl rollout undo\n```\n- ✅ **Recommended")
        self.assertEqual(runtime.parse_triage(report), runtime.parse_triage(REPORT))

    def test_a_link_line_that_one_fence_rule_reads_as_code_keeps_the_threaded_reply(self):
        # Each report holds a links line that is code for one rule and prose for the other, so the
        # two readings give two link lists. Fails when the two readings are not compared. In the
        # last report the two readings differ in their links only: it fails when the links are
        # not compared.
        link = "🔗 [Runbook](https://example.com/runbook)"
        blocks = {
            "a line that starts with the opener inside a block": f"```\nkubectl get pods\n```text\nmore output\n```\n{link}\n```\n",
            "a line that starts with a code span": f"```kubectl get pods``` shows it.\n{link}\n```\n",
        }
        reports = {name: REPORT.replace("- ✅ **Recommended", block + "- ✅ **Recommended", 1) for name, block in blocks.items()}
        reports["only a links line behind a line that starts with a code span"] = f"{REPORT}\n```kubectl get pods``` shows it.\n{link}\n```\n"
        for name, report in reports.items():
            with self.subTest(name=name):
                self.assertIsNone(runtime.parse_triage(report))

    def test_a_code_span_line_in_front_of_the_first_heading_keeps_the_threaded_reply(self):
        # The second reading starts at the first line of the report. Fails when it reads the
        # fence rule of the plugin from the first heading on.
        self.assertIsNone(runtime.parse_triage("```x``` intro\n" + REPORT))

    def test_an_option_named_only_in_a_heading_keeps_the_threaded_reply(self):
        report = REPORT.replace("- ✅ **Recommended", "### Option C (Drain the node)\nmoves the pods.\n- ✅ **Recommended")
        self.assertIsNone(runtime.parse_triage(report))

    def test_a_stray_heading_after_the_options_keeps_links_and_the_recommendation(self):
        triage = runtime.parse_triage(REPORT.replace("- ✅ **Recommended", "# see the runbook\n- ✅ **Recommended"))
        self.assertEqual([rec for _label, _reply, rec in triage["choices"]], [False, True])
        self.assertEqual([label for label, _url in triage["links"]], ["GKE Workloads", "Cloud Logs"])

    def test_a_link_emoji_inside_prose_is_not_the_links_line(self):
        report = REPORT.replace(
            "from the GitOps repo.", "from the GitOps repo per 🔗 [the runbook](https://example.com/runbook)."
        )
        triage = runtime.parse_triage(report)
        self.assertEqual([label for label, _url in triage["links"]], ["GKE Workloads", "Cloud Logs"])

    def test_emphasis_closed_before_the_colon_is_still_the_recommendation(self):
        report = REPORT.replace("**Recommended: Option B**", "**Recommended**: Option B")
        self.assertEqual([rec for _label, _reply, rec in runtime.parse_triage(report)["choices"]], [False, True])

    def test_an_unclosed_fence_between_options_keeps_the_reply(self):
        report = REPORT.replace("- **Option B", "```\nkubectl rollout undo deploy/payments-api\n- **Option B")
        self.assertIsNone(runtime.parse_triage(report))

    def test_a_longer_fence_is_closed_only_by_one_as_long(self):
        report = REPORT.replace("- **Option B", "````\n```\n````\n- **Option B")
        triage = runtime.parse_triage(report)
        self.assertEqual([rec for _label, _reply, rec in triage["choices"]], [False, True])
        self.assertEqual(len(triage["links"]), 2)

    def test_a_url_slack_would_refuse_is_dropped_not_sent(self):
        url = "https://console.cloud.google.com/logs/query;query=" + "a" * presenter.BUTTON_URL_MAX
        triage = runtime.parse_triage(REPORT.replace(LOGS_URL, url))
        self.assertEqual(triage["links"], [("GKE Workloads", WORKLOADS_URL)])

    def test_two_what_to_do_sections_keep_the_reply(self):
        second = "\n## What to do (cluster B)\n\n- **Option C (Drain the node):** moves the pods.\n"
        self.assertIsNone(runtime.parse_triage(REPORT + second))

    def test_a_failed_edit_falls_back_to_the_reply(self):
        adapter = _Adapter(fail_update=True)
        _wrapped, res = self.deliver(adapter)
        self.assertEqual(adapter.log, [("send", CHANNEL, "the report", {"thread_id": ALERT_TS})])
        self.assertEqual(res.message_id, "1700000000.000900")

    def test_the_single_fix_shape_gets_one_apply_button(self):
        adapter = _Adapter()
        self.deliver(adapter, result=SINGLE)
        _headline, actions, fold = adapter.log[0][1]["blocks"]
        self.assertEqual([b["text"]["text"] for b in actions["elements"]], ["Lower the node pool max"])
        self.assertEqual(actions["elements"][0]["value"], "apply")
        self.assertEqual(actions["elements"][0]["style"], "primary")
        self.assertEqual(fold["title"]["text"], "why · what the fix does")

    def test_an_option_with_a_lower_case_letter_gets_no_button(self):
        # A button's reply is one of the fixed set: a letter in lower case names no option.
        triage = runtime.parse_triage(REPORT.replace("Option B", "Option b"))
        self.assertEqual([reply for _label, reply, _recommended in triage["choices"]], ["apply Option A"])
        self.assertEqual(runtime.SINGLE_REPLY, "apply")
        self.assertEqual(runtime.OPTION_REPLY.format(letter="B"), "apply Option B")

    def test_a_report_with_no_parseable_option_keeps_the_reply(self):
        adapter = _Adapter()
        vague = "## What's wrong\n\nIt broke.\n\n## What to do\n\n- **To authorize:** reply **'apply'**.\n"
        self.assertTrue(kanban_notifier.actionable_report(vague))
        self.assertIs(self.wrap(adapter, result=vague), adapter)

    def test_a_title_with_parentheses_is_kept_whole(self):
        triage = runtime.parse_triage(REPORT.replace("Restore the secret", "Scale to 4 (from 2)"))
        self.assertEqual(triage["choices"][1], ("Scale to 4 (from 2) (recommended)", "apply Option B", True))
        self.assertEqual(triage["titles"][1], "Scale to 4 (from 2)")
        single = runtime.parse_triage(SINGLE.replace("Lower the node pool max", "Cap at 4 (was 8)"))
        self.assertEqual(single["choices"], [("Cap at 4 (was 8)", "apply", True)])
        self.assertEqual(single["titles"], ["Cap at 4 (was 8)"])

    def test_only_the_links_line_becomes_buttons(self):
        prose = REPORT.replace(
            "Recreate payments-db-creds from the GitOps repo.",
            "Recreate it per [the runbook](https://example.com/runbook).",
        )
        triage = runtime.parse_triage(prose)
        self.assertEqual([label for label, _ in triage["links"]], ["GKE Workloads", "Cloud Logs"])

    def test_a_thread_is_matched_exactly_not_by_substring(self):
        self.route("k8s-evt-0000beef", "slack", CHANNEL, "1700000000.0001")
        self.assertTrue(runtime.is_open_alert(CHANNEL, ALERT_TS, self.db))
        self.assertFalse(runtime.is_open_alert(CHANNEL, "1700000000.00010", self.db))
        self.assertFalse(runtime.is_open_alert("C0OTHER", ALERT_TS, self.db))

    def test_a_code_block_in_the_report_is_not_a_heading(self):
        fenced = REPORT.replace(
            "Revert the Deployment to revision 7.\n",
            "Revert the Deployment to revision 7.\n```\n# in seeded-debug\nkubectl rollout undo deploy/payments-api\n```\n",
        )
        triage = runtime.parse_triage(fenced)
        self.assertEqual([reply for _label, reply, _rec in triage["choices"]],
                         ["apply Option A", "apply Option B"])
        self.assertEqual(len(triage["links"]), 2)

    def test_a_fenced_option_shape_is_not_an_option(self):
        quoted = REPORT.replace(
            "## What to do\n\n",
            "## What to do\n\n```\n- **Option A (<Action Title>):** <what it does>\n```\n",
        )
        triage = runtime.parse_triage(quoted)
        self.assertEqual(triage["choices"][0][1], "apply Option A")

    def test_an_indented_fence_line_in_the_option_part_keeps_the_threaded_reply(self):
        # A marker behind four or more spaces, or behind a tab or another blank that is no space,
        # is a fence line for ``BLOCK_KIT_FENCE`` and none for the presenter's rule. A report
        # with such a line from the option part on keeps the threaded reply.
        block = "{lead}```\n{lead}kubectl -n payments get pods\n{lead}```\n"
        for lead in ("    ", "\t", "     ", "\u00a0"):
            places = {
                "first in the part": REPORT.replace("## What to do\n\n", "## What to do\n\n" + block.format(lead=lead)),
                "behind a line of the part": REPORT.replace(
                    "## What to do\n\n", "## What to do\n\nThe options:\n" + block.format(lead=lead)
                ),
                "behind the last option": REPORT.replace("- ✅ **Recommended", block.format(lead=lead) + "- ✅ **Recommended"),
                "first in a later part": REPORT + "\n## Notes\n\n" + block.format(lead=lead),
                "one line with no closing line": REPORT + f"\n{lead}~~~\n",
            }
            for place, report in places.items():
                with self.subTest(lead=lead, place=place):
                    self.assertNotEqual(report, REPORT)
                    self.assertIsNone(runtime.parse_triage(report))

    def test_the_choices_are_read_from_the_option_part_on(self):
        # The choices are read from the "What to do" heading on. A marker behind at most three
        # spaces is a fence by both rules.
        plain = runtime.parse_triage(REPORT)
        block = "{lead}```\n{lead}- **Option A (<Action Title>):** <what it does>\n{lead}```\n"
        reports = {
            "a block behind four spaces": REPORT.replace("## Why\n\n", "## Why\n\n" + block.format(lead="    ")),
            "a block behind a tab": REPORT.replace("## What to do", block.format(lead="\t") + "\n## What to do"),
            "a block behind three spaces": REPORT.replace(
                "## What to do\n\n", "## What to do\n\n" + block.format(lead="   ")
            ),
        }
        for name, report in reports.items():
            with self.subTest(name):
                self.assertNotEqual(report, REPORT)
                triage = runtime.parse_triage(report)
                self.assertEqual(triage["choices"], plain["choices"])
                self.assertEqual(triage["titles"], plain["titles"])

    def test_the_prose_of_a_part_is_its_body_without_the_fenced_lines(self):
        report = "## One\n\n  first\n```\ninside\n    ```\n```\nlast  \n\n## Two\n\n## Three\n    ```\nkept\n"
        parts = runtime._parts(report)
        self.assertEqual([heading for heading, _body, _prose, _indented in parts], ["One", "Two", "Three"])
        # The body has no blank line at its ends, no lead of its first line and no tail of its
        # last. The prose is the same lines without the fence and what it holds; an indented
        # marker inside a fence is none of them.
        self.assertEqual(parts[0][1:], ("first\n```\ninside\n    ```\n```\nlast", ["first", "last"], False))
        # A part with no line has one empty line of prose, as a body of no text has.
        self.assertEqual(parts[1][1:], ("", [""], False))
        # A marker behind four spaces opens no fence: the two lines are prose, and the part is marked.
        self.assertEqual(parts[2][1:], ("```\nkept", ["```", "kept"], True))
        self.assertEqual(runtime._sections(report), [(heading, body) for heading, body, _prose, _indented in parts])

    def test_a_link_with_userinfo_gets_no_button(self):
        spoofed = "https://console.cloud.google.com@evil.example/"
        triage = runtime.parse_triage(REPORT.replace(LOGS_URL, spoofed))
        self.assertEqual([label for label, _ in triage["links"]], ["GKE Workloads"])
        for spoofed in ("https://u@evil.example/", "https://console.cloud.google.com@evil.example/"):
            # First on the line, so the link after it is numbered from the filtered list.
            triage = runtime.parse_triage(REPORT.replace(WORKLOADS_URL, spoofed))
            self.assertEqual(triage["links"], [("Cloud Logs", LOGS_URL)])
            blocks = runtime.blocks_triage(triage, [])
            self.assertNotIn("evil.example", json.dumps(blocks))
            self.assertNotIn("evil.example", runtime.fallback_text(triage))
            link_action = f"{runtime.ACTION_PREFIX}.{presenter.LINK_ACTION}."
            ids = [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]
            self.assertEqual([i for i in ids if i.startswith(link_action)], [link_action + "0"])
        plain = "https://console.cloud.google.com/logs/query"
        triage = runtime.parse_triage(REPORT.replace(LOGS_URL, plain))
        self.assertEqual(triage["links"][1], ("Cloud Logs", plain))

    def test_a_link_url_keeps_its_parentheses(self):
        url = "https://console.cloud.google.com/logs/query;query=(severity>=ERROR)"
        triage = runtime.parse_triage(REPORT.replace(LOGS_URL, url))
        self.assertEqual(triage["links"][1], ("Cloud Logs", url.replace(">", "%3E")))

    def test_a_link_that_gets_a_button_is_in_the_fallback_text_too(self):
        url = "https://console.cloud.google.com/logs/query;query=a|b<c>d"
        triage = runtime.parse_triage(REPORT.replace(LOGS_URL, url))
        encoded = "https://console.cloud.google.com/logs/query;query=a%7Cb%3Cc%3Ed"
        self.assertEqual(triage["links"][1], ("Cloud Logs", encoded))
        self.assertIn(f"<{encoded}|Cloud Logs>", runtime.fallback_text(triage))

    def test_the_url_limit_is_measured_after_encoding(self):
        base = "https://console.cloud.google.com/logs/query;query="
        fits = base + "a" * (presenter.BUTTON_URL_MAX - len(base))
        triage = runtime.parse_triage(REPORT.replace(LOGS_URL, fits))
        self.assertEqual(triage["links"][1], ("Cloud Logs", fits))
        # At the limit as written, two over once ">" becomes "%3E".
        pushed = base + ">" + "a" * (presenter.BUTTON_URL_MAX - len(base) - 1)
        triage = runtime.parse_triage(REPORT.replace(LOGS_URL, pushed))
        self.assertEqual(triage["links"], [("GKE Workloads", WORKLOADS_URL)])

    def test_a_url_holding_an_entity_opens_the_same_link_from_the_button_and_the_text(self):
        url = "https://console.cloud.google.com/logs/query;query=a&lt;b&c"
        adapter = _Adapter()
        self.deliver(adapter, result=REPORT.replace(LOGS_URL, url))
        update = adapter.log[0][1]
        buttons = [b for block in update["blocks"] if block["type"] == "actions" for b in block["elements"]]
        button = next(b for b in buttons if b["text"]["text"].startswith("Cloud Logs"))
        target = re.search(r"<([^|>]+)\|Cloud Logs>", update["text"]).group(1)
        # Slack decodes these three entities in mrkdwn text, and nothing in a button's url.
        opened = target.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        self.assertEqual(button["url"], url)
        self.assertEqual(opened, button["url"])

    def test_an_already_encoded_url_is_not_encoded_again(self):
        url = "https://console.cloud.google.com/logs/query;query=severity%3E%3DERROR"
        triage = runtime.parse_triage(REPORT.replace(LOGS_URL, url))
        self.assertEqual(triage["links"][1], ("Cloud Logs", url))

    def test_a_decorated_heading_still_gives_the_headline(self):
        for heading in ("## 🚨 What's wrong?", "## What is wrong"):
            triage = runtime.parse_triage(REPORT.replace("## What's wrong", heading))
            self.assertTrue(triage["headline"].startswith("payments-api in seeded-debug keeps crashing"))

    def test_no_whats_wrong_sentence_keeps_the_reply(self):
        self.assertIsNone(runtime.parse_triage(REPORT.replace("## What's wrong", "## Summary")))
        self.assertIsNone(runtime.parse_triage(REPORT.replace("## What's wrong\n\n", "## What's wrong\n\n### Symptom\n\n")))

    def test_an_option_that_does_not_parse_keeps_the_reply(self):
        uneven = REPORT.replace("- **Option B (Restore the secret):**", "- **Option B** (Restore the secret):")
        self.assertIsNone(runtime.parse_triage(uneven))
        adapter = _Adapter()
        self.assertIs(self.wrap(adapter, result=uneven), adapter)

    def test_button_text_fits_slack(self):
        long_title = "x" * 120
        triage = runtime.parse_triage(REPORT.replace("Restore the secret", long_title))
        blocks = runtime.blocks_triage(triage, [])
        for button in blocks[1]["elements"]:
            self.assertLessEqual(len(button["text"]["text"]), presenter.BUTTON_TEXT_MAX)
        # The recommended title is clipped, not its suffix.
        self.assertTrue(blocks[1]["elements"][1]["text"]["text"].endswith("… (recommended)"))
        # The value names the option alone: no word of a title rides in it.
        self.assertEqual(blocks[1]["elements"][1]["value"], "apply Option B")

    def test_a_buttons_value_holds_no_word_of_the_report(self):
        for report in (REPORT, SINGLE, DRIFT):
            with self.subTest(report=report[:40]):
                triage = runtime.parse_triage(report)
                for laid_out in (triage, runtime.drift_triage(triage, report)):
                    values = [b["value"] for b in runtime.blocks_triage(laid_out, [])[1]["elements"] if "value" in b]
                    self.assertTrue(values)
                    for value in values:
                        self.assertRegex(value, r"\Aapply( Option [A-Z])?\Z")
                self.assertEqual(len(triage["titles"]), len(triage["choices"]))

    def test_the_titles_follow_the_choices_an_opening_pull_request_leaves(self):
        open_pr_report = REPORT.replace(
            "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with the recommended fix, "
            "or name one directly with **'apply Option A'** / **'apply Option B'**.",
            "- **To authorize:** a GitOps Pull Request for the recommended fix is being opened automatically, "
            "or reply **'apply Option A'** / **'apply Option B'** to open a Pull Request for a different option.",
        )
        triage = runtime.parse_triage(open_pr_report)
        self.assertEqual(triage["choices"], [("Roll back to 14:02", "apply Option A", False)])
        self.assertEqual(triage["titles"], ["Roll back to 14:02"])
        # The first option removed: the title that stays is the second one's, not the first by position.
        first_recommended = runtime.parse_triage(open_pr_report.replace("Recommended: Option B", "Recommended: Option A"))
        self.assertEqual(first_recommended["choices"], [("Restore the secret", "apply Option B", False)])
        self.assertEqual(first_recommended["titles"], ["Restore the secret"])
        self.assertIn("apply Option B: Restore the secret", runtime.fallback_text(first_recommended))
        self.assertNotIn("Roll back to 14:02", runtime.fallback_text(first_recommended).split("\n")[-1])
        # The single fix removed: no choice and no title.
        single = runtime.parse_triage(SINGLE.replace(
            "reply **'apply'** to open a GitOps Pull Request with this fix",
            "a GitOps Pull Request for this fix is being opened automatically",
        ))
        self.assertEqual((single["choices"], single["titles"]), ([], []))

    def test_the_fallback_text_offers_the_replies(self):
        text = runtime.fallback_text(runtime.parse_triage(REPORT))
        self.assertIn("apply Option A: Roll back to 14:02", text)
        self.assertIn("apply Option B: Restore the secret", text)
        self.assertNotIn("(recommended)", text)

    def test_the_fallback_text_offers_a_title_whole_that_its_button_clips(self):
        long_title = "Roll back checkout-gateway to the last revision that served without OOMKills in prod"
        triage = runtime.parse_triage(REPORT.replace("Restore the secret", long_title))
        self.assertTrue(triage["choices"][1][0].endswith("…" + runtime.RECOMMENDED_SUFFIX))
        self.assertEqual(triage["titles"][1], long_title)
        self.assertIn(f"apply Option B: {long_title}", runtime.fallback_text(triage))

    def test_open_pull_request_omits_the_recommended_choice_button(self):
        open_pr_report = REPORT.replace(
            "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with the recommended fix, "
            "or name one directly with **'apply Option A'** / **'apply Option B'**.",
            "- **To authorize:** a GitOps Pull Request for the recommended fix is being opened automatically, "
            "or reply **'apply Option A'** / **'apply Option B'** to open a Pull Request for a different option.",
        )
        triage = runtime.parse_triage(open_pr_report)
        self.assertEqual(
            triage["choices"],
            [("Roll back to 14:02", "apply Option A", False)],
        )
        self.assertEqual(triage["fold_title"], runtime.FOLD_TITLE_OPTIONS)
        adapter = _Adapter()
        self.deliver(adapter, result=open_pr_report)
        update = adapter.log[0][1]
        action_texts = [
            btn["text"]["text"]
            for block in update["blocks"]
            if block.get("type") == "actions"
            for btn in block.get("elements", [])
        ]
        self.assertEqual(action_texts, ["Roll back to 14:02", "GKE Workloads ↗", "Cloud Logs ↗"])

        open_pr_single = SINGLE.replace(
            "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with this fix.",
            "- **To authorize:** a GitOps Pull Request for this fix is being opened automatically.",
        )
        single = runtime.parse_triage(open_pr_single)
        self.assertEqual(single["choices"], [])
        self.assertEqual(single["fold_title"], runtime.FOLD_TITLE_SINGLE)
        runtime._edited.clear()
        adapter_single = _Adapter()
        self.deliver(adapter_single, result=open_pr_single)
        single_blocks = adapter_single.log[0][1]["blocks"]
        self.assertEqual([b["type"] for b in single_blocks], ["rich_text", "container"])

        # Under spec.mode: next (kube-agents.chat/v1), chat_triage carries the same filtered choices.
        chat_multi, _ = runtime.chat_triage(open_pr_report)
        self.assertEqual([c["text"] for c in chat_multi["choices"]], ["Roll back to 14:02"])
        chat_single, _ = runtime.chat_triage(open_pr_single)
        self.assertEqual(chat_single.get("choices", []), [])

        # A wrapped open-PR `To authorize:` bullet still omits the recommended button.
        wrapped_report = REPORT.replace(
            "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with the recommended fix, "
            "or name one directly with **'apply Option A'** / **'apply Option B'**.",
            "- **To authorize:** a GitOps Pull Request for the recommended fix is being\n"
            "  opened automatically, or reply **'apply Option A'** to open another option.",
        )
        self.assertEqual(len(runtime.parse_triage(wrapped_report)["choices"]), 1)
        # Three other Markdown renderings of the same clause: underscore emphasis on the label, a
        # wrapped bullet whose continuation line opens with bold, and underscore emphasis on the
        # marker words. Each yields the same filtered choices and the same action block as the
        # bold form above.
        for label, rendering_multi, rendering_single in (
            (
                "underscore",
                "- __To authorize__: a GitOps Pull Request for the recommended fix is being opened automatically, "
                "or reply **'apply Option A'** / **'apply Option B'** to open a Pull Request for a different option.",
                "- __To authorize__: a GitOps Pull Request for this fix is being opened automatically.",
            ),
            (
                "wrapped bold",
                "- **To authorize:** a GitOps Pull Request for the recommended fix\n"
                "  **is being opened automatically**, or reply **'apply Option A'** / **'apply Option B'** "
                "to open a Pull Request for a different option.",
                "- **To authorize:** a GitOps Pull Request for this fix\n  **is being opened automatically**.",
            ),
            (
                "underscore marker",
                "- **To authorize:** a GitOps Pull Request for the recommended fix _is being opened automatically_, "
                "or reply **'apply Option A'** / **'apply Option B'** to open a Pull Request for a different option.",
                "- **To authorize:** a GitOps Pull Request for this fix __is being opened automatically__.",
            ),
        ):
            with self.subTest(rendering=label):
                rendered_report = REPORT.replace(
                    "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with the recommended fix, "
                    "or name one directly with **'apply Option A'** / **'apply Option B'**.",
                    rendering_multi,
                )
                self.assertEqual(
                    runtime.parse_triage(rendered_report)["choices"],
                    [("Roll back to 14:02", "apply Option A", False)],
                )
                runtime._edited.clear()
                adapter_rendered = _Adapter()
                self.deliver(adapter_rendered, result=rendered_report)
                rendered_action_texts = [
                    btn["text"]["text"]
                    for block in adapter_rendered.log[0][1]["blocks"]
                    if block.get("type") == "actions"
                    for btn in block.get("elements", [])
                ]
                self.assertEqual(rendered_action_texts, ["Roll back to 14:02", "GKE Workloads ↗", "Cloud Logs ↗"])
                rendered_single = SINGLE.replace(
                    "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with this fix.",
                    rendering_single,
                )
                self.assertEqual(runtime.parse_triage(rendered_single)["choices"], [])
                runtime._edited.clear()
                adapter_rendered_single = _Adapter()
                self.deliver(adapter_rendered_single, result=rendered_single)
                self.assertEqual(
                    [b["type"] for b in adapter_rendered_single.log[0][1]["blocks"]], ["rich_text", "container"]
                )
        # The recommendation line may carry underscore emphasis too. It names the choice the filter
        # drops, so a miss there keeps both lettered buttons on an open-PR card, and the recommended
        # one would open the same pull request again. On a reply-wanted report the same line marks
        # the choice recommended.
        for recommended_line in ("- ✅ __Recommended: Option B__", "- ✅ _Recommended: Option B_"):
            with self.subTest(recommended_line=recommended_line):
                underscored_open_pr = open_pr_report.replace("- ✅ **Recommended: Option B**", recommended_line)
                self.assertEqual(
                    runtime.parse_triage(underscored_open_pr)["choices"],
                    [("Roll back to 14:02", "apply Option A", False)],
                )
                runtime._edited.clear()
                adapter_underscored = _Adapter()
                self.deliver(adapter_underscored, result=underscored_open_pr)
                underscored_action_texts = [
                    btn["text"]["text"]
                    for block in adapter_underscored.log[0][1]["blocks"]
                    if block.get("type") == "actions"
                    for btn in block.get("elements", [])
                ]
                self.assertEqual(underscored_action_texts, ["Roll back to 14:02", "GKE Workloads ↗", "Cloud Logs ↗"])
                underscored_report = REPORT.replace("- ✅ **Recommended: Option B**", recommended_line)
                self.assertEqual(
                    [rec for _label, _reply, rec in runtime.parse_triage(underscored_report)["choices"]], [False, True]
                )
        # Only the marker words count. A restatement of the reply-wanted clause, in the passive or on a
        # continuation line, keeps every button: stripping one would leave a report that asks for
        # `apply` with no button for it, on an install that is not opening anything. Nor do the
        # marker words count once the bullet has ended: on a sibling bullet, after a blank line, on an
        # unindented line opening with `*` or `-` (a `**Note:**` paragraph, not a wrapped bold run,
        # which is indented), or past a thematic break, a CRLF one included (a heading line never
        # reaches the pattern; `_sections` drops it).
        for clause in (
            "- **To authorize:** reply **'apply'** and a GitOps Pull Request will be opened with this fix.",
            "- **To authorize:** reply **'apply'** and a GitOps Pull Request is being opened for review.",
            "- **To authorize:** reply **'apply'** to choose a fix.\n  Once you reply, a Pull Request will be opened for review.",
            "- **To authorize:** a GitOps Pull Request for the recommended fix will be opened automatically.",
            "- **To authorize:** reply **'apply'** to choose a fix.\n- **Note:** a Pull Request for the drift finding is being opened automatically.",
            "- **To authorize:** reply **'apply'** to choose a fix.\n* **Note:** a Pull Request for the drift finding is being opened automatically.",
            "- **To authorize:** reply **'apply'** to choose a fix.\n\nA Pull Request for the drift finding is being opened automatically.",
            "- **To authorize:** reply **'apply'** to choose a fix.\n**Note:** a Pull Request for the drift finding is being opened automatically.",
            "- **To authorize:** reply **'apply'** to choose a fix.\n*Note:* a Pull Request for the drift finding is being opened automatically.",
            "- **To authorize:** reply **'apply'** to choose a fix.\n---\nA Pull Request for the drift finding is being opened automatically.",
            "- **To authorize:** reply **'apply'** to choose a fix.\n***\nA Pull Request for the drift finding is being opened automatically.",
            "- **To authorize:** reply **'apply'** to choose a fix.\r\n---\r\nA Pull Request for the drift finding is being opened automatically.",
        ):
            with self.subTest(clause=clause):
                off_report = REPORT.replace(
                    "- **To authorize:** reply **'apply'** to open a GitOps Pull Request with the recommended fix, "
                    "or name one directly with **'apply Option A'** / **'apply Option B'**.",
                    clause,
                )
                self.assertEqual(len(runtime.parse_triage(off_report)["choices"]), 2)

        # A drift or controller-stall report on an install with INCIDENT_TRIAGE_OPEN_PULL_REQUEST=true
        # still invites `reply **'apply'**`, and keeps its recommended/single choice button on deliver().
        with mock.patch.dict(os.environ, {"INCIDENT_TRIAGE_OPEN_PULL_REQUEST": "true"}):
            drift_triage = runtime.parse_triage(REPORT)
            self.assertEqual(len(drift_triage["choices"]), 2)
            self.assertEqual(len(runtime.parse_triage(SINGLE)["choices"]), 1)
            runtime._edited.clear()
            adapter_drift = _Adapter()
            self.deliver(adapter_drift, result=REPORT)
            drift_action_texts = [
                btn["text"]["text"]
                for block in adapter_drift.log[0][1]["blocks"]
                if block.get("type") == "actions"
                for btn in block.get("elements", [])
            ]
            self.assertIn("Restore the secret (recommended)", drift_action_texts)

    def test_the_alert_title_is_read_from_the_alerts_routing_row(self):
        self.assertEqual(runtime.alert_title(CHANNEL, ALERT_TS, self.db), "")
        meta = {"platform": "slack", "chat_id": CHANNEL, "thread_id": ALERT_TS,
                "title": "payments-api crashloop in seeded-debug"}
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO session_metadata VALUES (?, ?)", ("k8s-evt-0000abcd", json.dumps(meta))
            )
            conn.execute("INSERT INTO incidents VALUES (?, ?, ?)", (CHANNEL, ALERT_TS, "first"))
            conn.commit()
        # A stored report does not hide it: the click comes after the report.
        self.assertEqual(runtime.alert_title(CHANNEL, ALERT_TS, self.db), "payments-api crashloop in seeded-debug")
        self.assertEqual(runtime.alert_title("C0OTHER", ALERT_TS, self.db), "")
        self.assertEqual(runtime.alert_title(CHANNEL, ALERT_TS, os.path.join(self.tmp.name, "missing.db")), "")

    def test_a_cron_rows_title_is_not_an_alert_title(self):
        meta = {"platform": "slack", "chat_id": CHANNEL, "thread_id": "1700000000.000777", "title": "cron"}
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT INTO session_metadata VALUES (?, ?)", ("cron-daily-audit", json.dumps(meta)))
            conn.commit()
        self.assertEqual(runtime.alert_title(CHANNEL, "1700000000.000777", self.db), "")

    def mark_drift(self, session_id="k8s-evt-0000abcd"):
        meta = {"platform": "slack", "chat_id": CHANNEL, "thread_id": ALERT_TS,
                "title": "checkout-gateway HPA drift in seeded-b", "alert_kind": "drift"}
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT OR REPLACE INTO session_metadata VALUES (?, ?)", (session_id, json.dumps(meta)))
            conn.commit()

    def test_only_an_alert_marked_drift_is_one(self):
        self.assertFalse(runtime.is_drift_alert(CHANNEL, ALERT_TS, self.db))
        self.mark_drift()
        self.assertTrue(runtime.is_drift_alert(CHANNEL, ALERT_TS, self.db))
        self.assertFalse(runtime.is_drift_alert(CHANNEL, "1700000000.000777", self.db))

    def test_a_drift_triage_says_what_changed_under_the_headline_and_suffixes_no_button(self):
        triage = runtime.drift_triage(runtime.parse_triage(DRIFT), DRIFT)
        self.assertEqual(triage["headline"], "checkout-gateway's autoscaler on seeded-b was changed outside Git.")
        self.assertEqual(triage["detail"], DRIFT_DETAIL)
        self.assertEqual(triage["fold_title"], "diff")
        self.assertEqual(triage["choices"], [
            ("Put Git's version back", "apply Option A", True),
            ("Keep it · update Git", "apply Option B", False),
        ])

    def test_a_detail_stops_at_a_list_or_fence_under_the_sentence(self):
        report = DRIFT.replace("under load.\n\n", "under load.\n- first bullet\n```\nraw\n```\n\n")
        triage = runtime.drift_triage(runtime.parse_triage(report), report)
        self.assertEqual(triage["detail"], DRIFT_DETAIL)

    def test_a_long_recommended_title_keeps_the_room_its_suffix_had(self):
        title = "Put Git's version back and roll the checkout gateway autoscaler to ten"
        report = DRIFT.replace("Put Git's version back", title)
        parsed = runtime.parse_triage(report)
        self.assertTrue(parsed["choices"][0][0].endswith("…" + runtime.RECOMMENDED_SUFFIX))
        self.assertEqual(runtime.drift_triage(parsed, report)["choices"][0][0], title)

    def test_the_fallback_puts_the_detail_under_the_headline_unbolded(self):
        text = runtime.fallback_text(runtime.drift_triage(runtime.parse_triage(DRIFT), DRIFT))
        head, detail = text.split("\n")[:2]
        self.assertEqual(head, "*checkout-gateway's autoscaler on seeded-b was changed outside Git.*")
        self.assertIn("maxReplicas went from 10 to 3", detail)
        self.assertFalse(detail.startswith("*"))

    def test_a_one_sentence_whats_wrong_gives_no_detail(self):
        report = REPORT.replace(" Nothing else changed.", "")
        triage = runtime.drift_triage(runtime.parse_triage(report), report)
        self.assertEqual(triage["detail"], "")

    def test_a_drift_alert_is_edited_into_one_message_with_its_detail(self):
        self.mark_drift()
        adapter = _Adapter()
        self.deliver(adapter, result=DRIFT)
        (kind, update), = adapter.log
        self.assertEqual(kind, "chat_update")
        head, actions = update["blocks"][0], update["blocks"][1]
        self.assertEqual([_texts({"elements": [s]}) for s in head["elements"]],
                         ["checkout-gateway's autoscaler on seeded-b was changed outside Git.", DRIFT_DETAIL])
        buttons = actions["elements"]
        self.assertEqual([b["text"]["text"] for b in buttons], ["Put Git's version back", "Keep it · update Git"])
        self.assertEqual([b.get("style") for b in buttons], ["primary", None])
        self.assertEqual(update["blocks"][2]["title"]["text"], "diff")
        self.assertIn(DRIFT_DETAIL, update["text"])

    def test_an_event_alert_keeps_its_layout(self):
        adapter = _Adapter()
        self.deliver(adapter, result=DRIFT)
        head, actions = adapter.log[0][1]["blocks"][:2]
        self.assertEqual(len(head["elements"]), 1)
        self.assertEqual(actions["elements"][0]["text"]["text"], "Put Git's version back (recommended)")

    def test_under_next_a_drift_alert_is_edited_with_its_detail(self):
        class StandIn(_Adapter):
            async def send_chat(self, chat_id, content, chat, update="", metadata=None):
                self.log.append(("send_chat", chat_id, content, chat, update))
                return SimpleNamespace(success=True, error=None)

        self.mark_drift()
        adapter = StandIn()
        self.deliver(adapter, result=DRIFT)
        (_kind, _chat_id, text, chat, update), = adapter.log
        self.assertEqual(update, "alert-k8s-evt-0000abcd")
        self.assertEqual(chat["detail"], DRIFT_DETAIL)
        self.assertEqual(chat["fold"]["title"], "diff")
        self.assertIn("+ maxReplicas: 3", chat["fold"]["text"])
        self.assertEqual([(c["text"], c.get("primary", False)) for c in chat["choices"]],
                         [("Put Git's version back", True), ("Keep it · update Git", False)])
        self.assertIn(DRIFT_DETAIL, text)


class ApplierTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "gateway").mkdir()
        (self.root / applier.RELATIVE).write_text(NOTIFIER)

    def tearDown(self):
        self.tmp.cleanup()

    def run_send(self, source, adapter):
        stub = types.ModuleType("gateway")
        stub.slack_ux_incident = runtime
        with mock.patch.dict(sys.modules, {"gateway": stub, "gateway.slack_ux_incident": runtime}):
            namespace = {}
            exec(compile(source, "notifier", "exec"), namespace)  # noqa: S102 — the fixture under test
        watcher = namespace["Watcher"](adapter, SimpleNamespace(result=REPORT), {"chat_id": CHANNEL})
        asyncio.run(watcher._send_event(SimpleNamespace(kind="completed"), "msg"))
        return namespace["calls"]

    def test_flag_off_the_patched_notifier_delivers_through_its_own_adapter(self):
        applier.apply(self.root)
        patched = (self.root / applier.RELATIVE).read_text()
        self.assertIn(applier.BUILD_MARKER, patched)
        adapter = _Adapter()
        with mock.patch.dict(os.environ, {"KAGE_SLACK_UX": "0"}):
            self.assertEqual(self.run_send(patched, adapter), [adapter])
            self.assertEqual(self.run_send(NOTIFIER, adapter), [adapter])

    def test_a_second_run_refuses(self):
        applier.apply(self.root)
        with self.assertRaises(SystemExit):
            applier.apply(self.root)


class ApplyTableButtonsTest(unittest.TestCase):
    """The option buttons the A2A gateway's apply matcher is tested on are ones the presenter makes."""

    def test_every_button_reply_for_a_table_report_is_a_recorded_row(self):
        # incident_context's apply table, which a2a/lib/incidentapply_test.go
        # also reads: rows marked `gateway` stand for an option led by its label,
        # as the text fallback offers it, so each offer the presenter builds for
        # a report there must be one, and each button's reply, the fixed option
        # reply, must be a recorded row too.
        import chat_message

        table = json.loads((HERE.parents[2] / "agents" / "platform" / "plugins" / "incident_context"
                            / "testdata" / "apply_cases.json").read_text(encoding="utf-8"))
        recorded = {(case["report"], case["text"]) for case in table["cases"] if case.get("gateway", case["hook"])}
        buttons = 0
        for name, report in table["reports"].items():
            triage = runtime.parse_triage(report)
            chat = chat_message.triage_message(triage, report) if triage else None
            for choice in (chat or {}).get("choices", []):
                buttons += 1
                offer = chat_message.TRIAGE_OFFER.format(label=choice["text"], reply=choice["reply"])
                with self.subTest(report=name, reply=choice["reply"]):
                    self.assertIn((name, choice["reply"]), recorded)
                    self.assertIn(offer, chat_message.triage_text(triage, report).split("\n"))
                    self.assertIn((name, offer), recorded)
        self.assertGreaterEqual(buttons, 6, "the table's reports no longer make the buttons it is meant to cover")


if __name__ == "__main__":
    unittest.main()
