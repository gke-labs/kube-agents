"""The gateway injects the parallel read-only batching hint on Gemma shell-tool calls, and only there.

Agents call `model-default` without knowing which backend model sits behind
the alias. When the router resolves that alias exclusively to a Gemma model
and the request declares a shell execution tool, the pre-call hook appends the
parallel read-only batching instruction to the system prompt across OpenAI,
Anthropic, and Gemini (`core-agent`) wire formats. Gemini, Claude, OpenAI,
mixed deployment groups, non-shell tool callers (such as the Planning Agent),
tool-free requests, and requests whose system instructions or opening user
turn already carry the hint are left unchanged.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_CHART_FILE = _CHART / "files" / "litellm_gemma_batch_hint_callback.py"
_CALLBACK = "litellm_gemma_batch_hint_callback.proxy_handler_instance"
_KEY = "litellm_gemma_batch_hint_callback.py"
_MOUNT = "/app/litellm_gemma_batch_hint_callback.py"
_HINT = (
    "Batch independent read-only kubectl/gcloud commands in parallel "
    "and stop once the root cause is confirmed."
)
_HELM_BASE_ARGS = [
    "helm",
    "template",
    "test-release",
    str(_CHART),
    "--set-string",
    "platformAgent.harness.clusterName=test-cluster",
    "--set-string",
    "platformAgent.harness.location=us-central1",
    "--set-string",
    "platformAgent.harness.projectId=test-project",
    "-s",
    "templates/litellm.yaml",
]


def _stub_litellm() -> None:
    """A stand-in for LiteLLM's CustomLogger base class where LiteLLM is absent."""
    if "litellm" not in sys.modules and importlib.util.find_spec("litellm") is None:
        litellm = types.ModuleType("litellm")
        integrations = types.ModuleType("litellm.integrations")
        custom_logger = types.ModuleType("litellm.integrations.custom_logger")
        custom_logger.CustomLogger = type("CustomLogger", (), {})
        sys.modules.update(
            {
                "litellm": litellm,
                "litellm.integrations": integrations,
                "litellm.integrations.custom_logger": custom_logger,
            }
        )


def _load(path: pathlib.Path):
    _stub_litellm()
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Router:
    def __init__(self, models: dict[str, list[str]]):
        self.models = models

    def get_model_list(self, model_name: str):
        return [{"litellm_params": {"model": m}} for m in self.models.get(model_name, [])]


class _BrokenRouter:
    def get_model_list(self, model_name: str):
        raise RuntimeError(f"router boom for {model_name}")


def _openai_tool_request(
    system_content: object = "You are a GKE platform agent.",
    *,
    system_role: str = "system",
    tool_name: str = "terminal",
) -> dict:
    messages: list[dict] = []
    if system_content is not False:
        messages.append({"role": system_role, "content": system_content})
    messages.append({"role": "user", "content": "Why is checkout crashing?"})
    return {
        "model": "model-default",
        "messages": messages,
        "tools": [{"type": "function", "function": {"name": tool_name, "parameters": {}}}],
    }


def _anthropic_tool_request(system: object = None, *, tool_name: str = "Bash") -> dict:
    req: dict = {
        "model": "model-default",
        "tools": [{"name": tool_name, "description": "Run a command", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "Check the failing pod"}],
    }
    if system is not None:
        req["system"] = system
    return req


def _gemini_wire_tool_request(
    system_instruction: object = None,
    *,
    system_key: str = "systemInstruction",
    tool_name: str = "bash",
) -> dict:
    req: dict = {
        "model": "model-default",
        "tools": [{"functionDeclarations": [{"name": tool_name, "description": "Run shell command"}]}],
        "contents": [{"role": "user", "parts": [{"text": "Why is checkout crashing?"}]}],
    }
    if system_instruction is not None:
        req[system_key] = system_instruction
    return req


class TestGemmaBatchHintHook(unittest.TestCase):
    def setUp(self):
        self.hook = _load(_CHART_FILE)

    def test_is_gemma_model_matches_gemma_and_excludes_gemini_and_non_gemma(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LITELLM_GEMMA_MODEL_PREFIXES", None)
            for model in (
                "hosted_vllm/gemma-4-26b-a4b-it",
                "openai/google/gemma-3-27b-it",
                "vertex_ai/publishers/google/models/gemma-3-27b-it",
                "ollama/gemma3:27b",
                "gemma-4-26b-a4b-it",
                "hosted_vllm/GEMMA-4-26B",
            ):
                with self.subTest(gemma=model):
                    self.assertTrue(self.hook.is_gemma_model(model))

            for model in (
                "vertex_ai/gemini-3.8-flash",
                "vertex_ai/gemini-4-argon",
                "gemini/gemini-2.5-pro",
                "vertex_ai/publishers/google/models/gemini-3.5-pro",
                "vertex_ai/claude-opus-5",
                "anthropic/claude-sonnet-4",
                "openai/gpt-5.4",
                "openai/g4-mini",
                "azure/g4-turbo",
                "hosted_vllm/qwen-2.5-coder",
                "",
            ):
                with self.subTest(non_gemma=model):
                    self.assertFalse(self.hook.is_gemma_model(model))

    def test_custom_gemma_prefix_env_opt_in(self):
        with mock.patch.dict(os.environ, {"LITELLM_GEMMA_MODEL_PREFIXES": "gemma,custom-gemma-"}):
            self.assertTrue(self.hook.is_gemma_model("hosted_vllm/custom-gemma-26b"))
            self.assertTrue(self.hook.is_gemma_model("hosted_vllm/gemma-4-26b-a4b-it"))
            self.assertFalse(self.hook.is_gemma_model("vertex_ai/gemini-3.8-flash"))

    def test_openai_string_block_developer_empty_none_and_missing_system(self):
        # 1. Existing string system message
        req = _openai_tool_request("You are a GKE agent.")
        self.assertTrue(self.hook.inject_gemma_batch_hint(req))
        self.assertEqual(req["messages"][0]["content"], f"You are a GKE agent.\n\n{_HINT}")

        # 2. Existing developer role message
        req_dev = _openai_tool_request("Developer guidance.", system_role="developer")
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_dev))
        self.assertEqual(req_dev["messages"][0]["content"], f"Developer guidance.\n\n{_HINT}")

        # 3. Existing list-of-blocks system message (does not mutate original block)
        orig_block = {"type": "text", "text": "You are a GKE agent."}
        req_blocks = _openai_tool_request([orig_block])
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_blocks))
        self.assertEqual(orig_block, {"type": "text", "text": "You are a GKE agent."})
        self.assertEqual(
            req_blocks["messages"][0]["content"],
            [orig_block, {"type": "text", "text": _HINT}],
        )

        # 4. Empty string and None system content
        req_empty = _openai_tool_request("")
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_empty))
        self.assertEqual(req_empty["messages"][0]["content"], _HINT)

        req_none = _openai_tool_request(None)
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_none))
        self.assertEqual(req_none["messages"][0]["content"], _HINT)

        # 5. Unexpected non-string/non-list system content is left untouched
        req_bad = _openai_tool_request(42)
        self.assertFalse(self.hook.inject_gemma_batch_hint(req_bad))
        self.assertEqual(req_bad["messages"][0]["content"], 42)

        # 6. No system message yet: prepends one
        req_no_sys = _openai_tool_request(system_content=False)
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_no_sys))
        self.assertEqual(req_no_sys["messages"][0], {"role": "system", "content": _HINT})
        self.assertEqual(len(req_no_sys["messages"]), 2)

    def test_anthropic_string_block_and_missing_system(self):
        req_str = _anthropic_tool_request(system="You are a cluster worker.")
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_str, call_type="anthropic_messages"))
        self.assertEqual(req_str["system"], f"You are a cluster worker.\n\n{_HINT}")

        req_blocks = _anthropic_tool_request(system=[{"type": "text", "text": "Base prompt."}])
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_blocks, call_type="anthropic_messages"))
        self.assertEqual(
            req_blocks["system"],
            [{"type": "text", "text": "Base prompt."}, {"type": "text", "text": _HINT}],
        )

        req_missing = _anthropic_tool_request(system=None)
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_missing, call_type="anthropic_messages"))
        self.assertEqual(req_missing["system"], _HINT)
        self.assertEqual(len(req_missing["messages"]), 1)

    def test_gemini_wire_core_agent_system_instruction_and_missing_system(self):
        # 1. Existing systemInstruction with parts list (does not mutate original parts list)
        orig_parts = [{"text": "You are a cluster agent."}]
        req = _gemini_wire_tool_request({"parts": orig_parts})
        self.assertTrue(self.hook.inject_gemma_batch_hint(req, call_type="agenerate_content_stream"))
        self.assertEqual(len(orig_parts), 1)
        self.assertEqual(
            req["systemInstruction"]["parts"],
            [{"text": "You are a cluster agent."}, {"text": _HINT}],
        )
        # Re-entry is idempotent
        after_first = copy.deepcopy(req)
        self.assertFalse(self.hook.inject_gemma_batch_hint(req, call_type="agenerate_content_stream"))
        self.assertEqual(req, after_first)

        # 2. snake_case system_instruction string
        req_snake = _gemini_wire_tool_request("Cluster persona.", system_key="system_instruction")
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_snake, call_type="agenerate_content"))
        self.assertEqual(req_snake["system_instruction"], f"Cluster persona.\n\n{_HINT}")

        # 3. Missing systemInstruction creates one without mutating contents
        req_missing = _gemini_wire_tool_request(None)
        self.assertTrue(self.hook.inject_gemma_batch_hint(req_missing, call_type="agenerate_content_stream"))
        self.assertEqual(req_missing["systemInstruction"], {"parts": [{"text": _HINT}]})
        self.assertEqual(len(req_missing["contents"]), 1)

    def test_gemini_wire_roleless_opening_turn_with_hint_skips_injection(self):
        for opening_turn in (
            {"parts": [{"text": f"Check pods. {_HINT}"}]},
            {"role": "", "parts": [{"text": f"Check pods. {_HINT}"}]},
        ):
            with self.subTest(opening_turn=opening_turn):
                req = _gemini_wire_tool_request(None)
                req["contents"] = [opening_turn]
                before = copy.deepcopy(req)
                self.assertFalse(self.hook.inject_gemma_batch_hint(req, call_type="agenerate_content"))
                self.assertEqual(req, before)
                self.assertNotIn("systemInstruction", req)

    def test_gemini_wire_roleless_opening_turn_without_hint_injects_system_instruction(self):
        req = _gemini_wire_tool_request(None)
        req["contents"] = [{"parts": [{"text": "Why is checkout crashing?"}]}]
        self.assertTrue(self.hook.inject_gemma_batch_hint(req, call_type="agenerate_content"))
        self.assertEqual(req["systemInstruction"], {"parts": [{"text": _HINT}]})
        self.assertEqual(req["contents"], [{"parts": [{"text": "Why is checkout crashing?"}]}])

    def test_gemini_wire_roleless_opening_turn_stops_before_later_model_turn_quoting_hint(self):
        req = _gemini_wire_tool_request(None)
        req["contents"] = [
            {"parts": [{"text": "Why is checkout crashing?"}]},
            {"role": "model", "parts": [{"text": f"Gateway docs quote: {_HINT}"}]},
        ]
        self.assertTrue(self.hook.inject_gemma_batch_hint(req, call_type="agenerate_content"))
        self.assertEqual(req["systemInstruction"], {"parts": [{"text": _HINT}]})

    def test_skips_non_shell_callers_tool_free_requests_and_malformed_payloads(self):
        # Planning Agent: has tools, but none are shell tools
        planner = _openai_tool_request(tool_name="kanban_create")
        before_planner = copy.deepcopy(planner)
        self.assertFalse(self.hook.inject_gemma_batch_hint(planner))
        self.assertEqual(planner, before_planner)

        # core-agent request with only read_file (no bash)
        non_shell_core = _gemini_wire_tool_request({"parts": [{"text": "Persona"}]}, tool_name="read_file")
        before_core = copy.deepcopy(non_shell_core)
        self.assertFalse(self.hook.inject_gemma_batch_hint(non_shell_core, call_type="agenerate_content_stream"))
        self.assertEqual(non_shell_core, before_core)

        # Tool-free probe
        no_tools = {"model": "model-default", "messages": [{"role": "user", "content": "Reply with one word: ok"}]}
        before = copy.deepcopy(no_tools)
        self.assertFalse(self.hook.inject_gemma_batch_hint(no_tools))
        self.assertEqual(no_tools, before)

        empty_tools = {"model": "model-default", "messages": [{"role": "user", "content": "hi"}], "tools": []}
        self.assertFalse(self.hook.inject_gemma_batch_hint(empty_tools))

        # Already present in opening user prompt without trailing period
        user_has_it = _openai_tool_request()
        user_has_it["messages"][1]["content"] = (
            "Check checkout. Batch independent read-only kubectl/gcloud commands in parallel "
            "and stop once the root cause is confirmed"
        )
        before_user = copy.deepcopy(user_has_it)
        self.assertFalse(self.hook.inject_gemma_batch_hint(user_has_it))
        self.assertEqual(user_has_it, before_user)

        for odd in (None, [], {"tools": "not-a-list"}, {"tools": [{"name": "bash"}], "messages": "not-a-list"}):
            with self.subTest(odd=odd):
                self.assertFalse(self.hook.inject_gemma_batch_hint(odd))

    def test_mid_conversation_tool_output_quoting_hint_does_not_suppress_system_injection(self):
        """Preserves prefix-cache stability when a later tool/assistant turn quotes the hint text."""
        req = _openai_tool_request("You are a GKE platform agent.")
        req["messages"].extend(
            [
                {"role": "assistant", "content": "Reading gateway docs."},
                {"role": "tool", "content": f"Docs mention: {_HINT}"},
            ]
        )
        self.assertTrue(self.hook.inject_gemma_batch_hint(req))
        self.assertIn(_HINT, req["messages"][0]["content"])

    def test_hook_injects_only_for_gemma_and_never_touches_gemini_or_mixed_groups(self):
        router = _Router(
            {
                "model-default": ["hosted_vllm/gemma-4-26b-a4b-it"],
                "gemini": ["vertex_ai/gemini-3.8-flash"],
                "claude": ["vertex_ai/claude-opus-5"],
                "mixed": ["hosted_vllm/gemma-4-26b-a4b-it", "vertex_ai/gemini-3.8-flash"],
            }
        )
        self.hook._router = lambda: router

        gemma_req = _openai_tool_request()
        with self.assertLogs("kube_agents.litellm_gemma_batch_hint", level="INFO") as logs:
            asyncio.run(self.hook.proxy_handler_instance.async_pre_call_hook(None, None, gemma_req, "acompletion"))
        self.assertIn(_HINT, gemma_req["messages"][0]["content"])
        self.assertIn("injected parallel read-only hint", logs.output[0])

        for alias in ("gemini", "claude", "mixed", "unknown-alias"):
            with self.subTest(alias=alias):
                other = _openai_tool_request()
                other["model"] = alias
                expected = copy.deepcopy(other)
                asyncio.run(self.hook.proxy_handler_instance.async_pre_call_hook(None, None, other, "acompletion"))
                self.assertEqual(other, expected)

    def test_unknown_alias_preserves_blind_warning_and_router_errors_warn_once(self):
        router = _Router({"model-default": ["hosted_vllm/gemma-4-26b-a4b-it"]})
        self.hook._router = lambda: router
        self.hook._blind_warned = False

        unknown = _openai_tool_request()
        unknown["model"] = "nonexistent-alias"
        expected = copy.deepcopy(unknown)
        with self.assertNoLogs("kube_agents.litellm_gemma_batch_hint", level="WARNING"):
            asyncio.run(self.hook.proxy_handler_instance.async_pre_call_hook(None, None, unknown, "acompletion"))
        self.assertEqual(unknown, expected)
        self.assertFalse(self.hook._blind_warned)

        # A throwing router logs the one-shot warning and leaves requests untouched
        self.hook._router = lambda: _BrokenRouter()
        req = _openai_tool_request()
        expected_req = copy.deepcopy(req)
        with self.assertLogs("kube_agents.litellm_gemma_batch_hint", level="WARNING") as logs:
            asyncio.run(self.hook.proxy_handler_instance.async_pre_call_hook(None, None, req, "acompletion"))
            asyncio.run(self.hook.proxy_handler_instance.async_pre_call_hook(None, None, req, "acompletion"))
        self.assertEqual(req, expected_req)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("hook inactive", logs.output[0])

    def test_a_blind_hook_leaves_the_request_alone_and_warns_once(self):
        self.hook._router = lambda: None
        self.hook._blind_warned = False
        req = _openai_tool_request()
        expected = copy.deepcopy(req)
        with self.assertLogs("kube_agents.litellm_gemma_batch_hint", level="WARNING") as logs:
            asyncio.run(self.hook.proxy_handler_instance.async_pre_call_hook(None, None, req, "acompletion"))
            asyncio.run(self.hook.proxy_handler_instance.async_pre_call_hook(None, None, req, "acompletion"))
        self.assertEqual(req, expected)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("hook inactive", logs.output[0])


@unittest.skipUnless(importlib.util.find_spec("litellm"), "litellm is not installed")
class TestAgainstARealRouter(unittest.TestCase):
    def test_proxy_loads_by_callbacks_string_and_reads_router(self):
        import litellm.proxy.proxy_server as proxy_server
        from litellm import Router
        from litellm.proxy.types_utils.utils import get_instance_fn

        instance = get_instance_fn(_CALLBACK, config_file_path=str(_CHART_FILE.parent / "config.yaml"))
        router = Router(
            model_list=[
                {
                    "model_name": "model-default",
                    "litellm_params": {
                        "model": "hosted_vllm/gemma-4-26b-a4b-it",
                        "api_base": "http://gemma-server.kubeagents-system.svc.cluster.local:8000/v1",
                        "api_key": "not-needed",
                    },
                },
                {
                    "model_name": "gemini-direct",
                    "litellm_params": {"model": "vertex_ai/gemini-3.8-flash"},
                },
            ]
        )
        previous = proxy_server.llm_router
        proxy_server.llm_router = router
        try:
            gemma_req = _openai_tool_request()
            asyncio.run(instance.async_pre_call_hook(None, None, gemma_req, "acompletion"))
            self.assertIn(_HINT, gemma_req["messages"][0]["content"])

            gemini_req = _openai_tool_request()
            gemini_req["model"] = "gemini-direct"
            expected = copy.deepcopy(gemini_req)
            asyncio.run(instance.async_pre_call_hook(None, None, gemini_req, "acompletion"))
            self.assertEqual(gemini_req, expected)
        finally:
            proxy_server.llm_router = previous


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class TestChartRender(unittest.TestCase):
    def _documents(self, extra_args: list[str]) -> list[dict]:
        proc = subprocess.run(_HELM_BASE_ARGS + extra_args, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [d for d in yaml.safe_load_all(proc.stdout) if d]

    def test_every_render_ships_registers_and_mounts_it(self):
        for args in (
            [],
            ["--set", "litellm.otel=true"],
            [
                "--set-string",
                "litellm.modelProvider=openai_compatible",
                "--set-string",
                "litellm.modelDefaultName=gemma-4-26b-a4b-it",
                "--set-string",
                "litellm.openaiCompatible.apiBase=http://gemma-server.kubeagents-system.svc.cluster.local:8000/v1",
                "--set",
                "litellm.openaiCompatible.targetPort=8000",
            ],
            ["--set-string", "litellm.modelProvider=vertex_ai", "--set-string", "litellm.modelDefaultName=gemini-3.8-flash"],
            ["--set", "litellm.redaction.enabled=true"],
        ):
            with self.subTest(args=args):
                documents = self._documents(args)
                configmap = next(d for d in documents if d["kind"] == "ConfigMap")
                self.assertEqual(configmap["data"][_KEY], _CHART_FILE.read_text())
                config = yaml.safe_load(configmap["data"]["config.yaml"])
                self.assertIn(_CALLBACK, config["litellm_settings"]["callbacks"])
                deployment = next(d for d in documents if d["kind"] == "Deployment")
                mounts = deployment["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
                self.assertIn({"name": "config-volume", "mountPath": _MOUNT, "subPath": _KEY}, mounts)

    def test_an_edit_to_the_hook_rolls_the_pods(self):
        with tempfile.TemporaryDirectory(prefix="gemma-batch-hint-chart-") as tmp:
            chart = pathlib.Path(tmp) / _CHART.name
            shutil.copytree(_CHART, chart)
            args = [str(chart) if a == str(_CHART) else a for a in _HELM_BASE_ARGS]

            def checksum() -> str:
                proc = subprocess.run(args, capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                deployment = next(d for d in yaml.safe_load_all(proc.stdout) if d and d["kind"] == "Deployment")
                return deployment["spec"]["template"]["metadata"]["annotations"]["checksum/config"]

            before = checksum()
            hook_file = chart / "files" / _KEY
            hook_file.write_text(hook_file.read_text() + "\n# checksum probe\n")
            after = checksum()
            self.assertNotEqual(before, after)


if __name__ == "__main__":
    unittest.main()
