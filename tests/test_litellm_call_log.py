"""The gateway's call log: one line per LiteLLM call, and never a body or a credential.

The worker's gateway proxy logs each model call with LiteLLM's call ID. The
chart's call-log hook (charts/kube-agents/files/litellm_call_log_callback.py)
logs the gateway's side of the same call, to stderr, which ships to Cloud
Logging. These tests hold that a line carries only its fixed fields (no
message, body, header, key or exception text, however the call is filled),
that every chart render ships, registers and mounts the hook, and that the
rendered config turns on none of LiteLLM's own body logging. The render cases
need `helm` and skip without it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import io
import json
import pathlib
import shutil
import subprocess
import sys
import types
import unittest
from contextlib import redirect_stderr

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_FILE = _CHART / "files" / "litellm_call_log_callback.py"
_CALLBACK = "litellm_call_log_callback.proxy_handler_instance"
_KEY = "litellm_call_log_callback.py"
_MOUNT = "/app/litellm_call_log_callback.py"
_HELM = [
    "helm", "template", "test-release", str(_CHART),
    "--set-string", "platformAgent.harness.clusterName=test-cluster",
    "--set-string", "platformAgent.harness.location=us-central1",
    "--set-string", "platformAgent.harness.projectId=test-project",
    "-s", "templates/litellm.yaml",
]
_SECRET = "sk-SECRET-do-not-log"


def _load():
    if "litellm" not in sys.modules and importlib.util.find_spec("litellm") is None:
        litellm = types.ModuleType("litellm")
        integrations = types.ModuleType("litellm.integrations")
        custom_logger = types.ModuleType("litellm.integrations.custom_logger")
        custom_logger.CustomLogger = type("CustomLogger", (), {})
        sys.modules.update({"litellm": litellm, "litellm.integrations": integrations,
                            "litellm.integrations.custom_logger": custom_logger})
    spec = importlib.util.spec_from_file_location(_FILE.stem, _FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Choice:
    def __init__(self, reason):
        self.finish_reason = reason
        self.message = {"content": _SECRET}


class _Response:
    def __init__(self, reason):
        self.choices = [_Choice(reason)]


def _kwargs(**extra):
    out = {
        "litellm_call_id": "9da8bda6-85a0-4b7e-b4f3-7ee2bc11bc0a",
        "model": "gemini/gemini-4-argon",
        "stream": True,
        "messages": [{"role": "user", "content": _SECRET}],
        "api_key": _SECRET,
        "headers": {"Authorization": "Bearer " + _SECRET},
        "litellm_params": {"metadata": {"headers": {"authorization": _SECRET}}},
        "completion_start_time": dt.datetime(2026, 12, 15, 9, 29, 47, tzinfo=dt.timezone.utc),
    }
    out.update(extra)
    return out


class CallLogLineTest(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def emitted(self, fn, *args) -> list[dict]:
        buf = io.StringIO()
        with redirect_stderr(buf):
            result = fn(*args)
            if asyncio.iscoroutine(result):
                asyncio.run(result)
        return [json.loads(line) for line in buf.getvalue().splitlines()]

    def assert_clean(self, lines):
        text = json.dumps(lines)
        self.assertNotIn(_SECRET, text)
        for line in lines:
            self.assertLessEqual(set(line), self.mod.FIELDS)

    def test_a_streamed_success_logs_ids_timings_and_the_finish_reason(self):
        start = dt.datetime(2026, 12, 15, 9, 29, 43, tzinfo=dt.timezone.utc)
        end = dt.datetime(2026, 12, 15, 9, 29, 52, tzinfo=dt.timezone.utc)
        lines = self.emitted(self.mod.proxy_handler_instance.async_log_success_event, _kwargs(), _Response("stop"), start, end)
        self.assert_clean(lines)
        (line,) = lines
        self.assertEqual("litellm call finished", line["msg"])
        self.assertEqual("9da8bda6-85a0-4b7e-b4f3-7ee2bc11bc0a", line["callId"])
        self.assertEqual("success", line["status"])
        self.assertEqual("stop", line["finishReason"])
        self.assertEqual(9000, line["totalMs"])
        self.assertEqual(int(_kwargs()["completion_start_time"].timestamp() * 1000), line["firstChunkMs"])
        self.assertTrue(line["stream"])
        self.assertNotIn("model", line, "a refused request's model is what its caller wrote")

    def test_a_first_chunk_recorded_only_at_the_end_is_left_out(self):
        end = dt.datetime(2026, 12, 15, 9, 29, 52, tzinfo=dt.timezone.utc)
        lines = self.emitted(self.mod.proxy_handler_instance.async_log_success_event,
                             _kwargs(completion_start_time=end), _Response("stop"), None, end)
        self.assertNotIn("firstChunkMs", lines[0])

    def test_a_caller_chosen_call_id_that_is_not_a_uuid_is_not_logged(self):
        for call_id in ("sk-CALLER-chosen-id-5678", "9DA8BDA6-85A0-4B7E-B4F3-7EE2BC11BC0A", "a" * 36):
            with self.subTest(call_id=call_id):
                self.assertEqual([], self.emitted(self.mod.proxy_handler_instance.async_log_success_event,
                                                  _kwargs(litellm_call_id=call_id), _Response("stop"), None, None))

    def test_a_failure_logs_only_the_exception_class(self):
        exc = RuntimeError("upstream said " + _SECRET)
        lines = self.emitted(self.mod.proxy_handler_instance.async_log_failure_event, _kwargs(exception=exc), None, None, None)
        self.assert_clean(lines)
        self.assertEqual("RuntimeError", lines[0]["error"])
        self.assertEqual("failure", lines[0]["status"])

    def test_the_start_line_reads_no_message(self):
        lines = self.emitted(self.mod.proxy_handler_instance.log_pre_api_call, "m", [{"content": _SECRET}], _kwargs())
        self.assert_clean(lines)
        self.assertEqual("litellm call started", lines[0]["msg"])
        self.assertIn("upstreamMs", lines[0])
        self.assertNotIn("startMs", lines[0])

    def test_odd_values_are_dropped_not_copied(self):
        lines = self.emitted(self.mod.proxy_handler_instance.async_log_success_event,
                             _kwargs(model="model\n" + _SECRET + " x", stream="yes"), _Response("stop: " + _SECRET), None, None)
        self.assert_clean(lines)
        self.assertFalse(lines[0]["stream"])
        self.assertNotIn("finishReason", lines[0])

    def test_a_call_with_no_usable_id_logs_nothing(self):
        for call_id in (None, "", "id with spaces", "x" * 200):
            with self.subTest(call_id=call_id):
                self.assertEqual([], self.emitted(self.mod.proxy_handler_instance.async_log_success_event,
                                                  _kwargs(litellm_call_id=call_id), _Response("stop"), None, None))

    def test_call_id_fallback_handles_malformed_and_nested_metadata(self):
        malformed = [
            {"litellm_params": {"metadata": None}},
            {"litellm_params": "not-a-dict"},
            {"litellm_params": [1, 2, 3]},
            {"metadata": None},
            {"metadata": "not-a-dict"},
            {"litellm_params": {"metadata": "not-a-dict"}},
        ]
        for kwargs in malformed:
            with self.subTest(kwargs=kwargs):
                self.assertIsNone(self.mod.build_line("litellm call finished", kwargs))

        valid_uuid = "9da8bda6-85a0-4b7e-b4f3-7ee2bc11bc0a"
        nested_cases = [
            ({"litellm_params": {"metadata": {"litellm_call_id": valid_uuid}}}, valid_uuid),
            ({"litellm_params": {"litellm_call_id": valid_uuid, "metadata": None}}, valid_uuid),
            ({"metadata": {"litellm_call_id": valid_uuid}, "litellm_params": None}, valid_uuid),
        ]
        for kwargs, expected_id in nested_cases:
            with self.subTest(kwargs=kwargs):
                line = self.mod.build_line("litellm call finished", kwargs)
                self.assertIsNotNone(line)
                self.assertEqual(expected_id, line["callId"])

    def test_a_write_that_fails_does_not_raise(self):
        class Broken(io.StringIO):
            def write(self, s):
                raise OSError("disk")

        with redirect_stderr(Broken()):
            asyncio.run(self.mod.proxy_handler_instance.async_log_success_event(_kwargs(), _Response("stop"), None, None))

    def test_a_streamed_call_where_client_disconnects_mid_stream_logs_cancelled(self):
        start = dt.datetime(2026, 12, 15, 9, 29, 43, tzinfo=dt.timezone.utc)
        first_chunk = dt.datetime(2026, 12, 15, 9, 29, 47, tzinfo=dt.timezone.utc)
        kwargs = _kwargs(start_time=start, completion_start_time=first_chunk)

        async def _run():
            async def mock_stream():
                yield {"choices": [{"delta": {"content": "hello"}}]}
                yield {"choices": [{"delta": {"content": " world"}}]}

            gen = self.mod.proxy_handler_instance.async_post_call_streaming_iterator_hook(None, mock_stream(), kwargs)
            first = await gen.__anext__()
            self.assertEqual({"choices": [{"delta": {"content": "hello"}}]}, first)
            await gen.aclose()

        buf = io.StringIO()
        with redirect_stderr(buf):
            asyncio.run(_run())

        lines = [json.loads(line) for line in buf.getvalue().splitlines()]
        self.assert_clean(lines)
        (line,) = lines
        self.assertEqual("litellm call finished", line["msg"])
        self.assertEqual("9da8bda6-85a0-4b7e-b4f3-7ee2bc11bc0a", line["callId"])
        self.assertEqual("cancelled", line["status"])
        self.assertTrue(line["stream"])
        self.assertIn("startMs", line)
        self.assertIn("endMs", line)
        self.assertIn("totalMs", line)
        self.assertIn("firstChunkMs", line)
        self.assertNotIn("finishReason", line)
        self.assertNotIn("error", line)
        self.assertNotIn("model", line)

        # A deferred success or failure event from LiteLLM stream cleanup does not emit a duplicate line
        subsequent_lines = self.emitted(
            self.mod.proxy_handler_instance.async_log_success_event,
            kwargs,
            _Response("stop"),
            start,
            dt.datetime(2026, 12, 15, 9, 29, 50, tzinfo=dt.timezone.utc),
        )
        self.assertEqual([], subsequent_lines)

    def test_a_streamed_call_where_client_disconnects_before_first_chunk(self):
        start = dt.datetime(2026, 12, 15, 9, 29, 43, tzinfo=dt.timezone.utc)
        kwargs = _kwargs(start_time=start)
        kwargs.pop("completion_start_time", None)

        async def _run():
            async def mock_stalled_stream():
                await asyncio.sleep(5)
                yield {"choices": [{"delta": {"content": "never reached"}}]}

            gen = self.mod.proxy_handler_instance.async_post_call_streaming_iterator_hook(None, mock_stalled_stream(), kwargs)
            task = asyncio.create_task(gen.__anext__())
            await asyncio.sleep(0.01)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await gen.aclose()

        buf = io.StringIO()
        with redirect_stderr(buf):
            asyncio.run(_run())

        lines = [json.loads(line) for line in buf.getvalue().splitlines()]
        self.assert_clean(lines)
        (line,) = lines
        self.assertEqual("litellm call finished", line["msg"])
        self.assertEqual("cancelled", line["status"])
        self.assertNotIn("firstChunkMs", line)
        self.assertIn("startMs", line)
        self.assertIn("endMs", line)
        self.assertIn("totalMs", line)

    def test_a_stream_that_completes_normally_does_not_log_cancelled_from_iterator_hook(self):
        kwargs = _kwargs()

        async def _run():
            async def mock_stream():
                yield {"choices": [{"delta": {"content": "chunk"}}]}

            gen = self.mod.proxy_handler_instance.async_post_call_streaming_iterator_hook(None, mock_stream(), kwargs)
            items = []
            async for item in gen:
                items.append(item)
            await gen.aclose()
            return items

        buf = io.StringIO()
        with redirect_stderr(buf):
            items = asyncio.run(_run())

        self.assertEqual([{"choices": [{"delta": {"content": "chunk"}}]}], items)
        self.assertEqual("", buf.getvalue())


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class CallLogRenderTest(unittest.TestCase):
    def documents(self):
        proc = subprocess.run(_HELM, capture_output=True, text=True, check=False)
        self.assertEqual(0, proc.returncode, proc.stderr)
        return [d for d in yaml.safe_load_all(proc.stdout) if d]

    def test_every_render_ships_registers_and_mounts_it(self):
        docs = self.documents()
        configmap = next(d for d in docs if d["kind"] == "ConfigMap" and "config.yaml" in d.get("data", {}))
        self.assertEqual(_FILE.read_text(encoding="utf-8").strip(), configmap["data"][_KEY].strip())
        config = yaml.safe_load(configmap["data"]["config.yaml"])
        self.assertIn(_CALLBACK, config["litellm_settings"]["callbacks"])
        deployment = next(d for d in docs if d["kind"] == "Deployment")
        mounts = [m for c in deployment["spec"]["template"]["spec"]["containers"] for m in c.get("volumeMounts", [])]
        self.assertIn({"name": "config-volume", "mountPath": _MOUNT, "subPath": _KEY}, mounts)

    def test_no_body_logging_is_turned_on(self):
        docs = self.documents()
        configmap = next(d for d in docs if d["kind"] == "ConfigMap" and "config.yaml" in d.get("data", {}))
        config = yaml.safe_load(configmap["data"]["config.yaml"])
        for section in ("litellm_settings", "general_settings"):
            settings = config.get(section) or {}
            for key in ("set_verbose", "detailed_debug", "json_logs", "store_prompts_in_spend_logs", "log_raw_request_response"):
                self.assertFalse(settings.get(key), f"{section}.{key} would log bodies")
        deployment = next(d for d in docs if d["kind"] == "Deployment")
        for container in deployment["spec"]["template"]["spec"]["containers"]:
            env = {e["name"]: e.get("value") for e in container.get("env", [])}
            self.assertNotIn(str(env.get("LITELLM_LOG", "")).upper(), {"DEBUG"})
            for arg in container.get("args", []) + container.get("command", []):
                self.assertNotIn("--detailed_debug", str(arg))
                self.assertNotIn("--debug", str(arg))


if __name__ == "__main__":
    unittest.main()
