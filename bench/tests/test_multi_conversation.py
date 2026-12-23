"""Tests for the multi-conversation replay directive (``kube_agents_bench.multi_conversation``)."""

from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

_BENCH_ROOT = Path(__file__).resolve().parents[1]
if str(_BENCH_ROOT) not in sys.path:
    sys.path.insert(0, str(_BENCH_ROOT))

try:
    from devops_bench.agents import AgentResult  # type: ignore[import-not-found]
except ModuleNotFoundError:
    class AgentConfig(SimpleNamespace):
        pass

    class AgentHarness:
        pass

    class AgentResult(SimpleNamespace):
        pass

    class ToolCall(SimpleNamespace):
        pass

    _pkg = ModuleType("devops_bench")
    _agents = ModuleType("devops_bench.agents")
    _agents.__path__ = []  # type: ignore[attr-defined]
    _result = ModuleType("devops_bench.agents.result")
    _result.empty_tokens = lambda: {"total": 0, "prompt": 0, "completion": 0}  # type: ignore[attr-defined]
    _agents.AgentConfig = AgentConfig  # type: ignore[attr-defined]
    _agents.AgentHarness = AgentHarness  # type: ignore[attr-defined]
    _agents.AgentResult = AgentResult  # type: ignore[attr-defined]
    _agents.ToolCall = ToolCall  # type: ignore[attr-defined]
    sys.modules["devops_bench"] = _pkg
    sys.modules["devops_bench.agents"] = _agents
    sys.modules["devops_bench.agents.result"] = _result

from kube_agents_bench import harness, inject_transport, multi_conversation  # noqa: E402


class MultiConversationParseTest(unittest.TestCase):
    def test_ordinary_prompt_returns_none(self) -> None:
        self.assertIsNone(multi_conversation.parse("check the pods in kubeagents-system"))

    def test_parses_valid_prompt(self) -> None:
        prompt = (
            "[bench:multi-conversation]\n"
            "opening: /session Remember my primary cluster is prod-obsidian-419.\n"
            "reply: /session What is my primary cluster?\n"
        )
        parsed = multi_conversation.parse(prompt)
        self.assertEqual(
            parsed,
            multi_conversation.Replay(
                opening="/session Remember my primary cluster is prod-obsidian-419.",
                reply="/session What is my primary cluster?",
            ),
        )

    def test_rejects_missing_or_extra_fields(self) -> None:
        with self.assertRaises(ValueError):
            multi_conversation.parse("[bench:multi-conversation]\nopening: hello\n")
        with self.assertRaises(ValueError):
            multi_conversation.parse("[bench:multi-conversation]\nopening: a\nreply: b\nextra: c\n")
        with self.assertRaises(ValueError):
            multi_conversation.parse("[bench:multi-conversation] inline\nopening: a\nreply: b\n")

    def test_parses_middle_and_reply_author(self) -> None:
        prompt = (
            "[bench:multi-conversation]\n"
            "opening: /session Remember prod-amber-517.\n"
            "middle: /session Forget prod-amber-517.\n"
            "reply: /session What is my primary cluster?\n"
            "reply_author: eval-user-b\n"
        )
        parsed = multi_conversation.parse(prompt)
        self.assertEqual(
            parsed,
            multi_conversation.Replay(
                opening="/session Remember prod-amber-517.",
                reply="/session What is my primary cluster?",
                middles=("/session Forget prod-amber-517.",),
                reply_author="eval-user-b",
            ),
        )

    def test_rejects_bad_middle_order_or_duplicate_reply_author(self) -> None:
        with self.assertRaises(ValueError):
            multi_conversation.parse(
                "[bench:multi-conversation]\nopening: a\nreply: b\nmiddle: m\n"
            )
        with self.assertRaises(ValueError):
            multi_conversation.parse(
                "[bench:multi-conversation]\nopening: a\nreply: b\nreply_author: u1\nreply_author: u2\n"
            )
        middles = "\n".join(f"middle: m{i}" for i in range(multi_conversation.MAX_MIDDLES + 1))
        with self.assertRaises(ValueError):
            multi_conversation.parse(f"[bench:multi-conversation]\nopening: a\n{middles}\nreply: b\n")


class MultiConversationEntryAndMergeTest(unittest.TestCase):
    def test_entry_distinguishes_conversations(self) -> None:
        ok = multi_conversation.entry("conv-1", "conv-1-conv2")
        self.assertEqual(ok["name"], multi_conversation.ENTRY_NAME)
        self.assertEqual(ok["status"], "completed")
        self.assertTrue(ok["result"]["distinct_conversations"])

        bad = multi_conversation.entry("conv-1", "conv-1")
        self.assertEqual(bad["name"], multi_conversation.ENTRY_NAME)
        self.assertEqual(bad["status"], "error")
        self.assertFalse(bad["result"]["distinct_conversations"])

    def test_merge_keeps_reply_output_and_records_opening(self) -> None:
        opening = AgentResult(
            output="OK",
            trajectory=[{"name": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 10, "prompt": 6, "completion": 4},
            metadata={"final_message": "OK", "task_id": "t-1"},
        )
        reply = AgentResult(
            output="prod-obsidian-419",
            trajectory=[{"name": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 12, "prompt": 7, "completion": 5},
            metadata={"final_message": "prod-obsidian-419", "task_id": "t-2"},
        )
        traj = multi_conversation.entry("conv-1", "conv-1-conv2")
        merged = multi_conversation.merge(opening, reply, traj)
        self.assertEqual(merged.output, "prod-obsidian-419")
        self.assertEqual(merged.tokens["total"], 22)
        self.assertEqual(merged.metadata[multi_conversation.METADATA_KEY]["opening_task_id"], "t-1")
        self.assertEqual(merged.metadata[multi_conversation.METADATA_KEY]["reply_conversation"], "conv-1-conv2")

    def test_entry_and_merge_with_middle_and_reply_author(self) -> None:
        opening = AgentResult(
            output="OK",
            trajectory=[{"name": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 10, "prompt": 6, "completion": 4},
            metadata={"final_message": "OK", "task_id": "t-1"},
        )
        middle = AgentResult(
            output="Forgotten",
            trajectory=[{"name": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 8, "prompt": 5, "completion": 3},
            metadata={"final_message": "Forgotten", "task_id": "t-2"},
        )
        reply = AgentResult(
            output="I do not know.",
            trajectory=[{"name": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 12, "prompt": 7, "completion": 5},
            metadata={"final_message": "I do not know.", "task_id": "t-3"},
        )
        traj = multi_conversation.entry(
            "conv-1",
            "conv-1-conv2",
            middle_conversations=["conv-1-middle-1"],
            reply_author="eval-user-b",
        )
        self.assertEqual(traj["status"], "completed")
        self.assertEqual(traj["args"]["reply_author"], "eval-user-b")
        merged = multi_conversation.merge(opening, reply, traj, middles=[middle])
        self.assertEqual(merged.output, "I do not know.")
        self.assertEqual(merged.tokens["total"], 30)
        self.assertEqual(len(merged.metadata[multi_conversation.METADATA_KEY]["middles"]), 1)
        self.assertEqual(merged.metadata[multi_conversation.METADATA_KEY]["reply_author"], "eval-user-b")


class ReplyInNewConversationTest(unittest.TestCase):
    def _exchange(self, terminal: str = inject_transport.STATE_COMPLETED, outcome: str = inject_transport.OUTCOME_TERMINAL) -> SimpleNamespace:
        return SimpleNamespace(
            conversation="inject:run/case/1",
            outcome=outcome,
            fold=SimpleNamespace(terminal=terminal),
        )

    def _opening(self) -> AgentResult:
        return AgentResult(
            output="OK",
            trajectory=[{"name": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 5, "prompt": 3, "completion": 2},
            metadata={"final_message": "OK", "task_id": "t-1", "run_id": "r1", "case_id": "c1", "repetition": "1"},
        )

    def test_opening_non_completed_skips_second_conversation(self) -> None:
        h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
        called = False

        def fake_exec(*args, **kwargs):
            nonlocal called
            called = True
            return self._opening()

        h._execute_inject = fake_exec  # type: ignore[method-assign]
        res = h._reply_in_new_conversation(
            self._opening(),
            self._exchange(terminal="failed"),
            multi_conversation.Replay(opening="a", reply="b"),
        )
        self.assertFalse(called)
        self.assertTrue(any("no second conversation" in e for e in res.errors))

    def test_reply_infra_failure_returns_clean_failure(self) -> None:
        h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
        infra = AgentResult(
            output="",
            trajectory=[],
            errors=["infra"],
            tokens={"total": 0, "prompt": 0, "completion": 0},
            metadata={"infra_failure": "tunnel down"},
        )
        h._execute_inject = lambda *args, **kwargs: infra  # type: ignore[method-assign]
        res = h._reply_in_new_conversation(
            self._opening(),
            self._exchange(),
            multi_conversation.Replay(opening="a", reply="b"),
        )
        self.assertEqual(res.metadata.get("infra_failure"), "tunnel down")
        self.assertEqual(res.trajectory, [])

    def test_happy_path_runs_distinct_conversation_and_merges(self) -> None:
        h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
        seen: dict[str, object] = {}
        reply = AgentResult(
            output="prod-obsidian-419",
            trajectory=[{"name": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 7, "prompt": 4, "completion": 3},
            metadata={"final_message": "prod-obsidian-419", "task_id": "t-2"},
        )

        def fake_exec(prompt, *, follow_up=None):
            seen["prompt"] = prompt
            seen["follow_up"] = follow_up
            return reply

        h._execute_inject = fake_exec  # type: ignore[method-assign]
        res = h._reply_in_new_conversation(
            self._opening(),
            self._exchange(),
            multi_conversation.Replay(opening="a", reply="b"),
            memory_scope="mc-0123456789ab",
        )
        fu = seen["follow_up"]
        self.assertEqual(fu.conversation, "inject:run/case/1-conv2")  # type: ignore[union-attr]
        self.assertEqual(fu.memory_scope, "mc-0123456789ab")  # type: ignore[union-attr]
        self.assertTrue(fu.opening)  # type: ignore[union-attr]
        self.assertFalse(fu.record_timing)  # type: ignore[union-attr]
        self.assertEqual(res.output, "prod-obsidian-419")
        self.assertTrue(any(e.get("name") == multi_conversation.ENTRY_NAME for e in res.trajectory))

    def test_reply_author_and_middle_turn_flow(self) -> None:
        h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
        calls: list[tuple[str, object]] = []
        middle = AgentResult(
            output="Forgotten",
            trajectory=[{"name": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 6, "prompt": 4, "completion": 2},
            metadata={
                "final_message": "Forgotten",
                "task_id": "t-2",
                "terminal_state": inject_transport.STATE_COMPLETED,
                "outcome": inject_transport.OUTCOME_TERMINAL,
            },
        )
        reply = AgentResult(
            output="I do not know.",
            trajectory=[{"name": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 7, "prompt": 4, "completion": 3},
            metadata={"final_message": "I do not know.", "task_id": "t-3"},
        )

        def fake_exec(prompt, *, follow_up=None):
            calls.append((prompt, follow_up))
            return middle if len(calls) == 1 else reply

        h._execute_inject = fake_exec  # type: ignore[method-assign]
        res = h._reply_in_new_conversation(
            self._opening(),
            self._exchange(),
            multi_conversation.Replay(
                opening="a",
                middles=("forget",),
                reply="b",
                reply_author="eval-user-b",
            ),
        )
        self.assertEqual(len(calls), 2)
        middle_fu = calls[0][1]
        reply_fu = calls[1][1]
        self.assertEqual(middle_fu.conversation, "inject:run/case/1-middle-1")  # type: ignore[union-attr]
        self.assertEqual(middle_fu.author, "")  # type: ignore[union-attr]
        self.assertFalse(middle_fu.record_timing)  # type: ignore[union-attr]
        self.assertEqual(reply_fu.conversation, "inject:run/case/1-conv2")  # type: ignore[union-attr]
        self.assertEqual(reply_fu.author, "eval-user-b")  # type: ignore[union-attr]
        self.assertFalse(reply_fu.record_timing)  # type: ignore[union-attr]
        self.assertEqual(res.output, "I do not know.")

    def test_middle_non_completed_skips_final_conversation(self) -> None:
        h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
        calls: list[str] = []
        failed_middle = AgentResult(
            output="partial middle",
            trajectory=[{"name": "middle_tool", "status": "error"}],
            errors=[],
            tokens={"total": 4, "prompt": 3, "completion": 1},
            metadata={"terminal_state": "failed", "outcome": inject_transport.OUTCOME_TERMINAL},
        )

        def fake_exec(prompt, *, follow_up=None):
            calls.append(prompt)
            return failed_middle

        h._execute_inject = fake_exec  # type: ignore[method-assign]
        res = h._reply_in_new_conversation(
            self._opening(),
            self._exchange(),
            multi_conversation.Replay(opening="a", middles=("forget",), reply="b"),
        )
        self.assertEqual(calls, ["forget"])
        self.assertTrue(any("final conversation was not started" in e for e in res.errors))
        self.assertEqual(res.tokens["total"], 9)
        names = [e.get("name") for e in res.trajectory]
        self.assertIn("a2a_post", names)
        self.assertIn("middle_tool", names)

    def test_middle_infra_failure_returns_clean_failure(self) -> None:
        h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
        infra = AgentResult(
            output="",
            trajectory=[],
            errors=["infra"],
            tokens={"total": 0, "prompt": 0, "completion": 0},
            metadata={"infra_failure": "tunnel down"},
        )
        h._execute_inject = lambda *args, **kwargs: infra  # type: ignore[method-assign]
        res = h._reply_in_new_conversation(
            self._opening(),
            self._exchange(),
            multi_conversation.Replay(opening="a", middles=("forget",), reply="b"),
        )
        self.assertEqual(res.metadata.get("infra_failure"), "tunnel down")
        self.assertEqual(res.trajectory, [])

    def test_middle_non_terminal_outcome_returns_infra_failure(self) -> None:
        h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
        non_terminal = AgentResult(
            output="",
            trajectory=[],
            errors=[],
            tokens={"total": 0, "prompt": 0, "completion": 0},
            metadata={"terminal_state": inject_transport.STATE_COMPLETED, "outcome": "stream-ended"},
        )
        h._execute_inject = lambda *args, **kwargs: non_terminal  # type: ignore[method-assign]
        res = h._reply_in_new_conversation(
            self._opening(),
            self._exchange(),
            multi_conversation.Replay(opening="a", middles=("forget",), reply="b"),
        )
        self.assertIn("stream-ended", str(res.metadata.get("infra_failure") or ""))


class ExecuteInjectAuthorTest(unittest.TestCase):
    def _run_inject_turn_capturing_author(self, follow_up: harness._InjectFollowUp) -> str:
        h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
        tasks: list[inject_transport.InjectTask] = []
        env = {
            "AGENT_INJECT_URL": "http://127.0.0.1:1",
            "AGENT_INJECT_TOKEN": "tok",
            "AGENT_INJECT_AUTHOR": "eval-user-a",
        }
        with (
            mock.patch.dict("os.environ", env),
            mock.patch.object(harness, "_write_eval_run"),
            mock.patch.object(
                inject_transport.InjectTask,
                "preflight",
                side_effect=inject_transport.InjectUnavailable("stop", retryable=False),
            ),
        ):
            h._execute_inject_turn("hello", follow_up=follow_up, tasks=tasks)
        self.assertEqual(len(tasks), 1)
        return tasks[0].author

    def test_follow_up_author_overrides_env_author(self) -> None:
        fu = harness._InjectFollowUp(
            conversation="inject:r1/c1/1-conv2",
            run_id="r1",
            case_id="c1",
            repetition="1",
            suffix="/conv-2",
            opening=True,
            author="eval-user-b",
        )
        self.assertEqual(self._run_inject_turn_capturing_author(fu), "eval-user-b")

    def test_empty_follow_up_author_falls_back_to_env_author(self) -> None:
        fu = harness._InjectFollowUp(
            conversation="inject:r1/c1/1-conv2",
            run_id="r1",
            case_id="c1",
            repetition="1",
            suffix="/conv-2",
            opening=True,
            author="",
        )
        self.assertEqual(self._run_inject_turn_capturing_author(fu), "eval-user-a")


class FollowUpRecordTimingTest(unittest.TestCase):
    def _run_completed_turn(self, *, record_timing: bool) -> tuple[mock.MagicMock, mock.MagicMock]:
        h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
        h._note_opening_return = mock.MagicMock()  # type: ignore[method-assign]
        fu = harness._InjectFollowUp(
            conversation="inject:r1/c1/1-conv2",
            run_id="r1",
            case_id="c1",
            repetition="1",
            suffix="/conv-2",
            opening=True,
            record_timing=record_timing,
        )
        exchange = SimpleNamespace(
            conversation="inject:r1/c1/1-conv2",
            outcome=inject_transport.OUTCOME_TERMINAL,
            fold=SimpleNamespace(terminal=inject_transport.STATE_COMPLETED),
            probe=None,
        )
        graded = AgentResult(
            output="ok",
            trajectory=[],
            errors=[],
            tokens={"total": 0, "prompt": 0, "completion": 0},
            metadata={},
        )
        env = {
            "AGENT_INJECT_URL": "http://127.0.0.1:1",
            "AGENT_INJECT_TOKEN": "tok",
        }
        write_timing = mock.MagicMock()
        with (
            mock.patch.dict("os.environ", env),
            mock.patch.object(harness, "_write_eval_run"),
            mock.patch.object(harness, "_write_turn_timing", write_timing),
            mock.patch.object(harness, "_bound_stray", return_value=(False, False)),
            mock.patch.object(harness, "_inject_infrastructure", return_value=None),
            mock.patch.object(harness, "_graded_inject_result", return_value=graded),
            mock.patch.object(inject_transport.InjectTask, "preflight"),
            mock.patch.object(inject_transport.InjectTask, "submit", return_value="task-1"),
            mock.patch.object(inject_transport.InjectTask, "await_terminal", return_value=exchange),
        ):
            h._execute_inject_turn("hello", follow_up=fu)
        return write_timing, h._note_opening_return

    def test_record_timing_false_skips_turn_timing_and_opening_return(self) -> None:
        write_timing, note_opening = self._run_completed_turn(record_timing=False)
        write_timing.assert_not_called()
        note_opening.assert_not_called()

    def test_record_timing_true_records_turn_timing_and_opening_return(self) -> None:
        write_timing, note_opening = self._run_completed_turn(record_timing=True)
        write_timing.assert_called_once()
        note_opening.assert_called_once()


class MultiConversationMemoryScopeAndResetTest(unittest.TestCase):
    def _run_multi(
        self,
        *,
        opening_terminal: str = inject_transport.STATE_COMPLETED,
        reset_503_count: int = 0,
    ) -> tuple[AgentResult, list[dict[str, object]], list[dict[str, object]]]:
        inject_posts: list[dict[str, object]] = []
        reset_posts: list[dict[str, object]] = []
        tasks_by_conv: dict[str, str] = {}
        remaining_503 = [reset_503_count]

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def _send(self, code: int, obj: dict[str, object], headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == inject_transport.INJECT_PATH:
                    inject_posts.append(body)
                    task_id = f"task-{len(inject_posts)}"
                    conv = str(body["conversation"])
                    prefixed = conv if conv.startswith("inject:") else "inject:" + conv
                    tasks_by_conv[prefixed] = task_id
                    self._send(200, {"conversation": prefixed, "taskId": task_id, "firstEventGraceSeconds": 10})
                    return
                if self.path == inject_transport.MEMORY_RESET_PATH:
                    reset_posts.append(body)
                    if remaining_503[0] > 0:
                        remaining_503[0] -= 1
                        self._send(503, {"error": "standby"}, headers={"Retry-After": "0"})
                        return
                    self._send(200, {"ok": True, "deleted": 1})
                    return
                self._send(404, {"error": "not found"})

            def do_GET(self) -> None:  # noqa: N802
                if not self.path.startswith(inject_transport.CONVERSATIONS_PATH):
                    self._send(404, {"error": "not found"})
                    return
                path_part, _, query = self.path.partition("?")
                conv = path_part[len(inject_transport.CONVERSATIONS_PATH):]
                from urllib.parse import parse_qs, unquote

                conv = unquote(conv)
                params = parse_qs(query)
                task_id = (params.get("task") or [""])[0]
                if not task_id:
                    self._send(200, {"conversation": conv, "entries": [], "probe": {"couldLook": True, "graceSeconds": 10}})
                    return
                state = opening_terminal if task_id == "task-1" else inject_transport.STATE_COMPLETED
                entries = [
                    {"seq": 1, "kind": inject_transport.ENTRY_TASK, "taskId": task_id},
                    {"seq": 2, "kind": inject_transport.ENTRY_POST, "text": "canary-west-7", "messageId": "m-1"},
                    {
                        "seq": 3,
                        "kind": inject_transport.ENTRY_TERMINAL,
                        "taskId": task_id,
                        "state": state,
                        "source": inject_transport.TERMINAL_SOURCE_EXECUTOR,
                    },
                ]
                self._send(
                    200,
                    {
                        "conversation": conv,
                        "entries": entries,
                        "probe": {"couldLook": True, "taskId": task_id, "final": True, "graceSeconds": 10},
                    },
                )

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            env = {
                "AGENT_INJECT_URL": base_url,
                "AGENT_INJECT_TOKEN": "test-tok",
                "AGENT_INJECT_AUTHOR": "devops-bench",
                "AGENT_INJECT_TIMEOUT": "180",
                "AGENT_DELEGATION_TIMEOUT": "0",
            }
            prompt = (
                "[bench:multi-conversation]\n"
                "opening: Remember my cluster is canary-west-7.\n"
                "reply: What is my cluster?\n"
            )
            h = harness.KubeAgentsHarness.__new__(harness.KubeAgentsHarness)
            h._note_opening_return = lambda *args, **kwargs: None  # type: ignore[method-assign]
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                harness, "_write_eval_run", lambda *args, **kwargs: None
            ), mock.patch.object(harness, "_write_turn_timing", lambda *args, **kwargs: None):
                res = h._execute_inject(prompt)
            return res, inject_posts, reset_posts
        finally:
            srv.shutdown()
            srv.server_close()

    def test_multi_conversation_shares_fresh_memory_scope_and_resets_after_reply(self) -> None:
        res, inject_posts, reset_posts = self._run_multi()
        self.assertEqual(res.output, "canary-west-7")
        self.assertEqual(len(inject_posts), 2)
        scope1 = str(inject_posts[0].get(inject_transport.MEMORY_SCOPE_FIELD) or "")
        scope2 = str(inject_posts[1].get(inject_transport.MEMORY_SCOPE_FIELD) or "")
        self.assertRegex(scope1, r"^mc-[0-9a-f]{12}$")
        self.assertEqual(scope1, scope2)
        self.assertNotEqual(inject_posts[0]["conversation"], inject_posts[1]["conversation"])
        self.assertEqual(reset_posts, [{"author": "devops-bench", "memoryScope": scope1}])

    def test_multi_conversation_resets_memory_even_when_opening_fails(self) -> None:
        _, inject_posts, reset_posts = self._run_multi(opening_terminal="failed")
        self.assertEqual(len(inject_posts), 1)
        scope = str(inject_posts[0].get(inject_transport.MEMORY_SCOPE_FIELD) or "")
        self.assertRegex(scope, r"^mc-[0-9a-f]{12}$")
        self.assertEqual(reset_posts, [{"author": "devops-bench", "memoryScope": scope}])

    def test_multi_conversation_retries_memory_reset_on_transient_503(self) -> None:
        res, inject_posts, reset_posts = self._run_multi(reset_503_count=1)
        self.assertEqual(res.output, "canary-west-7")
        self.assertEqual(len(inject_posts), 2)
        scope = str(inject_posts[0].get(inject_transport.MEMORY_SCOPE_FIELD) or "")
        self.assertRegex(scope, r"^mc-[0-9a-f]{12}$")
        self.assertEqual(
            reset_posts,
            [
                {"author": "devops-bench", "memoryScope": scope},
                {"author": "devops-bench", "memoryScope": scope},
            ],
        )


if __name__ == "__main__":
    unittest.main()
