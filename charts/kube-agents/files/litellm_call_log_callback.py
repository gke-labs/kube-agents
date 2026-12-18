"""Log lines for each LiteLLM call, for tracing a model call through the gateway.

The worker's gateway proxy logs every model call with LiteLLM's call ID (the
`x-litellm-call-id` response header, its `gatewayCallId`). This hook writes the
gateway's side of the same call to stderr, which the pod's log shipper takes
to Cloud Logging, so a call the worker saw stall (gke-labs/kube-agents#9504)
can be found here and its two ends compared:

- `litellm call started` for each attempt LiteLLM prepares, its time as
  `upstreamMs`: one per attempt, so a retried call has more than one, and a
  request the gateway refuses before sending it has one too (then a failure);
- `litellm call finished` when a call ends, with whether it succeeded,
  failed, or was cancelled (a client disconnect mid-stream), when it started
  (`startMs`), when its first chunk came (`firstChunkMs`, left out where LiteLLM
  only records it at the end, as on the Gemini-native streaming route, or where
  the client disconnected before the first chunk), when it ended (`endMs`),
  and the finish reason its answer carried. A streamed call that never ends
  upstream has `started` lines and no `finished` line.

Each line carries the call ID, whether the call streamed, timings, a status,
the finish reason (an enum word) and, for a failure, the exception's class
name. A `content_filter` finish also carries the provider's own reason, as enum
words, where LiteLLM kept one: `nativeFinishReason` (such as Gemini's `SAFETY`
or `OTHER`, or Anthropic's `refusal`), `blockReason` (Gemini's prompt block) and
`safetyRatings` (the category, probability and `blocked` flag of each Gemini
rating that is blocked or rated medium or high, at most eight). They come from
the response LiteLLM returns and from the raw answer it logged, of which nothing
else is kept. LiteLLM keeps no finish or block reason for a blocked Gemini
answer that streamed, so that line carries at most its ratings.

The call ID is logged only in LiteLLM's own form, a UUID: LiteLLM takes a
caller's `x-litellm-call-id` request header as the ID, and a UUID can't carry a
key or a message. No model name, since a refused request's model is what its
caller wrote. Never a request or response body, a message, a header, a key, an
exception message or anything else a caller or model wrote: every field is
built from a fixed set of names and values here, not copied from the call. The
field set is pinned by tests/test_litellm_call_log.py.

Registered in `litellm_settings.callbacks` on every install, beside the other
always-on hooks. It never touches the request or the response, and a line it
can't build is dropped rather than breaking inference.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import sys
from typing import Any

try:
    from litellm.integrations.custom_logger import CustomLogger
except ImportError:  # pragma: no cover
    class CustomLogger:  # type: ignore[no-redef]
        pass

# The only keys a line may hold.
_NATIVE_FINISH_REASON_FIELD = "nativeFinishReason"
_BLOCK_REASON_FIELD = "blockReason"
_SAFETY_RATINGS_FIELD = "safetyRatings"
FIELDS = frozenset({"msg", "callId", "stream", "status", "upstreamMs", "startMs", "firstChunkMs", "endMs", "totalMs", "finishReason",
                    _NATIVE_FINISH_REASON_FIELD, _BLOCK_REASON_FIELD, _SAFETY_RATINGS_FIELD, "error"})

# LiteLLM's own call IDs are UUIDs; nothing else is logged.
_CALL_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_WORD = re.compile(r"^[a-z0-9_-]{1,64}$")
_EXCEPTION = re.compile(r"^[A-Z][a-zA-Z0-9_]{0,63}$")
# A provider's own reason or rating word: Gemini's `SAFETY` or `HARM_CATEGORY_HATE_SPEECH`,
# Anthropic's `refusal`. No spaces, so no sentence fits.
_ENUM = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}\Z")

_CONTENT_FILTER = "content_filter"
# The raw answer is parsed only for a filtered finish, and only this long: a longer one gets no reasons.
_ORIGINAL_RESPONSE_READ_LIMIT = 65536
_SAFETY_RATINGS_LIMIT = 8
# A rating not blocked is logged only at these probabilities.
_NOTABLE_PROBABILITIES = frozenset({"MEDIUM", "HIGH"})
_PROVIDER_FIELDS = "provider_specific_fields"
_NATIVE_FINISH_REASON = "native_finish_reason"
# Anthropic keeps its `refusal` on the message, not the choice.
_STOP_REASON = "stop_reason"
_SAFETY_RESULTS = "vertex_ai_safety_results"
_GEMINI_RATINGS = "safetyRatings"

_CANCELLED_CALL_IDS_LIMIT = 1024
_cancelled_call_ids: dict[str, None] = {}


def _mark_cancelled(call_id: str) -> None:
    if len(_cancelled_call_ids) >= _CANCELLED_CALL_IDS_LIMIT:
        _cancelled_call_ids.pop(next(iter(_cancelled_call_ids)), None)
    _cancelled_call_ids[call_id] = None


def _str(value: Any, pattern: re.Pattern[str]) -> str:
    return value if isinstance(value, str) and pattern.match(value) else ""


def _epoch_ms(value: Any) -> int | None:
    if isinstance(value, dt.datetime):
        return int(value.timestamp() * 1000)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value * 1000)
    return None


def _finish_reason(response_obj: Any) -> str:
    try:
        choices = response_obj.choices if not isinstance(response_obj, dict) else response_obj.get("choices")
        first = choices[0]
        reason = first.finish_reason if not isinstance(first, dict) else first.get("finish_reason")
    except Exception:  # noqa: BLE001 -- no answer, or a shape this doesn't know: no reason
        return ""
    return _str(reason, _WORD)


def _get(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _first(items: Any) -> Any:
    return items[0] if isinstance(items, (list, tuple)) and items else None


def _original_response(kwargs: dict[str, Any]) -> dict[str, Any]:
    raw = kwargs.get("original_response")
    if not isinstance(raw, str) or len(raw) > _ORIGINAL_RESPONSE_READ_LIMIT:
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _ratings(groups: Any) -> list[Any]:
    """Gemini's ratings, flat: LiteLLM keeps one list per candidate, and a stream one per chunk."""
    if not isinstance(groups, (list, tuple)):
        return []
    out: list[Any] = []
    for item in groups:
        out.extend(item if isinstance(item, (list, tuple)) else [item])
    return out


def _safety_ratings(ratings: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    # Blocked ratings first, so the cap never drops the one that fired.
    ordered = sorted(ratings, key=lambda rating: not (isinstance(rating, dict) and rating.get("blocked") is True))
    for rating in ordered:
        if len(out) >= _SAFETY_RATINGS_LIMIT:
            break
        if not isinstance(rating, dict):
            continue
        category = _str(rating.get("category"), _ENUM)
        probability = _str(rating.get("probability"), _ENUM)
        blocked = rating.get("blocked") is True
        if not category or not (blocked or probability in _NOTABLE_PROBABILITIES):
            continue
        entry: dict[str, Any] = {"category": category}
        if probability:
            entry["probability"] = probability
        if blocked:
            entry["blocked"] = True
        if entry not in out:
            out.append(entry)
    return out


def _provider_reasons(response_obj: Any, kwargs: dict[str, Any], finish_reason: str) -> dict[str, Any]:
    """For a `content_filter` finish, the provider's own finish reason, prompt block reason and notable ratings.

    LiteLLM v1.108 keeps a Gemini finish reason as the choice's
    `provider_specific_fields.native_finish_reason`, Anthropic's as the message's
    `provider_specific_fields.stop_reason`, and Gemini's ratings as the answer's
    `vertex_ai_safety_results`. A Gemini answer it turns into a filtered finish keeps none of them,
    so for that the reasons come from the raw answer it logged as `original_response`. Every other
    finish gets nothing here, so its line is what it was.
    """
    out: dict[str, Any] = {}
    if finish_reason != _CONTENT_FILTER:
        return out
    try:
        choice = _first(_get(response_obj, "choices"))
        native = (_str(_get(_get(choice, _PROVIDER_FIELDS), _NATIVE_FINISH_REASON), _ENUM)
                  or _str(_get(_get(_get(choice, "message"), _PROVIDER_FIELDS), _STOP_REASON), _ENUM))
        ratings = _ratings(_get(response_obj, _SAFETY_RESULTS)) or _ratings(_get(_get(response_obj, "_hidden_params"), _SAFETY_RESULTS))
        body = _original_response(kwargs)
        candidate = _first(body.get("candidates"))
        feedback = body.get("promptFeedback")
        block = ""
        if isinstance(feedback, dict):
            block = _str(feedback.get("blockReason"), _ENUM)
            ratings = ratings + _ratings(feedback.get(_GEMINI_RATINGS))
        if isinstance(candidate, dict):
            native = native or _str(candidate.get("finishReason"), _ENUM)
            ratings = ratings + _ratings(candidate.get(_GEMINI_RATINGS))
    except Exception:  # noqa: BLE001 -- a shape this doesn't know: no reasons
        return out
    if native:
        out[_NATIVE_FINISH_REASON_FIELD] = native
    if block:
        out[_BLOCK_REASON_FIELD] = block
    rated = _safety_ratings(ratings)
    if rated:
        out[_SAFETY_RATINGS_FIELD] = rated
    return out


def _call_id(kwargs: dict[str, Any]) -> str:
    call_id = _str(kwargs.get("litellm_call_id"), _CALL_ID)
    if call_id or "litellm_call_id" in kwargs:
        return call_id
    params = kwargs.get("litellm_params")
    if isinstance(params, dict):
        meta = params.get("metadata")
        if isinstance(meta, dict):
            cid = _str(meta.get("litellm_call_id"), _CALL_ID)
            if cid:
                return cid
        cid = _str(params.get("litellm_call_id"), _CALL_ID)
        if cid:
            return cid
    meta = kwargs.get("metadata")
    if isinstance(meta, dict):
        cid = _str(meta.get("litellm_call_id"), _CALL_ID)
        if cid:
            return cid
    return ""


def build_line(msg: str, kwargs: Any, response_obj: Any = None, start_time: Any = None, end_time: Any = None,
               status: str = "", upstream_time: Any = None) -> dict[str, Any] | None:
    """The line for one event, or None when the call has no usable ID."""
    try:
        kwargs = kwargs if isinstance(kwargs, dict) else {}
        call_id = _call_id(kwargs)
        if not call_id:
            return None
        if status == "cancelled":
            _mark_cancelled(call_id)
        elif status in ("success", "failure") and call_id in _cancelled_call_ids:
            return None
        line: dict[str, Any] = {"msg": msg, "callId": call_id, "stream": kwargs.get("stream") is True}
        upstream = _epoch_ms(upstream_time)
        if upstream is not None:
            line["upstreamMs"] = upstream
        start = _epoch_ms(start_time)
        if start is not None:
            line["startMs"] = start
        if status:
            line["status"] = status
            first = _epoch_ms(kwargs.get("completion_start_time"))
            end = _epoch_ms(end_time)
            if first is not None and first != end:
                line["firstChunkMs"] = first
            if end is not None:
                line["endMs"] = end
                if start is not None:
                    line["totalMs"] = end - start
        if status == "success":
            reason = _finish_reason(response_obj)
            if reason:
                line["finishReason"] = reason
            line.update(_provider_reasons(response_obj, kwargs, reason))
        if status == "failure":
            exc = kwargs.get("exception")
            name = type(exc).__name__ if isinstance(exc, BaseException) else ""
            line["error"] = name if _EXCEPTION.match(name or "") else "unknown"
        return {k: v for k, v in line.items() if k in FIELDS}
    except Exception:  # noqa: BLE001 -- a line it can't build is dropped rather than breaking inference
        return None


def _emit(line: dict[str, Any] | None) -> None:
    if line is None:
        return
    try:
        sys.stderr.write(json.dumps(line, separators=(",", ":"), sort_keys=True) + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 -- a log line never breaks inference
        pass


def _emit_cancelled(request_data: Any, start_time: Any, first_chunk_time: Any) -> None:
    """The line for a stream the client left: built from a copy of the request,
    and never raising, so the stream's own cancellation is what propagates."""
    try:
        fields = dict(request_data) if isinstance(request_data, dict) else {}
        fields.setdefault("stream", True)
        if first_chunk_time is not None and "completion_start_time" not in fields:
            fields["completion_start_time"] = first_chunk_time
        _emit(build_line(
            "litellm call finished",
            fields,
            start_time=start_time,
            end_time=dt.datetime.now(dt.timezone.utc),
            status="cancelled",
        ))
    except Exception:  # noqa: BLE001 -- a log line never breaks inference
        pass


class CallLogger(CustomLogger):
    def log_pre_api_call(self, model, messages, kwargs):  # noqa: ARG002 -- messages are never read
        _emit(build_line("litellm call started", kwargs, upstream_time=dt.datetime.now(dt.timezone.utc)))

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        _emit(build_line("litellm call finished", kwargs, response_obj, start_time, end_time, "success"))

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):  # noqa: ARG002
        _emit(build_line("litellm call finished", kwargs, None, start_time, end_time, "failure"))

    async def async_post_call_streaming_iterator_hook(
        self, user_api_key_dict: Any, response: Any, request_data: dict[str, Any]
    ) -> Any:
        completed = False
        first_chunk_time = None
        logging_obj = request_data.get("litellm_logging_obj") if isinstance(request_data, dict) else None
        start_time = getattr(logging_obj, "start_time", None) or (
            request_data.get("start_time") if isinstance(request_data, dict) else None
        )
        if start_time is None:
            start_time = dt.datetime.now(dt.timezone.utc)
        first_chunk_time = getattr(logging_obj, "completion_start_time", None)
        try:
            async for item in response:
                if first_chunk_time is None:
                    first_chunk_time = dt.datetime.now(dt.timezone.utc)
                yield item
            completed = True
        except (GeneratorExit, asyncio.CancelledError):
            _emit_cancelled(request_data, start_time, first_chunk_time)
            raise


proxy_handler_instance = CallLogger()
