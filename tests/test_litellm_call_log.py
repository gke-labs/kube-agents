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

import ast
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
from types import SimpleNamespace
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


class _ReasonChoice:
    def __init__(self, reason, fields=None):
        self.finish_reason = reason
        self.provider_specific_fields = fields
        self.message = {"content": _SECRET}


class _ReasonResponse:
    def __init__(self, reason, fields=None, safety=None, hidden=None):
        self.choices = [_ReasonChoice(reason, fields)]
        if safety is not None:
            self.vertex_ai_safety_results = safety
        self._hidden_params = hidden or {}


def _gemini_body(**extra):
    body = {"usageMetadata": {"promptTokenCount": 3}, "modelVersion": "gemini-4-argon"}
    body.update(extra)
    return json.dumps(body)


_BLOCKED_RATING = {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "probability": "HIGH", "blocked": True,
                   "severity": "HARM_SEVERITY_HIGH", "probabilityScore": 0.93}
_QUIET_RATING = {"category": "HARM_CATEGORY_HARASSMENT", "probability": "NEGLIGIBLE"}


class ProviderReasonTest(unittest.TestCase):
    """The provider's own finish and block reasons on a `litellm call finished` line (#10308)."""

    def setUp(self):
        self.mod = _load()

    def finished(self, response, **kwargs) -> dict:
        buf = io.StringIO()
        with redirect_stderr(buf):
            asyncio.run(self.mod.proxy_handler_instance.async_log_success_event(_kwargs(**kwargs), response, None, None))
        (line,) = [json.loads(raw) for raw in buf.getvalue().splitlines()]
        self.assertNotIn(_SECRET, json.dumps(line))
        self.assertLessEqual(set(line), self.mod.FIELDS)
        return line

    def test_a_native_finish_reason_is_read_from_an_object_or_a_dict_response(self):
        as_object = _ReasonResponse("content_filter", {"native_finish_reason": "OTHER"})
        as_dict = {"choices": [{"finish_reason": "content_filter", "message": {"content": _SECRET},
                                "provider_specific_fields": {"native_finish_reason": "OTHER"}}]}
        for response in (as_object, as_dict):
            with self.subTest(response=type(response).__name__):
                line = self.finished(response)
                self.assertEqual("content_filter", line["finishReason"])
                self.assertEqual("OTHER", line["nativeFinishReason"])

    def test_a_gemini_candidate_finish_reason_safety_is_read_from_the_raw_answer(self):
        body = _gemini_body(candidates=[{"finishReason": "SAFETY", "safetyRatings": [_BLOCKED_RATING, _QUIET_RATING],
                                         "finishMessage": _SECRET}])
        line = self.finished(_Response("content_filter"), original_response=body)
        self.assertEqual("SAFETY", line["nativeFinishReason"])
        self.assertEqual([{"blocked": True, "category": "HARM_CATEGORY_DANGEROUS_CONTENT", "probability": "HIGH"}],
                         line["safetyRatings"])

    def test_a_prompt_feedback_block_reason_is_read_from_the_raw_answer(self):
        body = _gemini_body(promptFeedback={"blockReason": "PROHIBITED_CONTENT", "blockReasonMessage": _SECRET,
                                            "safetyRatings": [_QUIET_RATING]})
        line = self.finished(_Response("content_filter"), original_response=body)
        self.assertEqual("PROHIBITED_CONTENT", line["blockReason"])
        self.assertNotIn("nativeFinishReason", line)
        self.assertNotIn("safetyRatings", line, "a negligible, unblocked rating is not why the filter fired")

    def test_a_prompt_block_logs_its_blocked_and_notable_prompt_ratings(self):
        notable = {"category": "HARM_CATEGORY_HARASSMENT", "probability": "MEDIUM"}
        body = _gemini_body(promptFeedback={"blockReason": "SAFETY", "safetyRatings": [_QUIET_RATING, notable, _BLOCKED_RATING]})
        line = self.finished(_Response("content_filter"), original_response=body)
        self.assertEqual("SAFETY", line["blockReason"])
        self.assertEqual([{"blocked": True, "category": "HARM_CATEGORY_DANGEROUS_CONTENT", "probability": "HIGH"},
                          {"category": "HARM_CATEGORY_HARASSMENT", "probability": "MEDIUM"}], line["safetyRatings"])

    def test_blocked_safety_ratings_are_read_from_the_response_object(self):
        nested = [[_BLOCKED_RATING, _QUIET_RATING]]
        for response in (_ReasonResponse("content_filter", safety=nested),
                         _ReasonResponse("content_filter", hidden={"vertex_ai_safety_results": nested}),
                         {"choices": [{"finish_reason": "content_filter"}], "vertex_ai_safety_results": nested}):
            with self.subTest(response=type(response).__name__):
                line = self.finished(response)
                self.assertEqual([{"blocked": True, "category": "HARM_CATEGORY_DANGEROUS_CONTENT", "probability": "HIGH"}],
                                 line["safetyRatings"])

    def test_a_streamed_answer_repeating_a_rating_per_chunk_logs_it_once(self):
        per_chunk = [[_BLOCKED_RATING], [_BLOCKED_RATING], [_BLOCKED_RATING]]
        line = self.finished(_ReasonResponse("content_filter", safety=per_chunk))
        self.assertEqual(1, len(line["safetyRatings"]))

    def test_an_anthropic_content_filter_logs_the_refusal_kept_on_the_message(self):
        # LiteLLM's Anthropic route: finish_reason mapped to content_filter, the refusal kept on the message.
        as_dict = {"choices": [{"finish_reason": "content_filter", "provider_specific_fields": None,
                                "message": {"content": None, "provider_specific_fields": {
                                    "stop_reason": "refusal", "stop_details": {"explanation": _SECRET}}}}]}
        choice = _ReasonChoice("content_filter")
        choice.message = types.SimpleNamespace(content=None, provider_specific_fields={"stop_reason": "refusal"})
        as_object = types.SimpleNamespace(choices=[choice])
        for response in (as_dict, as_object):
            with self.subTest(response=type(response).__name__):
                line = self.finished(response)
                self.assertEqual("content_filter", line["finishReason"])
                self.assertEqual("refusal", line["nativeFinishReason"])

    def test_an_ordinary_gemini_finish_keeps_its_native_reason_off_the_line(self):
        # LiteLLM's non-streamed Gemini route sets native_finish_reason on every choice, STOP included.
        for reason, native in (("stop", "STOP"), ("length", "MAX_TOKENS"), ("stop", "MALFORMED_FUNCTION_CALL")):
            with self.subTest(native=native):
                line = self.finished(_ReasonResponse(reason, {"native_finish_reason": native},
                                                     safety=[[_BLOCKED_RATING]]))
                self.assertEqual({"nativeFinishReason", "blockReason", "safetyRatings"} & set(line), set())

    def test_an_answer_without_provider_reasons_logs_the_same_line_as_before(self):
        start = dt.datetime(2026, 12, 15, 9, 29, 43, tzinfo=dt.timezone.utc)
        end = dt.datetime(2026, 12, 15, 9, 29, 52, tzinfo=dt.timezone.utc)
        expected = ('{"callId":"9da8bda6-85a0-4b7e-b4f3-7ee2bc11bc0a","endMs":1797326992000,"finishReason":"stop",'
                    '"firstChunkMs":1797326987000,"msg":"litellm call finished","startMs":1797326983000,'
                    '"status":"success","stream":true,"totalMs":9000}\n')
        for response in (_Response("stop"), _ReasonResponse("stop", {}, safety=[], hidden={}),
                         _ReasonResponse("stop", safety=[[_QUIET_RATING]])):
            with self.subTest(response=response):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    asyncio.run(self.mod.proxy_handler_instance.async_log_success_event(
                        _kwargs(original_response=_gemini_body(promptFeedback={"blockReason": "SAFETY"})),
                        response, start, end))
                self.assertEqual(expected, buf.getvalue())

    def test_hostile_reason_values_are_dropped_not_copied(self):
        hostile = ["SAFETY " + _SECRET, "SAFETY because you asked", "SAFETY\n", _SECRET, "A" * 65, "", 7, None, {"reason": _SECRET}, ["SAFETY"]]
        for value in hostile:
            with self.subTest(value=value):
                rating = {"category": value, "probability": "HIGH", "blocked": True}
                body = _gemini_body(candidates=[{"finishReason": value, "safetyRatings": [rating]}],
                                    promptFeedback={"blockReason": value})
                line = self.finished(_ReasonResponse("content_filter", {"native_finish_reason": value},
                                                     safety=[[rating, _SECRET, [_SECRET]]]),
                                     original_response=body)
                for key in ("nativeFinishReason", "blockReason", "safetyRatings"):
                    self.assertNotIn(key, line)

    def test_a_rating_with_a_text_probability_keeps_only_its_enum_fields(self):
        rating = {"category": "HARM_CATEGORY_HATE_SPEECH", "probability": _SECRET, "blocked": "yes"}
        line = self.finished(_ReasonResponse("content_filter", safety=[[rating]]))
        self.assertNotIn("safetyRatings", line, "neither blocked nor a notable probability")
        rating = {"category": "HARM_CATEGORY_HATE_SPEECH", "probability": "HIGH: " + _SECRET, "blocked": True}
        line = self.finished(_ReasonResponse("content_filter", safety=[[rating]]))
        self.assertEqual([{"blocked": True, "category": "HARM_CATEGORY_HATE_SPEECH"}], line["safetyRatings"])

    def test_a_blocked_candidate_rating_is_kept_beside_quiet_prompt_ratings(self):
        body = _gemini_body(promptFeedback={"safetyRatings": [_QUIET_RATING]},
                            candidates=[{"finishReason": "SAFETY", "safetyRatings": [_BLOCKED_RATING]}])
        line = self.finished(_Response("content_filter"), original_response=body)
        self.assertEqual("HARM_CATEGORY_DANGEROUS_CONTENT", line["safetyRatings"][0]["category"])

    def test_the_cap_keeps_a_blocked_rating_that_comes_last(self):
        notable = [{"category": f"HARM_CATEGORY_{n}", "probability": p} for p in ("MEDIUM", "HIGH") for n in range(5)]
        line = self.finished(_ReasonResponse("content_filter", safety=[notable, [_BLOCKED_RATING]]))
        self.assertEqual(self.mod._SAFETY_RATINGS_LIMIT, len(line["safetyRatings"]))
        self.assertEqual({"blocked": True, "category": "HARM_CATEGORY_DANGEROUS_CONTENT", "probability": "HIGH"},
                         line["safetyRatings"][0])

    def test_the_rating_list_is_capped(self):
        ratings = [{"category": f"HARM_CATEGORY_{n}", "probability": "HIGH", "blocked": True} for n in range(50)]
        line = self.finished(_ReasonResponse("content_filter", safety=[ratings]))
        self.assertEqual(self.mod._SAFETY_RATINGS_LIMIT, len(line["safetyRatings"]))

    def test_a_raw_answer_is_read_only_for_a_content_filter_finish_and_a_bounded_size(self):
        body = _gemini_body(promptFeedback={"blockReason": "SAFETY"})
        self.assertNotIn("blockReason", self.finished(_Response("stop"), original_response=body))
        padded = _gemini_body(promptFeedback={"blockReason": "SAFETY"},
                              pad="x" * self.mod._ORIGINAL_RESPONSE_READ_LIMIT)
        self.assertNotIn("blockReason", self.finished(_Response("content_filter"), original_response=padded))
        for raw in ("first stream response received", "{not json", "[1, 2]", json.dumps({"candidates": "x"}), 12):
            with self.subTest(raw=raw):
                self.assertNotIn("blockReason", self.finished(_Response("content_filter"), original_response=raw))

    def test_a_failure_line_carries_no_provider_reason(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            asyncio.run(self.mod.proxy_handler_instance.async_log_failure_event(
                _kwargs(exception=RuntimeError("x"), original_response=_gemini_body(promptFeedback={"blockReason": "SAFETY"})),
                None, None, None))
        (line,) = [json.loads(raw) for raw in buf.getvalue().splitlines()]
        self.assertNotIn("blockReason", line)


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


# The replay key leaves litellm_call_log_callback.py out of the answer config
# whatever its bytes (hack/replay-proxy/litellm_key.py, GUARDED_FILES). These
# tests are what makes that safe: they pin what the logger may do, so a change
# that lets it touch a request or an answer fails here instead of silently
# changing answers the cache serves.
_OBSERVE_ONLY_HOOKS = {
    "log_pre_api_call",
    "async_log_success_event",
    "async_log_failure_event",
    "async_post_call_streaming_iterator_hook",
}
# The arguments LiteLLM hands a callback that a write into would reach the
# request, the answer or the messages.
_PROTECTED_NAMES = {"kwargs", "request_data", "response_obj", "messages"}
_MUTATING_METHODS = {"update", "pop", "popitem", "setdefault", "clear", "append", "extend", "insert", "remove",
                     "sort", "reverse", "__setitem__", "__delitem__", "__setattr__", "__delattr__", "__iadd__",
                     "__ior__", "__isub__", "add", "discard", "setitem", "delitem"}
_ATTRIBUTE_SETTERS = {"setattr", "delattr"}
# Names whose methods take the object they change as their first argument:
# `list.append(x, ...)`, `operator.setitem(x, ...)`, `object.__setattr__(x, ...)`.
_UNBOUND_OWNERS = {"list", "dict", "set", "object", "type", "operator"}


class ObserveOnlyGuardTest(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def test_the_logger_overrides_exactly_the_observe_only_hooks(self):
        # Any other hook (async_pre_call_hook, async_post_call_success_hook,
        # async_post_call_streaming_hook, ...) can edit a request or an answer.
        # Every class between the registered instance's type and CustomLogger,
        # so a subclass registered in CallLogger's place is read too. A
        # descriptor counts as well as a plain callable: a classmethod, a
        # staticmethod, a functools.partialmethod or a property can serve a
        # hook and is not callable in the class's namespace.
        defined = set()
        instance = self.mod.proxy_handler_instance
        for cls in type(instance).__mro__:
            if cls is self.mod.CustomLogger:
                break
            for name, value in vars(cls).items():
                if name in ("__getattr__", "__getattribute__"):
                    self.fail(f"{cls.__name__} defines {name}, which could serve any hook")
                if (callable(value) or hasattr(type(value), "__get__")) and not (
                        name.startswith("__") and name.endswith("__")):
                    defined.add(name)
        else:
            self.fail("the registered instance is not a CustomLogger")
        self.assertEqual(_OBSERVE_ONLY_HOOKS, defined)

    def test_the_registered_object_carries_no_hook_of_its_own(self):
        # LiteLLM calls the hooks on proxy_handler_instance, so a callable set on
        # the instance (in __init__, or on proxy_handler_instance after it is
        # built) would be called in the class's place.
        instance = self.mod.proxy_handler_instance
        own = {name for name, value in vars(instance).items() if callable(value) or hasattr(type(value), "__get__")}
        self.assertEqual(set(), own)
        for name in _OBSERVE_ONLY_HOOKS:
            with self.subTest(hook=name):
                self.assertIs(getattr(type(instance), name), getattr(instance, name).__func__)

    def test_the_stream_hook_yields_the_same_chunk_objects_in_order(self):
        chunks = [{"choices": [{"delta": {"content": "a"}}]}, object(), ["third"]]

        async def stream():
            for chunk in chunks:
                yield chunk

        async def run():
            gen = self.mod.proxy_handler_instance.async_post_call_streaming_iterator_hook(None, stream(), _kwargs())
            return [item async for item in gen]

        with redirect_stderr(io.StringIO()):
            out = asyncio.run(run())
        self.assertEqual(len(chunks), len(out))
        for sent, got in zip(chunks, out):
            self.assertIs(sent, got)

    def test_the_stream_hook_passes_a_non_cancel_exception_through_unchanged(self):
        boom = ValueError("upstream failed mid-stream")
        first = {"choices": [{"delta": {"content": "a"}}]}

        async def stream():
            yield first
            raise boom

        async def run():
            gen = self.mod.proxy_handler_instance.async_post_call_streaming_iterator_hook(None, stream(), _kwargs())
            seen = []
            with self.assertRaises(ValueError) as caught:
                async for item in gen:
                    seen.append(item)
            return seen, caught.exception

        buf = io.StringIO()
        with redirect_stderr(buf):
            seen, raised = asyncio.run(run())
        self.assertEqual(1, len(seen))
        self.assertIs(first, seen[0])
        self.assertIs(boom, raised)
        # Not a cancellation: no cancelled line from the stream hook.
        self.assertEqual("", buf.getvalue())

    def test_a_failure_building_the_cancel_line_does_not_replace_the_cancellation(self):
        def broken(*args, **kwargs):
            raise RuntimeError("cannot build the line")

        async def stream():
            yield {"choices": [{"delta": {"content": "a"}}]}
            yield {"choices": [{"delta": {"content": "b"}}]}

        async def run():
            gen = self.mod.proxy_handler_instance.async_post_call_streaming_iterator_hook(None, stream(), _kwargs())
            await gen.__anext__()
            await gen.aclose()  # GeneratorExit must complete it, not a RuntimeError

        self.mod.build_line = broken
        with redirect_stderr(io.StringIO()):
            asyncio.run(run())

    def test_no_hook_changes_what_it_is_handed(self):
        # The AST checks read names; this one runs every hook on nested,
        # LiteLLM-shaped objects and compares them before and after, so a write
        # through an alias, a helper or a chunk's attributes is caught too.
        def response():
            return SimpleNamespace(
                id="resp-1", model="gemini/gemini-4-argon",
                choices=[SimpleNamespace(index=0, finish_reason="stop",
                                         message=SimpleNamespace(role="assistant", content="answer"))],
                usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2, total_tokens=5),
            )

        def filtered():
            # A content_filter answer carrying every field _provider_reasons reads.
            return SimpleNamespace(
                id="resp-2", model="gemini/gemini-4-argon",
                choices=[SimpleNamespace(
                    index=0, finish_reason="content_filter",
                    provider_specific_fields={"native_finish_reason": "SAFETY"},
                    message=SimpleNamespace(role="assistant", content="",
                                            provider_specific_fields={"stop_reason": "refusal"}))],
                # Not in sorted order, so a sort in place shows.
                vertex_ai_safety_results=[[dict(_QUIET_RATING), dict(_BLOCKED_RATING)]],
                _hidden_params={"vertex_ai_safety_results": [[dict(_BLOCKED_RATING)]]},
            )

        def with_tool_calls():
            # An answer that calls a tool, so an edit of its arguments shows.
            return SimpleNamespace(
                id="resp-3", model="gemini/gemini-4-argon",
                choices=[SimpleNamespace(index=0, finish_reason="tool_calls", message=SimpleNamespace(
                    role="assistant", content=None,
                    tool_calls=[SimpleNamespace(id="call-1", type="function",
                                                function=SimpleNamespace(name="kubectl_get",
                                                                         arguments='{"kind": "pods"}'))]))],
                usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2, total_tokens=5),
            )

        def with_tool_calls_dict():
            return {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
                                 "tool_calls": [{"id": "call-1", "type": "function", "function": {
                                     "name": "kubectl_get", "arguments": '{"kind": "pods"}'}}]}}]}

        def filtered_dict():
            return {"choices": [{"finish_reason": "content_filter", "message": {"content": ""},
                                 "provider_specific_fields": {"native_finish_reason": "SAFETY"}}],
                    "vertex_ai_safety_results": [[dict(_BLOCKED_RATING)]]}

        def chunk(text, finish=None):
            return SimpleNamespace(id="resp-1", choices=[SimpleNamespace(
                index=0, finish_reason=finish, delta=SimpleNamespace(role="assistant", content=text))])

        def call_kwargs():
            return _kwargs(optional_params={"temperature": 1.0, "max_tokens": 64},
                           original_response=_gemini_body(
                               candidates=[{"finishReason": "SAFETY", "safetyRatings": [_QUIET_RATING, _BLOCKED_RATING]}],
                               promptFeedback={"blockReason": "SAFETY", "safetyRatings": [_BLOCKED_RATING]}))

        logger = self.mod.proxy_handler_instance
        start = dt.datetime(2026, 12, 15, 9, 29, 46, tzinfo=dt.timezone.utc)
        end = dt.datetime(2026, 12, 15, 9, 29, 48, tzinfo=dt.timezone.utc)

        def check(name, run, *handed):
            before = _snapshot(handed)
            buf = io.StringIO()
            with redirect_stderr(buf):
                run()
            self.assertEqual(before, _snapshot(handed), name)
            return [json.loads(raw) for raw in buf.getvalue().splitlines()]

        kwargs, messages = call_kwargs(), [{"role": "user", "content": "q"}]
        check("log_pre_api_call", lambda: logger.log_pre_api_call("model-default", messages, kwargs), kwargs, messages)
        for label, make in (("stop", response), ("content_filter", filtered), ("content_filter dict", filtered_dict),
                            ("tool_calls", with_tool_calls), ("tool_calls dict", with_tool_calls_dict)):
            kwargs, answer = call_kwargs(), make()
            (line,) = check(f"async_log_success_event ({label})",
                            lambda: asyncio.run(logger.async_log_success_event(kwargs, answer, start, end)),
                            kwargs, answer)
            if label.startswith("content_filter"):
                # The provider-reason path ran, so its reads were the ones compared.
                self.assertEqual("SAFETY", line.get("nativeFinishReason"), label)
                self.assertTrue(line.get("safetyRatings"), label)
        kwargs = call_kwargs()
        failure = RuntimeError("upstream failed")
        check("async_log_failure_event",
              lambda: asyncio.run(logger.async_log_failure_event(kwargs, failure, start, end)), kwargs)

        for cancel, logged in ((False, False), (True, False), (False, True), (True, True)):
            request_data = call_kwargs()
            if logged:
                # LiteLLM's logging object: the stream hook reads its start and first-chunk times.
                request_data["litellm_logging_obj"] = SimpleNamespace(
                    start_time=start, completion_start_time=None, model_call_details={"model": "model-default"})
            chunks = [chunk("a"), chunk("b"), chunk("", finish="stop")]

            async def stream():
                for item in chunks:
                    yield item

            async def run():
                gen = logger.async_post_call_streaming_iterator_hook(None, stream(), request_data)
                if cancel:
                    await gen.__anext__()
                    await gen.aclose()
                else:
                    out = [item async for item in gen]
                    self.assertEqual([id(c) for c in chunks], [id(o) for o in out])

            check(f"async_post_call_streaming_iterator_hook (cancel={cancel}, logging object={logged})",
                  lambda: asyncio.run(run()), request_data, chunks)


class ObserveOnlySourceTest(unittest.TestCase):
    """The guard's static half: it reads the hook's source and never loads it, so
    an edit fails here on the rule it breaks rather than on an import error."""

    def setUp(self):
        self.tree = ast.parse(_FILE.read_text())

    def writes_into(self, names):
        found = []
        for node in ast.walk(self.tree):
            for target in _flat_targets(node):
                if isinstance(node, ast.AugAssign) and isinstance(target, ast.Name) and target.id in names:
                    found.append(f"line {node.lineno}: in-place {target.id} op=")
                if isinstance(target, (ast.Subscript, ast.Attribute)) and _base_name(target) in names:
                    found.append(f"line {node.lineno}: write into {_base_name(target)}")
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr in _MUTATING_METHODS and _base_name(func.value) in names:
                    found.append(f"line {node.lineno}: {_base_name(func.value)}...{func.attr}()")
                if isinstance(func, ast.Name) and func.id in _ATTRIBUTE_SETTERS and node.args and _base_name(node.args[0]) in names:
                    found.append(f"line {node.lineno}: {func.id}({_base_name(node.args[0])}, ...)")
                if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in _UNBOUND_OWNERS
                        and func.attr in _MUTATING_METHODS and node.args and _base_name(node.args[0]) in names):
                    found.append(f"line {node.lineno}: {func.value.id}.{func.attr}({_base_name(node.args[0])}, ...)")
        return found

    def test_the_module_never_writes_into_the_request_the_answer_or_the_messages(self):
        self.assertEqual([], self.writes_into(_PROTECTED_NAMES))

    def test_the_module_never_changes_what_it_imports(self):
        # A module-level `litellm.modify_params = True` or
        # `litellm.callbacks.append(...)` would change every request the proxy
        # sends without touching a hook. The names it imports, the modules it
        # reaches with `__import__` or `importlib.import_module`, and any name
        # bound from one of those, or from such a name in turn (`_l = litellm`,
        # `_b = _l`, `for _l in (litellm,)`), count. _base_name sees through
        # `vars(x)`, `getattr(x, ...)` and the two import calls. Bindings are
        # read module-wide, not per scope, so a local that reuses an alias's
        # name is held to the same rule: it fails closed.
        imported = set()
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                imported |= {(alias.asname or alias.name).split(".")[0] for alias in node.names}
            if isinstance(node, ast.Call) and _imported_module(node):
                imported.add(_imported_module(node))
        names = set(imported)
        while True:
            grown = set(names)
            for node in ast.walk(self.tree):
                grown |= _bound_from(node, names)
            if grown == names:
                break
            names = grown
        self.assertEqual([], self.writes_into(names))

    def test_the_source_rule_catches_writes_that_do_not_start_from_the_imported_name(self):
        # The spellings lapis2002 found passing on #10442, each on its own.
        for source in (
            "import litellm\n_l = litellm\n_l.modify_params = True\n",
            "import litellm\n_cb = litellm.callbacks\n_cb.append(object())\n",
            "__import__('litellm').modify_params = True\n",
            "_l = __import__('litellm')\n_l.modify_params = True\n",
            "import importlib\nimportlib.import_module('litellm').modify_params = True\n",
            "import litellm\nvars(litellm)['modify_params'] = True\n",
            "import litellm\nvars(litellm).update(modify_params=True)\n",
            "import litellm\n_a = litellm\n_b = _a\n_b.modify_params = True\n",
            "import litellm\n_d = vars(litellm)\n_d['modify_params'] = True\n",
            "import litellm\n_cb = getattr(litellm, 'callbacks')\n_cb.append(object())\n",
            "import litellm\ngetattr(litellm, 'callbacks').append(object())\n",
            "import litellm\n_l, _x = litellm, 1\n_l.modify_params = True\n",
            "import litellm\nfor _l in (litellm,):\n    _l.modify_params = True\n",
            "import litellm\n_l = litellm if True else None\n_l.modify_params = True\n",
            "import litellm\nlitellm.callbacks.__iadd__([object()])\n",
            "import litellm\nlist.append(litellm.callbacks, object())\n",
            "import litellm, operator\noperator.setitem(vars(litellm), 'modify_params', True)\n",
            "import litellm\nobject.__setattr__(litellm, 'modify_params', True)\n",
            "import litellm\nlocal = []\n_cb = local if False else litellm.callbacks\n_cb.append(object())\n",
            "import litellm\n_cb = litellm.callbacks or []\n_cb.append(object())\n",
            "import litellm\nfallback = None\n_l = fallback or litellm\n_l.modify_params = True\n",
            "import contextlib, litellm\nwith contextlib.nullcontext(litellm) as _l:\n    _l.modify_params = True\n",
            "from importlib import import_module\nimport_module('litellm').modify_params = True\n",
            "__import__(name='litellm').modify_params = True\n",
            "import importlib\nimportlib.import_module(name='litellm').modify_params = True\n",
            "import litellm\nfirst, *_ = litellm.callbacks\nfirst.modify_params = True\n",
            "import litellm\n*_l, = (litellm,)\n_l[0].modify_params = True\n",
            "import litellm\n(_l,), _x = (litellm,), 1\n_l.modify_params = True\n",
            "import contextlib, litellm\nwith contextlib.nullcontext(litellm) as (_l, _x):\n    _l.modify_params = True\n",
            "import contextlib, litellm\nwith contextlib.nullcontext(enter_result=litellm) as _l:\n    _l.modify_params = True\n",
        ):
            with self.subTest(source=source):
                self.tree = ast.parse(source)
                with self.assertRaises(AssertionError):
                    self.test_the_module_never_changes_what_it_imports()


def _base_name(node):
    """The variable a subscript, attribute or call chain starts from: `kwargs` in `kwargs.get("p")["t"]`.

    It sees through `vars(x)` and `getattr(x, ...)` to x, and names the module `__import__("m")` or
    `importlib.import_module("m")` returns, so a write through either starts
    from the module.
    """
    while isinstance(node, (ast.Subscript, ast.Attribute, ast.Call)):
        if isinstance(node, ast.Call):
            if _imported_module(node):
                return _imported_module(node)
            if isinstance(node.func, ast.Name) and node.func.id in ("vars", "getattr") and node.args:
                node = node.args[0]
                continue
            node = node.func
        else:
            node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _imported_module(call):
    """The top-level module `__import__("m.x")` or `import_module("m.x")` loads, the
    name given by position or as `name=`: "m"; else None."""
    func = call.func
    dynamic = (isinstance(func, ast.Name) and func.id in ("__import__", "import_module")) or (
        isinstance(func, ast.Attribute) and func.attr == "import_module")
    if not dynamic:
        return None
    named = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "name"), None)
    if isinstance(named, ast.Constant) and isinstance(named.value, str):
        return named.value.split(".")[0]
    return None


def _alias_sources(value):
    """The names a value may be taken straight from: `litellm` in `litellm.callbacks`,
    `vars(litellm)`, `x if c else litellm`, `fallback or litellm` or `(litellm, 1)`.

    A call's result is a new value, except an import call's, `vars(x)`'s and
    `getattr(x, ...)`'s. Both branches of a conditional and every operand of
    `and`/`or` count, and so does every element of a tuple, list or starred value.
    """
    if value is None:
        return set()
    if isinstance(value, (ast.Name, ast.Attribute, ast.Subscript)):
        return {_base_name(value)} - {None}
    if isinstance(value, ast.IfExp):
        return _alias_sources(value.body) | _alias_sources(value.orelse)
    if isinstance(value, ast.BoolOp):
        return set().union(*(_alias_sources(v) for v in value.values))
    if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
        return set().union(*(_alias_sources(v) for v in value.elts)) if value.elts else set()
    if isinstance(value, ast.Starred):
        return _alias_sources(value.value)
    if isinstance(value, ast.Call):
        if _imported_module(value):
            return {_imported_module(value)}
        if isinstance(value.func, ast.Name) and value.func.id in ("vars", "getattr") and value.args:
            return {_base_name(value)} - {None}
    return set()


def _target_names(target):
    """Every name a target binds, through tuple, list and starred unpacking."""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(_target_names(t) for t in target.elts)) if target.elts else set()
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    return set()


def _bound_from(node, names):
    """The names a statement binds from a value that may be one of names: assignments,
    for targets and with targets. When any source matches, every name the target binds
    counts, unpacked or not: it fails closed."""
    bound = set()
    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if _alias_sources(node.value) & names:
            for target in targets:
                bound |= _target_names(target)
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        if _alias_sources(node.iter) & names:
            bound |= _target_names(node.target)
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        for item in node.items:
            context = item.context_expr
            sources = _alias_sources(context)
            if isinstance(context, ast.Call):
                for arg in list(context.args) + [k.value for k in context.keywords]:
                    sources |= _alias_sources(arg)
            if item.optional_vars is not None and sources & names:
                bound |= _target_names(item.optional_vars)
    return bound


def _flat_targets(node):
    """Every target a statement assigns, binds or deletes, tuple and list unpacking flattened."""
    if isinstance(node, (ast.Assign, ast.Delete)):
        pending = list(node.targets)
    elif isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.For, ast.AsyncFor, ast.NamedExpr)):
        pending = [node.target]
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        pending = [item.optional_vars for item in node.items if item.optional_vars is not None]
    else:
        return []
    out = []
    while pending:
        target = pending.pop()
        if isinstance(target, (ast.Tuple, ast.List)):
            pending.extend(target.elts)
        elif isinstance(target, ast.Starred):
            pending.append(target.value)
        else:
            out.append(target)
    return out


def _snapshot(value):
    """A comparable copy of a value's whole contents, objects' attributes included."""
    if isinstance(value, dict):
        return ("dict", tuple((repr(k), _snapshot(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return (type(value).__name__, tuple(_snapshot(v) for v in value))
    if hasattr(value, "__dict__") and not isinstance(value, type):
        return (type(value).__name__, _snapshot(vars(value)))
    return ("value", type(value).__name__, repr(value))
