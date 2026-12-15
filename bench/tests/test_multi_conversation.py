"""Tests for the multi-conversation replay directive (``kube_agents_bench.multi_conversation``)."""

from __future__ import annotations

import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
import sys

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
            trajectory=[{"tool": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 10, "prompt": 6, "completion": 4},
            metadata={"final_message": "OK", "task_id": "t-1"},
            success=True,
            duration_seconds=1.0,
            tool_calls=[],
        )
        reply = AgentResult(
            output="prod-obsidian-419",
            trajectory=[{"tool": "a2a_post", "status": "completed"}],
            errors=[],
            tokens={"total": 12, "prompt": 7, "completion": 5},
            metadata={"final_message": "prod-obsidian-419", "task_id": "t-2"},
            success=True,
            duration_seconds=1.5,
            tool_calls=[],
        )
        traj = multi_conversation.entry("conv-1", "conv-1-conv2")
        merged = multi_conversation.merge(opening, reply, traj)
        self.assertEqual(merged.output, "prod-obsidian-419")
        self.assertEqual(merged.tokens["total"], 22)
        self.assertEqual(merged.metadata[multi_conversation.METADATA_KEY]["opening_task_id"], "t-1")
        self.assertEqual(merged.metadata[multi_conversation.METADATA_KEY]["reply_conversation"], "conv-1-conv2")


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
            success=True,
            duration_seconds=1.0,
            tool_calls=[],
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
            success=False,
            duration_seconds=0.1,
            tool_calls=[],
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
            success=True,
            duration_seconds=1.2,
            tool_calls=[],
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
        )
        fu = seen["follow_up"]
        self.assertEqual(fu.conversation, "inject:run/case/1-conv2")  # type: ignore[union-attr]
        self.assertTrue(fu.opening)  # type: ignore[union-attr]
        self.assertEqual(res.output, "prod-obsidian-419")
        self.assertTrue(any(e.get("name") == multi_conversation.ENTRY_NAME for e in res.trajectory))


if __name__ == "__main__":
    unittest.main()
