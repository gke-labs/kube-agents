"""Inference replay proxy for evals: shadow (default), record and replay modes.

Sits in front of LiteLLM (examples/inference-replay/eval-design.md, Rollout
steps 1 and 2). In shadow and record mode every request is forwarded upstream
with its body unchanged and every response is streamed back unchanged; no saved
answer is ever served. Record mode also saves each storable answer under its
fingerprint (replay_cache.py). Replay mode serves a saved answer on a hit,
restored with the current request's values, and forwards live on a miss; it
refuses to start unless REPLAY_ALLOW_SERVE=yes. For each
`/v1/chat/completions` request, once the response has gone back to the
client, the background analysis:

- normalizes the request and computes its fingerprint (normalizer.py);
- writes one JSON line to stdout: the fingerprint, per-message hashes, token
  usage, model latency, a hash of the answer and LiteLLM's fallback headers.
  A shadow or record line holds no request text; a replay miss line adds
  short scrubbed snippets of the message where it differed. Its hashes can be
  guessed against too, so the log is private, like the stored text;
- adds `diag_message_hashes` and `diag_settings_hash` (diagnosis.py), used
  only to find the closest earlier request for a miss;
- scrubs the request text and keeps it under the store directory
  (request_store.py), or keeps nothing if the scrubbers cannot load.

With `REPLAY_LOG_DIR` set, every line also goes to closed segment files there
(spool.py), which is what a CI job copies out while it runs; with
`REPLAY_DATA_MAX_BYTES` set, the store and those files stop growing at that
size.

All of that runs on one background thread fed by a bounded queue
(ANALYSIS_QUEUE_SIZE); the handler enqueues, and drops the analysis (an
`analysis_dropped` line) rather than wait when the queue is full. In replay
mode the handler also, before forwarding, notes each message's and each
prefix's first-seen time, normalizes and fingerprints the request, and looks it up (lookup); the
analysis reuses that normalization and fingerprint. Memory is
bounded: a request body over MAX_REQUEST_BYTES gets a 413, and the proxy stops
observing a response after MAX_OBSERVED_BYTES (its bytes still flow).

`/metrics` is answered here and never forwarded: the proxy carries the
`app: litellm` label, and anything summing `/metrics` over those pods would
otherwise count one LiteLLM pod twice.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import queue
import re
import signal
import sys
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

import diagnosis
import litellm_key
import normalizer
import replay_cache
import request_store
import schema as F
import spool

COMPLETIONS_PATH = "/v1/chat/completions"
HEALTH_PATH = "/replay/healthz"
METRICS_PATH = "/metrics"
HTTP_BAD_REQUEST = 400
HTTP_PAYLOAD_TOO_LARGE = 413
# Memory bounds. A request body above MAX_REQUEST_BYTES is refused with 413
# rather than read into memory. The observer stops reading a response (the
# bytes still flow) once it has seen MAX_OBSERVED_BYTES of it, which bounds the
# buffered SSE text, the merged answer and a non-streamed body together. A
# tool_calls index must be below MAX_TOOL_CALLS, so a hostile or broken index
# cannot make the merge allocate.
MAX_REQUEST_BYTES = 64 * 1024 * 1024
MAX_OBSERVED_BYTES = 8 * 1024 * 1024
MAX_TOOL_CALLS = 256
# Requests waiting for the background analysis; past this, analysis is dropped.
ANALYSIS_QUEUE_SIZE = 1024
# Slot answers whose (context, answer) the replay lookup keeps, so a turn
# normalizes only its new answer's prefix.
VARIANT_MEMO_CAPACITY = 100_000
# Lookup counters replay keeps, one per key untagged and one per (eval run tag,
# key) tagged (ShadowProxy.next_turn), least recently used dropped first.
TURN_MEMO_CAPACITY = 1_000_000
# The finish reasons of a complete answer. A response that names none is
# stored and served as replay_cache.DEFAULT_FINISH_REASON; any other named
# reason (`length`, cut off at the token limit; `content_filter`) is a reply
# the model did not finish, and record mode never stores it.
STORABLE_FINISH_REASONS = frozenset({"stop", "tool_calls"})
# Where a replay lookup's seed came from (seeded_order), logged as served_seed:
# the request's eval run tag, the key and this pod's count of that pair's
# lookups, or, untagged, the key and this pod's count of untagged lookups of it.
SEED_EVAL_RUN = "eval_run"
SEED_TURN = "turn"
SEED_SEPARATOR = "\n"
SEED_ENCODING = "utf-8"
SEED_BYTE_ORDER = "big"
# A rough prompt-token estimate for a line whose response carried no usage.
BYTES_PER_TOKEN = 4
DEFAULT_BIND_HOST = "0.0.0.0"
BODY_METHODS = ("POST", "PUT", "PATCH")
HEAD_METHOD = "HEAD"
GET_METHOD = "GET"
POST_METHOD = "POST"
HOST_HEADER = "Host"
CONTENT_TYPE_HEADER = "Content-Type"
CONTENT_LENGTH_HEADER = "Content-Length"
TRANSFER_ENCODING_HEADER = "Transfer-Encoding"

DEFAULT_LISTEN_PORT = 8080
DEFAULT_UPSTREAM_HOST = "inference-gateway-upstream"
DEFAULT_UPSTREAM_PORT = 80
# One model call in an agent turn can run for minutes; the prototype's 60 s
# cut real turns off. This bounds each socket read, not the whole response.
DEFAULT_UPSTREAM_TIMEOUT_SECONDS = 1800
DEFAULT_STORE_DIR = "/data/shadow"
DEFAULT_CACHE_DIR = "/data/replay-cache"
# The only value of REPLAY_ALLOW_SERVE that lets replay mode start.
ALLOW_SERVE_VALUE = "yes"
EXIT_BAD_CONFIG = 2
SERVED_HEADER = "X-Replay-Served"
SERVED_HEADER_VALUE = "true"
EVENT_STREAM_CONTENT_TYPE = "text/event-stream"
# A replay miss's snippets: characters kept before the first difference, and
# the most kept on each side.
MISS_CONTEXT_CHARS = 40
MISS_SNIPPET_CHARS = 160
# The narrower windows a miss signature is built from, digit and hex runs collapsed.
SIGNATURE_BEFORE_CHARS = 16
SIGNATURE_AFTER_CHARS = 32
SIGNATURE_COLLAPSE_RE = re.compile(r"[0-9a-f]{6,}|\d+")
SIGNATURE_DIGITS = "#"
SIGNATURE_SEPARATOR = " -> "
# The score of a saved message that could not be compared (missing or unscrubbable).
UNRANKED = -1.0
DEFAULT_REDACTOR_PATH = "/app/scrubbers/redactor.py"
DEFAULT_TRANSCRIPT_RULES_PATH = "/app/scrubbers/worker_transcript.py"
UNSET = ""
ROLE_KEY = "role"
# The fields of an earlier assistant message the answer-slot path may serve
# past while they carry anything: its role and its tool calls, which the slot
# key keeps by name (and arguments outside normalizer.READ_ONLY_TOOLS). Any
# other field (content, reasoning_content, thinking_blocks, ...) is wording the
# slot key blanks, so it must be blank (silent_answer). Fields the normalizer
# treats as opaque ids (normalizer.OPAQUE_KEY_RE: a thought signature) are not
# wording either. In a content part, `type` names the part and is not wording.
SLOT_KEPT_FIELDS = frozenset({ROLE_KEY, normalizer.TOOL_CALLS_KEY})
PART_TYPE_KEY = "type"
# How the request store's scrubber writes an empty null, list or object field
# as a string; the messages/ fallback (recorded_history_silent) reads them as blank.
SCRUBBED_EMPTY_STRINGS = frozenset({"null", "[]", "{}"})
# A segment is closed after this long open, so a collector copying closed
# segments is never more than this far behind the proxy.
DEFAULT_LOG_SEGMENT_SECONDS = 60.0
# 0: no budget.
DEFAULT_DATA_MAX_BYTES = 0
# How often the budget re-measures the data volume, and how often the open
# segment is checked for its age.
DATA_BUDGET_INTERVAL_SECONDS = 30.0
SEGMENT_ROLL_CHECK_SECONDS = 1.0
# How long a TERM'd proxy spends logging what is queued before it closes the
# open segment and exits. The chart gives the pod 90 s of grace of which the
# preStop hook spends 75 (templates/litellm.yaml), so this has to fit in the
# remaining 15 with room for the interpreter to exit.
SHUTDOWN_CLOSE_SECONDS = 10.0

# The eval run tag headers the agent's eval_run_tag plugin adds
# (deploy/docker/patches/eval_run_tag.py): logged on every request line as
# eval_run and eval_agent, and never forwarded, so LiteLLM and the model
# behind it see the request they saw before the tags existed. The key is the
# body's alone (normalizer.py), so they cannot reach it either.
EVAL_RUN_HEADER = "x-kube-agents-eval-run"
EVAL_AGENT_HEADER = "x-kube-agents-eval-agent"
EVAL_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}/[0-9]{1,6}")
EVAL_AGENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63};[a-z]{1,16}")
# The eval run tag's segments: the case id is the middle one.
EVAL_RUN_SEPARATOR = "/"
EVAL_RUN_CASE_SEGMENT = 1
# REPLAY_SERVE_CASES: comma-separated case ids, each the shape the bench names
# a case (scripts/eval_dashboard/collect.py holds the same pattern).
SERVE_CASES_SEPARATOR = ","
CASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")

# Request headers not forwarded: hop-by-hop ones, Accept-Encoding so the
# upstream answers uncompressed and the usage block can be read, and the eval
# run tag headers above.
DROPPED_REQUEST_HEADERS = {
    "host", "content-length", "transfer-encoding", "connection", "keep-alive", "te", "trailer",
    "upgrade", "proxy-connection", "accept-encoding", EVAL_RUN_HEADER, EVAL_AGENT_HEADER,
}
DROPPED_RESPONSE_HEADERS = {"content-length", "transfer-encoding", "connection", "keep-alive", "te", "trailer", "upgrade"}
MODEL_GROUP_HEADER = "x-litellm-model-group"
ATTEMPTED_FALLBACKS_HEADER = "x-litellm-attempted-fallbacks"
MODEL_NAME_HEADER = "x-litellm-model-name"
ATTEMPTED_RETRIES_HEADER = "x-litellm-attempted-retries"
# Sent on a stream too, as 0.0, before the cost is known: read on a
# non-streamed response only.
RESPONSE_COST_HEADER = "x-litellm-response-cost"
# LiteLLM's cost in a usage block, a stream's final chunk included.
USAGE_COST = "cost"
COMPLETION_DETAILS = "completion_tokens_details"
USAGE_REASONING_TOKENS = "reasoning_tokens"
USAGE_CACHE_WRITE_TOKENS = "cache_creation_input_tokens"
NO_FALLBACKS = "0"

READ_CHUNK_BYTES = 65536
SSE_DATA_PREFIX = "data:"
SSE_DONE = "[DONE]"
SSE_LINE_END = b"\n"
SSE_CR = "\r"
SSE_FIELD_SPACE = " "
SSE_DATA_JOIN = "\n"
JSON_CONTENT_TYPE = "application/json"
METRICS_CONTENT_TYPE = "text/plain; version=0.0.4"
HTTP_OK = 200
HTTP_BAD_GATEWAY = 502
HTTP_METHOD_NOT_ALLOWED = 405
# Statuses that carry no body (RFC 9110): informational, 204 and 304.
HTTP_INFORMATIONAL_MIN = 100
HTTP_INFORMATIONAL_END = 200
HTTP_BODYLESS = (204, 304)
MS_PER_SECOND = 1000
CHUNKED = "chunked"
CRLF = b"\r\n"
HEX_BASE = 16
# What a broken upstream raises: a timeout or reset (OSError), or a response
# cut short (http.client.IncompleteRead and the other HTTPExceptions).
UPSTREAM_ERRORS = (OSError, http.client.HTTPException)
# The key of a stream event that reports an error instead of a delta.
STREAM_ERROR_KEY = "error"
# Streamed fields concatenated across deltas.
CONCAT_KEYS = ("content", "reasoning_content", "arguments")


@dataclass(frozen=True)
class Config:
    listen_port: int = DEFAULT_LISTEN_PORT
    upstream_host: str = DEFAULT_UPSTREAM_HOST
    upstream_port: int = DEFAULT_UPSTREAM_PORT
    upstream_timeout_seconds: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS
    store_dir: str = DEFAULT_STORE_DIR
    redactor_path: str = DEFAULT_REDACTOR_PATH
    transcript_rules_path: str = DEFAULT_TRANSCRIPT_RULES_PATH
    # Set at deploy time from the LiteLLM Deployment's `checksum/config`
    # pod annotation and its container image.
    litellm_config_checksum: str = UNSET
    litellm_image: str = UNSET
    # Which of LiteLLM's setup the key holds (litellm_key.py): `answer`, what
    # can change an answer, read from the litellm-config ConfigMap mounted at
    # litellm_config_dir, or `full`, the checksum and image above.
    litellm_key_mode: str = litellm_key.DEFAULT_KEY_MODE
    litellm_config_dir: str = UNSET
    # Which job this proxy serves, stamped on every line for the analysis.
    job_kind: str = UNSET
    job_project: str = UNSET
    job_build: str = UNSET
    job_pr: str = UNSET
    mode: str = F.MODE_SHADOW
    cache_dir: str = DEFAULT_CACHE_DIR
    # Replay mode refuses to start unless this is set (REPLAY_ALLOW_SERVE=yes).
    allow_serve: bool = False
    # Replay mode serves only requests whose eval run tag names one of these
    # cases (REPLAY_SERVE_CASES); empty serves every request.
    serve_cases: Tuple[str, ...] = ()
    # Where each line is also written, in closed segments (spool.py); unset
    # writes stdout only.
    log_dir: str = UNSET
    log_segment_seconds: float = DEFAULT_LOG_SEGMENT_SECONDS
    # The most the store and the segments may hold together; 0 is no limit.
    data_max_bytes: int = DEFAULT_DATA_MAX_BYTES

    @classmethod
    def from_env(cls, env: Dict[str, str]) -> "Config":
        return cls(
            listen_port=int(env.get("REPLAY_LISTEN_PORT", DEFAULT_LISTEN_PORT)),
            upstream_host=env.get("REPLAY_UPSTREAM_HOST", DEFAULT_UPSTREAM_HOST),
            upstream_port=int(env.get("REPLAY_UPSTREAM_PORT", DEFAULT_UPSTREAM_PORT)),
            upstream_timeout_seconds=float(env.get("REPLAY_UPSTREAM_TIMEOUT_SECONDS", DEFAULT_UPSTREAM_TIMEOUT_SECONDS)),
            store_dir=env.get("REPLAY_STORE_DIR", DEFAULT_STORE_DIR),
            redactor_path=env.get("REPLAY_REDACTOR_PATH", DEFAULT_REDACTOR_PATH),
            transcript_rules_path=env.get("REPLAY_TRANSCRIPT_RULES_PATH", DEFAULT_TRANSCRIPT_RULES_PATH),
            litellm_config_checksum=env.get("REPLAY_LITELLM_CONFIG_CHECKSUM", UNSET),
            litellm_image=env.get("REPLAY_LITELLM_IMAGE", UNSET),
            litellm_key_mode=env.get("REPLAY_LITELLM_KEY", litellm_key.DEFAULT_KEY_MODE),
            litellm_config_dir=env.get("REPLAY_LITELLM_CONFIG_DIR", UNSET),
            job_kind=env.get("REPLAY_JOB_KIND", UNSET),
            job_project=env.get("REPLAY_JOB_PROJECT", UNSET),
            job_build=env.get("REPLAY_JOB_BUILD", UNSET),
            job_pr=env.get("REPLAY_JOB_PR", UNSET),
            mode=env.get("REPLAY_MODE", F.MODE_SHADOW),
            cache_dir=env.get("REPLAY_CACHE_DIR", DEFAULT_CACHE_DIR),
            allow_serve=env.get("REPLAY_ALLOW_SERVE", UNSET) == ALLOW_SERVE_VALUE,
            serve_cases=tuple(case.strip() for case in env.get("REPLAY_SERVE_CASES", UNSET).split(SERVE_CASES_SEPARATOR)
                              if case.strip()),
            log_dir=env.get("REPLAY_LOG_DIR", UNSET),
            log_segment_seconds=float(env.get("REPLAY_LOG_SEGMENT_SECONDS", DEFAULT_LOG_SEGMENT_SECONDS)),
            data_max_bytes=int(env.get("REPLAY_DATA_MAX_BYTES", DEFAULT_DATA_MAX_BYTES)),
        )


class Metrics:
    """The proxy's own counters, served on /metrics."""

    NAMES = {
        "requests": "replay_shadow_requests_total",
        "completions": "replay_shadow_completions_total",
        "upstream_errors": "replay_shadow_upstream_errors_total",
        "analysis_errors": "replay_shadow_analysis_errors_total",
        "stored": "replay_shadow_requests_stored_total",
        "store_skipped": "replay_shadow_requests_store_skipped_total",
        "prompt_tokens": "replay_shadow_prompt_tokens_total",
        "analysis_dropped": "replay_shadow_analysis_dropped_total",
        "served": "replay_shadow_served_total",
        "recorded": "replay_shadow_recorded_total",
        "record_budget_spent": "replay_shadow_record_budget_spent_total",
        "log_file_errors": "replay_shadow_log_file_errors_total",
        "log_file_dropped": "replay_shadow_log_file_dropped_total",
    }

    def __init__(self, scrubbers_loaded: bool):
        self._lock = threading.Lock()
        self._values = {name: 0 for name in self.NAMES}
        self.scrubbers_loaded = scrubbers_loaded

    def add(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._values[name] += amount

    def get(self, name: str) -> int:
        with self._lock:
            return self._values[name]

    def render(self) -> str:
        with self._lock:
            lines = []
            for name, metric in self.NAMES.items():
                lines.append(f"# TYPE {metric} counter")
                lines.append(f"{metric} {self._values[name]}")
        lines.append("# TYPE replay_shadow_scrubbers_loaded gauge")
        lines.append(f"replay_shadow_scrubbers_loaded {1 if self.scrubbers_loaded else 0}")
        return "\n".join(lines) + "\n"


class ObserveTooLarge(Exception):
    """The observer has seen more of a response than it keeps."""


class RequestTooLarge(Exception):
    """A request body is larger than the proxy reads into memory."""


def tool_call_index(call: Any, default: int) -> int:
    """A streamed tool call's index: an int (not a bool) in [0, MAX_TOOL_CALLS), else ValueError."""
    if not isinstance(call, dict):
        raise TypeError("tool call delta is not an object")
    index = call.get("index", default)
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < MAX_TOOL_CALLS:
        raise ValueError("tool call index out of range")
    return index


def merge_delta(acc: Dict[str, Any], delta: Dict[str, Any]) -> Dict[str, Any]:
    """Fold one streamed delta into the assembled message; raises on a malformed one."""
    if not isinstance(delta, dict):
        raise TypeError("delta is not an object")
    for key, value in delta.items():
        if value is None:
            continue
        if key in CONCAT_KEYS and isinstance(value, str):
            acc[key] = (acc.get(key) or "") + value
        elif key == "tool_calls" and isinstance(value, list):
            calls = acc.setdefault("tool_calls", [])
            for call in value:
                index = tool_call_index(call, len(calls))
                while len(calls) <= index:
                    calls.append({})
                merge_delta(calls[index], call)
        elif isinstance(value, dict):
            merge_delta(acc.setdefault(key, {}), value)
        elif key == "name" and isinstance(value, str) and acc.get(key) and acc[key] != value:
            acc[key] = acc[key] + value
        else:
            acc[key] = value
    return acc


class ResponseObserver:
    """Reads the answer and usage out of response bytes as they stream past.

    Raises on anything it cannot read (the caller then stops observing and
    marks the line), and ObserveTooLarge past MAX_OBSERVED_BYTES.
    """

    def __init__(self, streaming: bool):
        self.streaming = streaming
        self.seen = 0
        self.buffer = b""
        self.data_lines: List[str] = []
        self.body = bytearray()
        self.message: Dict[str, Any] = {}
        self.usage: Optional[Dict[str, Any]] = None
        self.finish_reason: Optional[str] = None
        # A stream event carrying `error`: LiteLLM's way to end a stream it
        # could not finish, after whatever deltas it had already sent.
        self.stream_error = False

    def feed(self, data: bytes) -> None:
        self.seen += len(data)
        if self.seen > MAX_OBSERVED_BYTES:
            raise ObserveTooLarge()
        if not self.streaming:
            self.body.extend(data)
            return
        self.buffer += data
        while SSE_LINE_END in self.buffer:
            line, self.buffer = self.buffer.split(SSE_LINE_END, 1)
            self._line(line.decode("utf-8", "replace").rstrip(SSE_CR))

    def _line(self, line: str) -> None:
        """One SSE line: a blank line ends an event; `data:` lines of an event are joined."""
        if not line:
            self._dispatch()
        elif line.startswith(SSE_DATA_PREFIX):
            value = line[len(SSE_DATA_PREFIX):]
            self.data_lines.append(value[1:] if value.startswith(SSE_FIELD_SPACE) else value)

    def _dispatch(self) -> None:
        if not self.data_lines:
            return
        payload = SSE_DATA_JOIN.join(self.data_lines)
        self.data_lines = []
        if payload.strip() == SSE_DONE:
            return
        chunk = json.loads(payload)  # ValueError (or RecursionError) on a payload that is not JSON
        if not isinstance(chunk, dict):
            raise TypeError("event is not an object")
        if chunk.get(STREAM_ERROR_KEY):
            self.stream_error = True
        if chunk.get("usage"):
            self.usage = chunk["usage"]
        choices = chunk.get("choices") or []
        if not isinstance(choices, list):
            raise TypeError("choices is not a list")
        for choice in choices:
            if isinstance(choice, dict):
                merge_delta(self.message, choice.get("delta") or {})
                if choice.get("finish_reason"):
                    self.finish_reason = choice["finish_reason"]

    def finish(self) -> None:
        if self.streaming:
            if self.buffer:
                self._line(self.buffer.decode("utf-8", "replace").rstrip(SSE_CR))
                self.buffer = b""
            self._dispatch()
            return
        out = json.loads(bytes(self.body))  # ValueError on a 200 body that is not JSON
        if not isinstance(out, dict):
            raise TypeError("response is not an object")
        self.usage = out.get("usage")
        choices = out.get("choices") or []
        if choices and isinstance(choices[0], dict):
            self.message = choices[0].get("message") or {}
            self.finish_reason = choices[0].get("finish_reason")


def usage_tokens(usage: Optional[Dict[str, Any]]) -> Dict[str, Optional[int]]:
    usage = usage or {}
    details = usage.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        cached = usage.get("cache_read_input_tokens")
    completion_details = usage.get(COMPLETION_DETAILS) or {}
    return {
        F.PROMPT_TOKENS: usage.get(F.PROMPT_TOKENS),
        F.CACHED_TOKENS: cached,
        F.COMPLETION_TOKENS: usage.get(F.COMPLETION_TOKENS),
        F.REASONING_TOKENS: (
            completion_details.get(USAGE_REASONING_TOKENS) if isinstance(completion_details, dict) else None
        ),
        F.CACHE_WRITE_TOKENS: usage.get(USAGE_CACHE_WRITE_TOKENS),
    }


def _cost(value: Any) -> Optional[float]:
    """A finite, non-negative number of dollars from a number or a numeric string, else None."""
    if isinstance(value, bool):
        return None
    try:
        cost = float(value)
    except (TypeError, ValueError):
        return None
    return cost if math.isfinite(cost) and cost >= 0 else None


def litellm_cost(usage: Optional[Dict[str, Any]], headers: Dict[str, str], streamed: bool) -> Optional[float]:
    """LiteLLM's cost for the request: usage.cost, else the cost header of a non-streamed response."""
    if isinstance(usage, dict) and usage.get(USAGE_COST) is not None:
        return _cost(usage[USAGE_COST])
    if streamed:
        return None
    return _cost(headers.get(RESPONSE_COST_HEADER))


def attempted_retries(headers: Dict[str, str]) -> Any:
    """x-litellm-attempted-retries as an int when it parses, else as sent (None when absent)."""
    value = headers.get(ATTEMPTED_RETRIES_HEADER)
    try:
        return int(value) if value is not None else None
    except ValueError:
        return value


def answer_view(message: Dict[str, Any]) -> Dict[str, Any]:
    """What the answer says: its text and tool calls, without ids or signatures."""
    calls = []
    for call in message.get("tool_calls") or []:
        function = (call.get("function") or {}) if isinstance(call, dict) else {}
        calls.append({"name": function.get("name"), "arguments": function.get("arguments")})
    return {"content": message.get("content"), "tool_calls": calls}


def answer_hash(message: Dict[str, Any], mapping: normalizer.Mapping) -> Optional[str]:
    """Hash of the answer with this request's identifiers swapped for placeholders."""
    if not message:
        return None
    view = answer_view(message)
    if view["content"] is not None:
        view["content"] = mapping.apply_to_answer(str(view["content"]))
    for call in view["tool_calls"]:
        if call["arguments"] is not None:
            call["arguments"] = mapping.apply_to_answer(str(call["arguments"]))
    return normalizer.stable_hash(view)


def unstorable_reasons(
    body: Dict[str, Any], status: int, message: Dict[str, Any], headers: Dict[str, str],
    mapping: normalizer.Mapping, scrubber: request_store.Scrubber,
    upstream_incomplete: bool = False, client_disconnected: bool = False, observe_failed: bool = False,
    observe_too_large: bool = False, stored: Optional[Dict[str, Any]] = None,
    finish_reason: Optional[str] = None, stream_error: bool = False,
) -> List[str]:
    """Why replay would not have saved this answer (eval-design.md); empty when it would.

    `stored` is the answer as it would be saved (replay_cache.stored_answer),
    when the caller has it already. `finish_reason` is the response's: one of
    STORABLE_FINISH_REASONS marks a finished answer, and so does none on a
    response that was not streamed. A stream that names none, or that carried
    an error event (`stream_error`), ended without the model finishing.
    """
    for flag, reason in (
        (upstream_incomplete, F.UNSTORABLE_UPSTREAM_INCOMPLETE),
        (client_disconnected, F.UNSTORABLE_CLIENT_DISCONNECTED),
        (observe_too_large, F.UNSTORABLE_OBSERVE_TOO_LARGE),
        (observe_failed, F.UNSTORABLE_OBSERVE_FAILED),
    ):
        if flag:
            return [reason]
    if status != HTTP_OK or not (message.get("content") or message.get("tool_calls")):
        return [F.UNSTORABLE_NO_ANSWER]
    reasons = []
    if finish_reason and finish_reason not in STORABLE_FINISH_REASONS:
        reasons.append(F.UNSTORABLE_UNFINISHED)
    if stream_error:
        reasons.append(F.UNSTORABLE_STREAM_ERROR)
    elif body.get(F.STREAM) and not finish_reason:
        reasons.append(F.UNSTORABLE_STREAM_UNFINISHED)
    group = headers.get(MODEL_GROUP_HEADER)
    if group is None:
        reasons.append(F.UNSTORABLE_NO_MODEL_GROUP)
    elif group != body.get(F.MODEL):
        reasons.append(F.UNSTORABLE_OTHER_MODEL_GROUP)
    if headers.get(ATTEMPTED_FALLBACKS_HEADER, NO_FALLBACKS) != NO_FALLBACKS:
        reasons.append(F.UNSTORABLE_FALLBACK)
    view = answer_view(message)
    texts = [str(view["content"] or "")] + [str(c["arguments"] or "") for c in view["tool_calls"]]
    if any(mapping.answer_repeats_bare_number(t) for t in texts):
        reasons.append(F.UNSTORABLE_REPEATS_NUMBER)
    if any(mapping.answer_repeats_age(t) for t in texts):
        reasons.append(F.UNSTORABLE_REPEATS_AGE)
    if stored is None:
        stored = replay_cache.stored_answer(message, mapping)
    normalized = replay_cache.answer_texts(stored)
    if any(mapping.identifier_left_literal(t) for t in normalized):
        reasons.append(F.UNSTORABLE_BOUND_VALUE_LEFT_LITERAL)
    if any(mapping.has_identifier(t) for t in normalized):
        reasons.append(F.UNSTORABLE_UNBOUND_IDENTIFIER)
    if any(mapping.answer_names_dropped_file(t) for t in texts):
        reasons.append(F.UNSTORABLE_NAMES_DROPPED_FILE)
    if any(mapping.answer_talks_about_dropped_queue(t) for t in texts):
        reasons.append(F.UNSTORABLE_TALKS_ABOUT_DROPPED_QUEUE)
    if any(mapping.has_timestamp(t) for t in normalized):
        reasons.append(F.UNSTORABLE_UNBOUND_TIMESTAMP)
    # Read after the swap: a timestamp the answer copied from the request is a
    # placeholder by now and is served with this run's value, so only a date it
    # wrote itself (or a weekday) still counts as repeating the recording's day.
    if any(mapping.answer_repeats_date(t) for t in normalized):
        reasons.append(F.UNSTORABLE_REPEATS_DATE)
    if not scrubber.available:
        reasons.append(F.UNSTORABLE_SCRUBBERS_UNAVAILABLE)
        return reasons
    try:
        if scrubber.answer_masks_credential(message):
            reasons.append(F.UNSTORABLE_SCRUB_MASKS_CREDENTIAL)
        messages = body.get(request_store.MESSAGES_KEY)
        if scrubber.secret_read_call_ids(messages if isinstance(messages, list) else []):
            reasons.append(F.UNSTORABLE_FOLLOWS_SECRET_READ)
    except Exception:
        reasons.append(F.UNSTORABLE_SCRUB_FAILED)
    return reasons


def diff_snippets(saved: Optional[str], current: str) -> Dict[str, Any]:
    """Short windows of two normalized messages around their first difference, and a signature.

    With no saved message (not in the cache: a presubmit fetches no stored
    messages, fetch_cache.py --no-messages) there is no difference to place:
    the saved snippet and the signature are None, and the current snippet is
    the message's opening.
    """
    other = saved or ""
    first = next((i for i, (a, b) in enumerate(zip(other, current)) if a != b), min(len(other), len(current)))
    start = max(0, first - MISS_CONTEXT_CHARS)

    def narrow(text: str) -> str:
        window = text[max(0, first - SIGNATURE_BEFORE_CHARS): first + SIGNATURE_AFTER_CHARS]
        return SIGNATURE_COLLAPSE_RE.sub(SIGNATURE_DIGITS, window)

    return {
        F.MISS_SAVED_SNIPPET: saved[start: start + MISS_SNIPPET_CHARS] if saved is not None else None,
        F.MISS_CURRENT_SNIPPET: current[start: start + MISS_SNIPPET_CHARS],
        F.MISS_SIGNATURE: narrow(other) + SIGNATURE_SEPARATOR + narrow(current) if saved is not None else None,
    }


def refusal(via: str, guard: str) -> Dict[str, Any]:
    """The miss block's record of a matched saved answer a guard refused to serve."""
    return {F.REFUSED_VIA: via, F.REFUSED_GUARD: guard}


def blank(value: Any) -> bool:
    """Whether `value` carries no wording: None, a whitespace-only string, or containers of blanks.

    A dict's `type` (a content part's kind) and opaque fields (a signature)
    are skipped; any other value, a number included, counts as wording.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return all(blank(item) for item in value)
    if isinstance(value, dict):
        return all(blank(v) for k, v in value.items()
                   if k != PART_TYPE_KEY and not normalizer.OPAQUE_KEY_RE.search(str(k)))
    return False


def silent_answer(message: Any) -> bool:
    """Whether an assistant message holds nothing the slot key blanks: no text, no thinking or reasoning.

    Its tool calls (ids, thought signatures in them included) are what the
    slot key keeps; every other field must be blank (SLOT_KEPT_FIELDS).
    """
    return isinstance(message, dict) and all(
        blank(value) for key, value in message.items()
        if key not in SLOT_KEPT_FIELDS and not normalizer.OPAQUE_KEY_RE.search(str(key)))


def answers_silent(messages: List[Any]) -> bool:
    """Whether every assistant message among raw `messages` is silent (silent_answer)."""
    return all(silent_answer(m) for m in messages
               if isinstance(m, dict) and m.get(ROLE_KEY) == normalizer.ASSISTANT_ROLE)


def scrubbed_blanks_restored(value: Any) -> Any:
    """`value` from a scrubbed message, with SCRUBBED_EMPTY_STRINGS read back as None."""
    if isinstance(value, str):
        return None if value in SCRUBBED_EMPTY_STRINGS else value
    if isinstance(value, list):
        return [scrubbed_blanks_restored(item) for item in value]
    if isinstance(value, dict):
        return {k: scrubbed_blanks_restored(v) for k, v in value.items()}
    return value


# A request normalized as of when it arrived, and its exact fingerprint.
Keyed = Tuple[normalizer.NormalizedRequest, str]
# A servable replay hit: the restored answer, its saved entry, the fingerprint
# it is saved under, how it matched (VIA_EXACT or VIA_ANSWER_SLOTS), which of
# the key's answers it is (its identity; replay_cache.LEGACY_ANSWER for the
# older layout's), how many answers the key has, the served answer's weight,
# the key's total weight, and where the draw's seed came from (SEED_*).
Hit = Tuple[Dict[str, Any], Dict[str, Any], str, str, str, int, int, int, str]


def seeded_draw(weights: Tuple[int, ...], seed: str, attempt: int) -> int:
    """A weighted random index into `weights`, fixed by (`seed`, `attempt`).

    Index i comes up with probability weights[i] / sum(weights). The draw is
    sha256 of the seed and the attempt number, never Python's hash(), so it
    is the same on every pod and every process.
    """
    material = f"{seed}{SEED_SEPARATOR}{attempt}".encode(SEED_ENCODING)
    point = int.from_bytes(hashlib.sha256(material).digest(), SEED_BYTE_ORDER) % sum(weights)
    for index, weight in enumerate(weights):
        if point < weight:
            return index
        point -= weight
    raise AssertionError("unreachable: point is below the weights' sum")


def seeded_order(weights: Tuple[int, ...], seed: str) -> List[int]:
    """The answers a lookup tries, in order, each once: a seeded weighted random pick, then fall-through.

    The first is a draw over every answer by weight. If it is refused, the
    next is a draw over the answers left, by their own weights, with a seed
    derived from the first (the attempt number), and so on down, so an answer
    that is always refused has its share split among the rest in proportion to
    their weights, and every answer is tried before the request goes live.
    The same seed gives the same order; a different seed an independent one.
    """
    left = list(range(len(weights)))
    order: List[int] = []
    while left:
        position = seeded_draw(tuple(weights[i] for i in left), seed, len(order))
        order.append(left.pop(position))
    return order


# Tells the analysis worker to stop.
_STOP = object()


class ShadowProxy:
    """Shared state for the handlers: configuration, scrubbers, store, metrics."""

    def __init__(self, config: Config, out=None):
        if config.mode not in F.MODES:
            raise ValueError(f"REPLAY_MODE must be one of {', '.join(F.MODES)}, not {config.mode!r}")
        if config.mode == F.MODE_REPLAY and not config.allow_serve:
            raise ValueError(
                "replay mode serves saved answers instead of calling the model; "
                f"it starts only with REPLAY_ALLOW_SERVE={ALLOW_SERVE_VALUE}"
            )
        bad_cases = [case for case in config.serve_cases if not CASE_ID_RE.fullmatch(case)]
        if bad_cases:
            raise ValueError(f"REPLAY_SERVE_CASES holds what is not a case id: {', '.join(map(repr, bad_cases))}")
        self.serve_cases = frozenset(config.serve_cases)
        self.config = config
        self.cache = replay_cache.AnswerCache(config.cache_dir) if config.mode != F.MODE_SHADOW else None
        # Replay reads a cache another job recorded; its index is built at start,
        # and again whenever the seed marker changes (refresh_index).
        self.index = replay_cache.PrefixIndex(self.cache.entries()) if config.mode == F.MODE_REPLAY else None
        self.index_empty = not (self.index and self.index.by_prefix)
        self._index_stamp: Optional[int] = self._seed_stamp() if config.mode == F.MODE_REPLAY else None
        self.litellm_key = litellm_key.load(
            config.litellm_key_mode, config.litellm_config_dir, config.litellm_image, config.litellm_config_checksum,
        )
        # The full checksum and image always, for the log lines; with the
        # answer key, also what keys on in their place.
        answer = self.litellm_key.answer
        self.key_context = normalizer.KeyContext(
            config.litellm_config_checksum, config.litellm_image,
            litellm_answer_config=self.litellm_key.answer_config if answer else None,
            litellm_image_tag=self.litellm_key.image_tag if answer else None,
            litellm_redaction=self.litellm_key.redaction if answer else None,
        )
        self.scrubber = request_store.Scrubber(config.redactor_path, config.transcript_rules_path)
        self.budget: Optional[spool.DataBudget] = None
        if config.data_max_bytes > 0:
            # Record mode's cache is emptied by the collector as it copies it,
            # like the store and the segments, so it counts against the same
            # budget; replay's is a seeded, bounded copy that must stay whole.
            roots = [config.store_dir, config.log_dir]
            if config.mode == F.MODE_RECORD:
                roots.append(config.cache_dir)
            self.budget = spool.DataBudget(roots, config.data_max_bytes, DATA_BUDGET_INTERVAL_SECONDS)
        self.store = request_store.RequestStore(config.store_dir, self.scrubber, self.budget)
        self.metrics = Metrics(self.scrubber.available)
        self.segments: Optional[spool.SegmentLog] = None
        self.segments_error: Optional[str] = None
        if config.log_dir:
            try:
                self.segments = spool.SegmentLog(
                    config.log_dir, spool.segment_prefix(), config.log_segment_seconds, self.budget
                )
            except OSError as exc:  # stdout still carries every line
                self.segments_error = type(exc).__name__
        self._stopping = threading.Event()
        # Set, under the log lock, once the open segment is closed for good:
        # a line logged after that goes to stdout only, so a worker still busy
        # past close()'s deadline cannot open a segment nobody will close.
        self._segments_closed = False
        self._roller: Optional[threading.Thread] = None
        if self.segments is not None:
            self._roller = threading.Thread(target=self._roll, name="replay-shadow-segments", daemon=True)
            self._roller.start()
        self.diagnosis = diagnosis.DiagnosisHasher()
        # (context, answer) of each slot answers_recorded has checked, by the
        # digests of its raw prefix and answer; oldest dropped past the capacity.
        self._variants: "OrderedDict[str, Tuple[Tuple[str, str], str]]" = OrderedDict()
        self._variant_lock = threading.Lock()
        # Each lookup counter's count (next_turn).
        self._turns: "OrderedDict[str, int]" = OrderedDict()
        self._turn_lock = threading.Lock()
        self.out = out if out is not None else sys.stdout
        self._log_lock = threading.Lock()
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=ANALYSIS_QUEUE_SIZE)
        self._worker = threading.Thread(target=self._work, name="replay-shadow-analysis", daemon=True)
        self._worker.start()

    def keyed(self, body: Dict[str, Any], received: float) -> Keyed:
        """The request normalized as of `received`, and its exact fingerprint."""
        normalized = normalizer.normalize_request(body, received)
        return normalized, normalizer.fingerprint(normalized, self.key_context)

    def lookup(
        self, body: Dict[str, Any], received: float, keyed: Optional[Keyed] = None,
        eval_run: Optional[str] = None,
    ) -> Tuple[Optional[Hit], Optional[Dict[str, Any]]]:
        """Replay mode: (hit, None) on a servable hit; see Hit for its parts.

        On a miss, (None, None), or (None, refusal) when a key matched saved
        answers that guards refused: the key and the guard, for the miss block.
        A key with several saved answers serves one by a weighted random pick,
        each answer in proportion to how often graded runs produced it (its
        weight, replay_cache.AnswerCache.weights; 1 when the cache gives none),
        seeded by the request's eval run tag (`eval_run`: run id, case and
        repetition), the key and how many times this pod looked that pair up
        (seed()), so a repetition's picks are reproducible and another run or
        repetition draws independently, as live repetitions do. A refused answer falls through to a draw over
        the answers left (seeded_order), so a request is served whichever of
        them its guards allow and goes live only when they refuse every one.
        `keyed` is the request's normalization and fingerprint (keyed()), when
        the caller has them already. A request whose case serves_case() refuses
        is a miss on every path, before the cache is read.
        """
        messages = body.get(request_store.MESSAGES_KEY)
        messages = messages if isinstance(messages, list) else []
        # Noted now, not by the background analysis, so a later request's
        # slots can normalize this one's prefixes as of when they arrived.
        digests, _ = self.diagnosis.first_seen_with_digests(messages, received)
        prefix_seen = self.prefix_first_seen(body, digests, received)
        if not self.serves_case(eval_run):
            return None, None
        normalized, fingerprint = keyed or self.keyed(body, received)
        via = F.VIA_EXACT
        saved = self.cache.answers(fingerprint)
        if not saved:
            # The same conversation recorded after a kanban_show called with
            # other arguments: every answer here must be one a recording stored.
            slot_key, slots = normalizer.answer_slots(normalized, self.key_context)
            recorded = self.cache.load_slot(slot_key) if slots else None
            if recorded is None:
                return None, None
            # Slots bridge only kanban_show's arguments: an earlier answer's
            # words or thinking, which the key also blanks, may differ from the
            # recording's, and the saved answer followed the recording's. This
            # request's side here; the recording's per answer (_servable).
            if not answers_silent(messages):
                return None, refusal(F.VIA_ANSWER_SLOTS, F.GUARD_ANSWER_HAS_TEXT)
            fingerprint, via, saved = recorded, F.VIA_ANSWER_SLOTS, self.cache.answers(recorded)
            if any(entry is not None for _, entry in saved) and not self.answers_recorded(
                    body, messages, digests, prefix_seen, received):
                return None, refusal(via, F.GUARD_ANSWER_NOT_RECORDED)
        if not saved:
            return None, refusal(via, F.GUARD_UNREADABLE_ENTRY)
        found = self.cache.weights(fingerprint) if len(saved) > 1 else {}
        weights = tuple(found.get(name, 1) for name, _ in saved)
        source, seed = self.seed(fingerprint, eval_run)
        first_guard = None
        for index in seeded_order(weights, seed):
            name, entry = saved[index]
            answer, guard = self._servable(name, entry, fingerprint, via, normalized)
            if answer is not None:
                return (answer, entry, fingerprint, via, name, len(saved), weights[index], sum(weights), source), None
            first_guard = first_guard or guard
        refused = refusal(via, first_guard or F.GUARD_UNREADABLE_ENTRY)
        if len(saved) > 1:
            refused[F.REFUSED_ALTERNATES] = len(saved)
        return None, refused

    def serves_case(self, eval_run: Optional[str]) -> bool:
        """Whether replay may serve a request tagged `eval_run`.

        Always, when REPLAY_SERVE_CASES is empty. Otherwise only when the tag
        is well formed and its case segment is listed; an untagged request
        (Hermes' auxiliary calls, a night with tags off) goes live.
        """
        if not self.serve_cases:
            return True
        if not eval_run or not EVAL_RUN_RE.fullmatch(eval_run):
            return False
        return eval_run.split(EVAL_RUN_SEPARATOR)[EVAL_RUN_CASE_SEGMENT] in self.serve_cases

    def seed(self, fingerprint: str, eval_run: Optional[str]) -> Tuple[str, str]:
        """(SEED_* source, seed) for a lookup of `fingerprint`'s answers.

        Tagged: the eval run tag, the key, and this pod's count of earlier
        lookups of that key under that tag (next_turn), so a run, case and
        repetition draw the same answers on a re-run of the same lookups, a
        client re-sending the same request draws again as it would live, and a
        /retest (a new run id) draws independently. Untagged (a night with tags
        off, Hermes' auxiliary calls): the key and this pod's count of untagged
        lookups of it, so a pod given the same requests in the same order draws
        the same answers.
        """
        if eval_run:
            counter = SEED_SEPARATOR.join((SEED_EVAL_RUN, eval_run, fingerprint))
            return SEED_EVAL_RUN, SEED_SEPARATOR.join((counter, str(self.next_turn(counter))))
        counter = SEED_SEPARATOR.join((SEED_TURN, fingerprint))
        return SEED_TURN, SEED_SEPARATOR.join((counter, str(self.next_turn(counter))))

    def next_turn(self, counter: str) -> int:
        """This pod's count of earlier lookups under `counter` (seed()): 0 for its first, then 1, 2, ..."""
        with self._turn_lock:
            turn = self._turns.get(counter, 0)
            self._turns[counter] = turn + 1
            self._turns.move_to_end(counter)
            while len(self._turns) > TURN_MEMO_CAPACITY:
                self._turns.popitem(last=False)
        return turn

    def _servable(
        self, name: str, entry: Optional[Dict[str, Any]], fingerprint: str, via: str,
        normalized: normalizer.NormalizedRequest,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """One saved answer restored for this request, or None and the guard that refused it.

        An alternate (`name` set) must say it answers the fingerprint it is
        filed under, as record mode writes it; the older layout's entry is
        read as before.
        """
        if entry is None or not isinstance(entry.get(replay_cache.ENTRY_ANSWER), dict):
            return None, F.GUARD_UNREADABLE_ENTRY
        if name != replay_cache.LEGACY_ANSWER and entry.get(replay_cache.ENTRY_FINGERPRINT) != fingerprint:
            return None, F.GUARD_UNREADABLE_ENTRY
        if via == F.VIA_ANSWER_SLOTS:
            # The recording's side of the slot rule lookup checks for this
            # request: its earlier answers, at the same positions, silent too.
            silent = self.recorded_history_silent(entry, normalized)
            if silent is None:
                return None, F.GUARD_RECORDED_HISTORY_UNKNOWN
            if not silent:
                return None, F.GUARD_ANSWER_HAS_TEXT
            named = set(normalizer.PLACEHOLDER_RE.findall(json.dumps(entry[replay_cache.ENTRY_ANSWER], ensure_ascii=False)))
            # A timestamp's positions only ever count non-assistant messages.
            named = {t for t in named if normalizer.token_class(t) != normalizer.TIME_LITERAL_CLASS}
            if not named <= normalizer.placeholders_outside_answers(normalized):
                # A value only an answer named could carry another number here.
                return None, F.GUARD_VALUE_ONLY_IN_ANSWERS
        answer, missing = replay_cache.restore_answer(entry[replay_cache.ENTRY_ANSWER], normalized.mapping)
        if missing:
            return None, F.GUARD_UNBOUND_PLACEHOLDER
        # The other direction of the record-time check: a file this run's
        # dropped list names, which the recording's run may not have had.
        if any(normalized.mapping.answer_names_dropped_file(t) for t in replay_cache.answer_texts(answer)):
            return None, F.GUARD_NAMES_DROPPED_FILE
        return answer, None

    def recorded_history_silent(
        self, entry: Dict[str, Any], normalized: normalizer.NormalizedRequest,
    ) -> Optional[bool]:
        """Whether the request `entry` answered held only silent answers where this request holds answers.

        Record mode notes it in the entry from the raw request
        (replay_cache.ENTRY_EARLIER_ANSWERS_SILENT). An entry recorded before
        that has it read from the scrubbed messages record mode saved by the
        entry's diag_message_hashes (save_message): None when any of them is
        not in the cache or cannot be read, which refuses the slot as unknown.
        """
        noted = entry.get(replay_cache.ENTRY_EARLIER_ANSWERS_SILENT)
        if isinstance(noted, bool):
            return noted
        hashes = entry.get(replay_cache.ENTRY_DIAG_MESSAGE_HASHES)
        roles = normalized.roles()
        if not isinstance(hashes, list) or len(hashes) != len(roles):
            return None
        for message_hash, role in zip(hashes, roles):
            if role != normalizer.ASSISTANT_ROLE:
                continue
            text = self.cache.load_message(message_hash) if isinstance(message_hash, str) else None
            try:
                message = json.loads(text) if text is not None else None
            except ValueError:
                message = None
            if not isinstance(message, dict):
                return None
            if not silent_answer(scrubbed_blanks_restored(message)):
                return False
        return True

    @staticmethod
    def settings_chain(body: Dict[str, Any]) -> str:
        """The root of a request's prefix chain: its settings, raw. Each prefix extends it by a message digest."""
        settings = {k: v for k, v in body.items() if k not in normalizer.KEY_DROP_FIELDS and k != normalizer.MESSAGES_FIELD}
        return normalizer.stable_hash(settings)

    def prefix_first_seen(self, body: Dict[str, Any], digests: List[str], received: float) -> List[float]:
        """When this proxy first saw each prefix of the request, noting `received` for new ones.

        Element i is for the settings and the first i messages, so it is when
        this conversation (or one identical up to there) sent the request
        that message i answered. A message's own first sighting is not: a
        static one, a skill's text, arrives in every conversation.
        """
        chain = self.settings_chain(body)
        seen = [self.diagnosis.note(chain, received)]
        for digest in digests:
            chain = normalizer.stable_hash([chain, digest])
            seen.append(self.diagnosis.note(chain, received))
        return seen

    def answers_recorded(
        self, body: Dict[str, Any], messages: List[Any], digests: List[str], prefix_seen: List[float], received: float,
    ) -> bool:
        """Whether each assistant message is an answer a recording stored for the request it replied to.

        Each is checked against that request: the messages before it, with the
        settings, normalized on their own as of when that prefix first arrived
        (prefix_first_seen), as record mode normalized the request when it
        noted the answer. That pair depends only on the raw prefix and the
        answer (and, in this process, on when the prefix arrived), so it is
        kept by their digests: each turn normalizes only its new answer's
        prefix, not every earlier one.
        """
        for variant in self.history_variants(body, messages, digests, prefix_seen, received):
            if not self.cache.has_variant(*variant):
                return False
        return True

    def history_variants(
        self, body: Dict[str, Any], messages: List[Any], digests: List[str], prefix_seen: List[float], received: float,
        last_only: bool = False,
    ):
        """(context, answer) of each assistant message, as record mode noted the answer to the request before it.

        `prefix_seen` is prefix_first_seen's. Memoized by the digests of the
        prefix, so each answer is normalized once per process. With
        `last_only`, only the last assistant message's.
        """
        chain = self.settings_chain(body)
        indices = [i for i, m in enumerate(messages)
                   if isinstance(m, dict) and m.get(ROLE_KEY) == normalizer.ASSISTANT_ROLE]
        wanted = set(indices[-1:] if last_only else indices)
        for index, message in enumerate(messages):
            if index in wanted:
                memo_key = normalizer.stable_hash([chain, digests[index]])
                with self._variant_lock:
                    variant = self._variants.get(memo_key)
                if variant is None:
                    asked = dict(body)
                    asked[request_store.MESSAGES_KEY] = messages[:index]
                    now = prefix_seen[index] if index else received
                    variant = normalizer.answer_variant(normalizer.normalize_request(asked, now), message, self.key_context)
                    with self._variant_lock:
                        self._variants[memo_key] = variant
                        while len(self._variants) > VARIANT_MEMO_CAPACITY:
                            self._variants.popitem(last=False)
                yield variant
            chain = normalizer.stable_hash([chain, digests[index]])

    def submit(
        self, body: Dict[str, Any], received: float, upstream: Dict[str, Any], request_bytes: int,
        served: Optional[Dict[str, Any]] = None, keyed: Optional[Keyed] = None,
    ) -> None:
        """Queue one request's analysis; never waits. A full queue drops it and logs that.

        `keyed`, when replay mode already normalized and fingerprinted the
        request to look it up, is carried to the analysis so neither is redone.
        """
        try:
            self._queue.put_nowait((body, received, upstream, request_bytes, served, keyed))
        except queue.Full:
            self.metrics.add("analysis_dropped")
            self.log({F.EVENT: F.REQUEST_EVENT, F.SCHEMA: F.LOG_SCHEMA_VERSION, F.TS: received,
                      F.JOB: self.job(), F.STATUS: upstream["status"], F.ERROR: F.ERROR_ANALYSIS_DROPPED,
                      **self.served_fields(served), **self.eval_fields(upstream)})

    @staticmethod
    def eval_fields(upstream: Dict[str, Any]) -> Dict[str, Any]:
        """The eval run tag fields every request line carries, even one whose analysis was lost."""
        return {F.EVAL_RUN: upstream.get(F.EVAL_RUN), F.EVAL_AGENT: upstream.get(F.EVAL_AGENT)}

    def served_fields(self, served: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """The mode and served fields every request line carries, even one whose analysis was lost."""
        fields: Dict[str, Any] = {F.MODE: self.config.mode, F.SERVED: served is not None}
        if served is not None:
            fields[F.SERVED_FROM] = served.get(replay_cache.ENTRY_RECORDED_BY)
            # What LiteLLM ran when the answer was recorded, beside this line's
            # own litellm_config_checksum and litellm_image: None for an entry
            # saved before entries carried them.
            fields[F.SERVED_LITELLM_CONFIG_CHECKSUM] = served.get(replay_cache.ENTRY_LITELLM_CONFIG_CHECKSUM)
            fields[F.SERVED_LITELLM_IMAGE] = served.get(replay_cache.ENTRY_LITELLM_IMAGE)
        return fields

    def drain(self) -> None:
        """Wait until every queued analysis has been logged (tests, shutdown)."""
        self._queue.join()

    def close(self, timeout: Optional[float] = None) -> None:
        """Log what is queued, stop the worker, and close the open segment.

        With `timeout`, gives the queued analyses at most that long; what is
        still queued then is not logged, and the segment is closed anyway.
        """
        deadline = None if timeout is None else time.monotonic() + timeout

        def left() -> Optional[float]:
            return None if deadline is None else max(0.0, deadline - time.monotonic())

        try:
            self._queue.put(_STOP, timeout=left())
        except queue.Full:
            pass
        self._worker.join(left())
        self._stopping.set()
        if self._roller is not None:
            self._roller.join(left())
        with self._log_lock:
            self._segments_closed = True
            if self.segments is not None:
                try:
                    self.segments.close()
                except OSError:
                    self.metrics.add("log_file_errors")
        if self.budget is not None:
            self.budget.close()

    def _roll(self) -> None:
        while not self._stopping.wait(SEGMENT_ROLL_CHECK_SECONDS):
            try:
                self.segments.roll_if_due()  # type: ignore[union-attr]
            except OSError:
                self.metrics.add("log_file_errors")

    def _work(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                self._queue.task_done()
                return
            body, received, upstream, request_bytes, served, keyed = item
            try:
                try:
                    entry = self.analyze(body, received, upstream, request_bytes, served, keyed)
                except Exception as exc:  # one bad request never stops the worker
                    self.metrics.add("analysis_errors")
                    # The type name only: an exception's message can quote request text.
                    entry = {F.EVENT: F.REQUEST_EVENT, F.SCHEMA: F.LOG_SCHEMA_VERSION, F.TS: received,
                             F.JOB: self.job(), F.STATUS: upstream["status"], F.ERROR: type(exc).__name__,
                             **self.served_fields(served), **self.eval_fields(upstream)}
                self.log(entry)
            except Exception:  # a failed write to stdout loses this line, not the worker
                self.metrics.add("analysis_errors")
            finally:
                self._queue.task_done()

    def _secret_reads(self, raw: List[Any], walked: List[Any]) -> Optional[set]:
        """The ids, as the walked messages name them, of tool calls that print a secret; None when unknowable.

        Computed from the raw request, as the request store does, and carried to
        the walked messages through each tool result's walked `tool_call_id`.
        """
        if not self.scrubber.available:
            return None
        try:
            reads = self.scrubber.secret_read_call_ids(raw)
        except Exception:
            return None
        return {
            walked_message.get(request_store.TOOL_CALL_ID_KEY)
            for raw_message, walked_message in zip(raw, walked)
            if isinstance(raw_message, dict) and isinstance(walked_message, dict)
            and raw_message.get(request_store.TOOL_CALL_ID_KEY) in reads
        }

    def _scrubbed_message(self, walked: Any, secret_reads: Optional[set]) -> Optional[str]:
        """A normalized message scrubbed as the request store scrubs one, or None when it cannot be.

        A tool result whose call printed a secret is withheld whole
        (`secret_reads`, from _secret_reads); None there means nothing is scrubbed.
        """
        if secret_reads is None:
            return None
        try:
            return json.dumps(self.scrubber.message(walked, secret_reads), sort_keys=True, ensure_ascii=False)
        except Exception:
            return None

    def record(
        self, entry: Dict[str, Any], upstream: Dict[str, Any], normalized: normalizer.NormalizedRequest,
        stored: Dict[str, Any], raw_messages: List[Any], diag_walked: List[Any], received: float,
    ) -> bool:
        """Record mode: save a storable answer under its fingerprint; True when this call saved it.

        False too when the same answer to the same key was saved already: each
        distinct answer is saved once.

        A cache that cannot be written costs the recording, never the log line
        or the stored request: the line says `recorded: false` and why
        (`record_error`), as RequestStore.write reports its own failures.
        """
        if entry[F.UNSTORABLE]:
            return False
        if self.budget is not None and not self.budget.allows():
            # The cache counts against the data budget in record mode, so a
            # cache the collector can't empty stops growing before the volume fills.
            entry[F.RECORD_ERROR] = F.RECORD_ERROR_BUDGET
            self.metrics.add("record_budget_spent")
            return False
        try:
            return self._record(entry, upstream, normalized, stored, raw_messages, diag_walked, received)
        except OSError as exc:
            entry[F.RECORD_ERROR] = type(exc).__name__
            return False

    def _record(
        self, entry: Dict[str, Any], upstream: Dict[str, Any], normalized: normalizer.NormalizedRequest,
        stored: Dict[str, Any], raw_messages: List[Any], diag_walked: List[Any], received: float,
    ) -> bool:
        # The model's own answer to this request, noted as one a later request's
        # slot may hold (answer_variant says how replay finds it). Only answers
        # this proxy recorded count: never a client's assistant message, a
        # fallback's answer or any other unstorable one. Each recording notes its
        # own, so two that answered differently both count.
        variant = entry.get(F.ANSWER_VARIANT) or normalizer.answer_variant(normalized, upstream["message"], self.key_context)
        # The entry first and the slot pointer last, so a failure in between
        # never leaves a pointer to an entry that was not written. Every
        # distinct answer to the key is kept, each in a file of its own named
        # by the line's STORED_ANSWER_HASH: the hash of exactly what is saved
        # and served (the answer and its finish reason), opaque ids and
        # signatures aside (replay_cache.stored_hash),
        # so two answers that differ in anything served never share a file.
        # answer_variant's identity is coarser (it renames ages, pids and keyed
        # numbers the request never held), so it must not name one. A second
        # run's different answer is saved beside the first, and the publisher
        # keeps each one a graded run gave.
        saved = self.cache.save_alternate(entry[F.FINGERPRINT], entry[F.STORED_ANSWER_HASH], {
            replay_cache.ENTRY_FINGERPRINT: entry[F.FINGERPRINT],
            replay_cache.ENTRY_ANSWER: stored,
            replay_cache.ENTRY_FINISH_REASON: upstream.get("finish_reason"),
            replay_cache.ENTRY_USAGE: upstream["usage"],
            replay_cache.ENTRY_MESSAGE_HASHES: entry[F.MESSAGE_HASHES],
            replay_cache.ENTRY_DIAG_MESSAGE_HASHES: entry[F.DIAG_MESSAGE_HASHES],
            replay_cache.ENTRY_DIAG_SETTINGS_HASH: entry[F.DIAG_SETTINGS_HASH],
            replay_cache.ENTRY_RECORDED_BY: entry[F.JOB],
            replay_cache.ENTRY_RECORDED_AT: received,
            replay_cache.ENTRY_NORMALIZER_VERSION: self.key_context.normalizer_version,
            # The whole config and image the answer was recorded under, never
            # part of any key, so a served line can say whether they differ.
            replay_cache.ENTRY_LITELLM_CONFIG_CHECKSUM: self.key_context.litellm_config_checksum,
            replay_cache.ENTRY_LITELLM_IMAGE: self.key_context.litellm_image,
            # Whether a slot may serve this answer past this request's earlier
            # answers (recorded_history_silent); never part of any key.
            replay_cache.ENTRY_EARLIER_ANSWERS_SILENT: answers_silent(raw_messages),
        })
        self.cache.add_variant(*variant)
        slot_key, slots = normalizer.answer_slots(normalized, self.key_context)
        if slots:
            self.cache.save_slot(slot_key, entry[F.FINGERPRINT])
        # Each distinct message once, normalized and scrubbed, for a later miss's
        # snippet, and for a slot's check that an entry recorded before
        # ENTRY_EARLIER_ANSWERS_SILENT had silent earlier answers. Most are already saved (every request repeats its history), so
        # only the new ones are scrubbed, against the whole request's secret reads.
        missing = [(h, w) for h, w in zip(entry[F.DIAG_MESSAGE_HASHES], diag_walked) if not self.cache.has_message(h)]
        secret_reads = self._secret_reads(raw_messages, diag_walked) if missing else None
        for message_hash, walked in missing:
            text = self._scrubbed_message(walked, secret_reads)
            if text is not None:
                self.cache.save_message(message_hash, text)
        if saved:
            self.metrics.add("recorded")
        return saved

    def miss_block(
        self, entry: Dict[str, Any], raw_messages: List[Any], diag_walked: List[Any],
        refused: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Replay mode, on a miss: the closest saved request, where this one first differs, and any refusal."""
        block = self._closest(entry, raw_messages, diag_walked)
        if refused:
            block[F.MISS_REFUSED] = refused
        return block

    def _seed_stamp(self) -> Optional[int]:
        try:
            return os.stat(os.path.join(self.config.cache_dir, replay_cache.SEED_MARKER)).st_mtime_ns
        except OSError:
            return None

    def refresh_index(self) -> None:
        """Rebuild the miss index when the cache was seeded since it was built.

        The replay lane seeds the cache after the proxy has started (and again
        into a pod that replaced one), so an index built only at start would
        report every miss as `no_saved_request`. Serving never needs this:
        every lookup reads the cache as it is. Runs on the analysis thread.
        """
        stamp = self._seed_stamp()
        if stamp is None or stamp == self._index_stamp:
            return
        self._index_stamp = stamp
        index = replay_cache.PrefixIndex(self.cache.entries())
        self.index, self.index_empty = index, not index.by_prefix

    def _closest(self, entry: Dict[str, Any], raw_messages: List[Any], diag_walked: List[Any]) -> Dict[str, Any]:
        """The closest saved request and where this one first differs from it."""
        self.refresh_index()
        index = self.index
        if self.index_empty or index is None:
            return {F.MISS_ROLE: F.MISS_ROLE_NO_CACHE}
        hashes = entry[F.DIAG_MESSAGE_HASHES]
        candidates, matched = index.candidates(entry[F.DIAG_SETTINGS_HASH], hashes)
        if not candidates:
            return {F.MISS_ROLE: F.MISS_ROLE_SETTINGS, F.MISS_MATCHED_MESSAGES: 0}
        current = None
        if matched < len(hashes):
            current = self._scrubbed_message(diag_walked[matched], self._secret_reads(raw_messages, diag_walked))
        closest, saved = self._most_alike(candidates, matched, current)
        block: Dict[str, Any] = {
            F.MISS_CLOSEST_FINGERPRINT: closest.get(replay_cache.ENTRY_FINGERPRINT),
            F.MISS_MATCHED_MESSAGES: matched,
        }
        if matched >= len(hashes):
            block[F.MISS_ROLE] = F.MISS_ROLE_NONE
            return block
        roles = entry[F.ROLES]
        block[F.MISS_INDEX] = matched
        block[F.MISS_ROLE] = roles[matched] if matched < len(roles) else ""
        if current is not None:
            block.update(diff_snippets(saved, current))
        return block

    def _most_alike(
        self, candidates: List[Dict[str, Any]], index: int, current: Optional[str]
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        """Of saved entries sharing a prefix, the one whose message at `index` is most like `current`, and that message."""
        best: Tuple[float, Dict[str, Any], Optional[str]] = (UNRANKED, candidates[0], None)
        for candidate in candidates:
            hashes = candidate.get(replay_cache.ENTRY_DIAG_MESSAGE_HASHES) or []
            text = self.cache.load_message(hashes[index]) if index < len(hashes) else None
            score = replay_cache.similarity(text, current) if text is not None and current is not None else UNRANKED
            if score > best[0] or best[2] is None and text is not None:
                best = (score, candidate, text)
        return best[1], best[2]

    def log(self, entry: Dict[str, Any]) -> None:
        line = json.dumps(entry, sort_keys=True, separators=(",", ":"))
        with self._log_lock:
            self.out.write(line + "\n")
            self.out.flush()
            if self.segments is not None and not self._segments_closed:
                # The segment is a copy for the collector; failing to write it
                # never costs the stdout line or the worker.
                try:
                    if not self.segments.write(line):
                        self.metrics.add("log_file_dropped")
                except OSError:
                    self.metrics.add("log_file_errors")

    def job(self) -> Dict[str, str]:
        return {
            F.JOB_KIND: self.config.job_kind,
            F.JOB_PROJECT: self.config.job_project,
            F.JOB_BUILD: self.config.job_build,
            F.JOB_PR: self.config.job_pr,
        }

    def startup_line(self) -> Dict[str, Any]:
        return {
            F.EVENT: F.START_EVENT,
            F.SCHEMA: F.LOG_SCHEMA_VERSION,
            F.JOB: self.job(),
            F.NORMALIZER_VERSION: normalizer.NORMALIZER_VERSION,
            F.LITELLM_CONFIG_CHECKSUM: self.config.litellm_config_checksum,
            F.LITELLM_IMAGE: self.config.litellm_image,
            F.LITELLM_KEY: self.litellm_key.mode,
            F.LITELLM_KEY_FALLBACK: self.litellm_key.fallback,
            F.LITELLM_ANSWER_CONFIG: self.litellm_key.answer_config,
            F.LITELLM_IMAGE_TAG: self.litellm_key.image_tag,
            F.LITELLM_REDACTION: self.litellm_key.redaction,
            F.LITELLM_KEY_NEUTRAL: list(self.litellm_key.neutral),
            F.LITELLM_KEY_FILES: list(self.litellm_key.keyed_files),
            F.LITELLM_KEY_UNPINNED: list(self.litellm_key.unpinned),
            F.LITELLM_KEY_UNKNOWN_FILES: self.litellm_key.unknown_files,
            F.SCRUBBERS_LOADED: self.scrubber.available,
            F.SCRUBBERS_ERROR: self.scrubber.error,
            F.MODE: self.config.mode,
            F.LOG_FILE: self.segments is not None,
            F.LOG_FILE_ERROR: self.segments_error,
            F.LOG_SEGMENTS_RECOVERED: self.segments.recovered if self.segments is not None else 0,
            F.DATA_MAX_BYTES: self.config.data_max_bytes,
            F.SERVE_CASES: sorted(self.serve_cases),
        }

    def analyze(
        self, body: Dict[str, Any], received: float, upstream: Dict[str, Any], request_bytes: int = 0,
        served: Optional[Dict[str, Any]] = None, keyed: Optional[Keyed] = None,
    ) -> Dict[str, Any]:
        """The log line for one completed chat request; stores its scrubbed text as a side effect."""
        request_id = uuid.uuid4().hex
        entry: Dict[str, Any] = {
            F.EVENT: F.REQUEST_EVENT,
            F.SCHEMA: F.LOG_SCHEMA_VERSION,
            F.REQUEST_ID: request_id,
            F.TS: received,
            F.JOB: self.job(),
            F.MODEL: body.get(F.MODEL),
            F.STREAM: bool(body.get(F.STREAM)),
            F.NORMALIZER_VERSION: self.key_context.normalizer_version,
            F.LITELLM_CONFIG_CHECKSUM: self.key_context.litellm_config_checksum,
            F.LITELLM_IMAGE: self.key_context.litellm_image,
            F.STATUS: upstream["status"],
            F.LATENCY_MS: upstream["latency_ms"],
            F.CLIENT_DISCONNECTED: upstream["client_disconnected"],
            F.UPSTREAM_INCOMPLETE: upstream["upstream_incomplete"],
            F.OBSERVE_FAILED: upstream["observe_failed"],
            F.LITELLM_MODEL_GROUP: upstream["headers"].get(MODEL_GROUP_HEADER),
            F.LITELLM_ATTEMPTED_FALLBACKS: upstream["headers"].get(ATTEMPTED_FALLBACKS_HEADER),
            **self.served_fields(served),
            **self.eval_fields(upstream),
        }
        if served is None:
            entry[F.LITELLM_MODEL_NAME] = upstream["headers"].get(MODEL_NAME_HEADER)
            entry[F.LITELLM_ATTEMPTED_RETRIES] = attempted_retries(upstream["headers"])
            entry[F.LITELLM_COST_USD] = litellm_cost(upstream["usage"], upstream["headers"], bool(body.get(F.STREAM)))
        else:
            # The request never reached LiteLLM: no model behind it, no retries,
            # and no cost, whatever the recording's usage block says.
            entry[F.LITELLM_MODEL_NAME] = None
            entry[F.LITELLM_ATTEMPTED_RETRIES] = None
            entry[F.LITELLM_COST_USD] = None
        if served is not None:
            entry[F.SERVED_VIA] = upstream.get("served_via")
            entry[F.SERVED_KEY] = upstream.get("served_key")
            entry[F.SERVED_ALTERNATE] = upstream.get("served_alternate")
            entry[F.ALTERNATES] = upstream.get("alternates")
            entry[F.SERVED_WEIGHT] = upstream.get("served_weight")
            entry[F.ALTERNATES_WEIGHT] = upstream.get("alternates_weight")
            entry[F.SERVED_SEED] = upstream.get("served_seed")
        entry.update(usage_tokens(upstream["usage"]))
        if served is not None:
            # The recording's reasoning and cache writes, billed when it was recorded, not now.
            entry[F.REASONING_TOKENS] = None
            entry[F.CACHE_WRITE_TOKENS] = None
        entry[F.TOKENS_ESTIMATED] = entry[F.PROMPT_TOKENS] is None
        if entry[F.TOKENS_ESTIMATED]:
            entry[F.PROMPT_TOKENS] = request_bytes // BYTES_PER_TOKEN
        normalized, fingerprint = keyed or self.keyed(body, received)
        entry[F.FINGERPRINT] = fingerprint
        # What the key held in place of the checksum and image (None with the full key).
        entry[F.LITELLM_ANSWER_CONFIG] = self.key_context.litellm_answer_config
        entry[F.LITELLM_IMAGE_TAG] = self.key_context.litellm_image_tag
        entry[F.LITELLM_REDACTION] = self.key_context.litellm_redaction
        entry[F.SETTINGS_HASH] = normalizer.settings_hash(normalized, self.key_context)
        entry[F.ROLES] = normalized.roles()
        stored: Dict[str, Any] = {}
        if served is not None:
            # A served answer is the recording's, not a new one from the model,
            # so it is never a candidate to save and has no LiteLLM headers to
            # judge: nothing here makes it unstorable.
            entry[F.UNSTORABLE] = []
        else:
            stored = replay_cache.stored_answer(upstream["message"], normalized.mapping) if upstream["message"] else {}
            entry[F.FINISH_REASON] = upstream.get("finish_reason")
            entry[F.UNSTORABLE] = unstorable_reasons(
                body, upstream["status"], upstream["message"], upstream["headers"], normalized.mapping, self.scrubber,
                upstream_incomplete=upstream["upstream_incomplete"],
                client_disconnected=upstream["client_disconnected"],
                observe_failed=upstream["observe_failed"],
                observe_too_large=upstream["observe_too_large"],
                stored=stored,
                finish_reason=upstream.get("finish_reason"),
                stream_error=bool(upstream.get("stream_error")),
            )
        # The per-message and answer hashes are of the normalized, unscrubbed
        # content, as the fingerprint is: the scrubber blanks the rest of a
        # line after a secret, so hashes of scrubbed text would hide real
        # state. That makes this log as private as the stored text: a hash of
        # request content can be guessed against, so both go to the private,
        # eval-only bucket, never to Prow artifacts.
        entry[F.MESSAGE_HASHES] = normalized.message_hashes
        messages = body.get(request_store.MESSAGES_KEY)
        raw_messages = messages if isinstance(messages, list) else []
        diag_hashes, diag_walked = self.diagnosis.normalized(raw_messages, received)
        entry[F.DIAG_MESSAGE_HASHES] = diag_hashes
        entry[F.DIAG_SETTINGS_HASH] = self.diagnosis.settings_hash(body, self.key_context.as_dict(), received)
        if self.config.mode == F.MODE_RECORD:
            if upstream["message"]:
                entry[F.ANSWER_VARIANT] = list(normalizer.answer_variant(normalized, upstream["message"], self.key_context))
            digests, _ = self.diagnosis.first_seen_with_digests(raw_messages, received)
            prefix_seen = self.prefix_first_seen(body, digests, received)
            # Diagnostic only (schema.PRIOR_ANSWER): no reader depends on it.
            prior = list(self.history_variants(body, raw_messages, digests, prefix_seen, received, last_only=True))
            if prior:
                entry[F.PRIOR_ANSWER] = list(prior[0])
            # Before recording, which names the saved file by it; logged on every
            # line, saved or not, so the publisher can tie each run to the file.
            if stored:
                entry[F.STORED_ANSWER_HASH] = replay_cache.stored_hash(stored, upstream.get("finish_reason"))
            entry[F.RECORDED] = self.record(entry, upstream, normalized, stored, raw_messages, diag_walked, received)
        if self.config.mode == F.MODE_REPLAY and served is None:
            if self.serves_case(upstream.get(F.EVAL_RUN)):
                entry[F.MISS] = self.miss_block(entry, raw_messages, diag_walked, upstream.get("refused"))
            else:
                entry[F.MISS] = {F.MISS_ROLE: F.MISS_ROLE_CASE_NOT_SERVED}
        entry[F.ANSWER_HASH] = answer_hash(upstream["message"], normalized.mapping)
        skipped = self.store.store(request_id, fingerprint, body)
        entry[F.STORED] = skipped is None
        entry[F.STORE_SKIPPED] = skipped
        self.metrics.add("stored" if skipped is None else "store_skipped")
        if entry[F.PROMPT_TOKENS]:
            self.metrics.add("prompt_tokens", int(entry[F.PROMPT_TOKENS]))
        return entry


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    proxy: ShadowProxy  # set on the subclass make_server builds

    def log_message(self, *args: Any) -> None:  # the JSON lines are the log
        pass

    def _path(self) -> str:
        return self.path.split("?", 1)[0]

    def _read_body(self) -> bytes:
        """The request body; raises ValueError on a malformed length or chunk size."""
        if CHUNKED in (self.headers.get(TRANSFER_ENCODING_HEADER) or "").lower():
            data = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";", 1)[0].strip() or b"0", HEX_BASE)
                if size < 0:
                    raise ValueError("negative chunk size")
                if len(data) + size > MAX_REQUEST_BYTES:
                    raise RequestTooLarge()
                if size == 0:
                    while self.rfile.readline() not in (CRLF, b"\n", b""):
                        pass
                    return bytes(data)
                data.extend(self.rfile.read(size))
                self.rfile.readline()
        length = int(self.headers.get(CONTENT_LENGTH_HEADER) or 0)
        if length < 0:
            raise ValueError("negative Content-Length")
        if length > MAX_REQUEST_BYTES:
            raise RequestTooLarge()
        return self.rfile.read(length) if length else b""

    def _send_local(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header(CONTENT_TYPE_HEADER, content_type)
        self.send_header(CONTENT_LENGTH_HEADER, str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _local(self) -> bool:
        """Answer /metrics and the health check here; True when handled."""
        path = self._path()
        if path == METRICS_PATH:
            if self.command != GET_METHOD:
                self._send_local(HTTP_METHOD_NOT_ALLOWED, b"", METRICS_CONTENT_TYPE)
            else:
                self._send_local(HTTP_OK, self.proxy.metrics.render().encode(), METRICS_CONTENT_TYPE)
            return True
        if path == HEALTH_PATH:
            payload = json.dumps({"ok": True, "scrubbers_loaded": self.proxy.scrubber.available}).encode()
            self._send_local(HTTP_OK, payload, JSON_CONTENT_TYPE)
            return True
        return False

    def _handle(self) -> None:
        try:
            raw = self._read_body()
        except ValueError:
            # The rest of the stream cannot be framed, so the connection ends here.
            self.close_connection = True
            self._send_local(HTTP_BAD_REQUEST, b'{"error": "replay proxy: malformed request framing"}', JSON_CONTENT_TYPE)
            return
        except RequestTooLarge:
            # The body is left unread, so the connection ends here too.
            self.close_connection = True
            self._send_local(HTTP_PAYLOAD_TOO_LARGE, b'{"error": "replay proxy: request too large"}', JSON_CONTENT_TYPE)
            return
        if self._local():
            return
        self.proxy.metrics.add("requests")
        body = None
        if self.command == POST_METHOD and self._path() == COMPLETIONS_PATH:
            try:
                parsed = json.loads(raw)
                body = parsed if isinstance(parsed, dict) else None
            except (ValueError, RecursionError):
                body = None
        received = time.time()
        refused = None
        keyed = None
        if body is not None and self.proxy.config.mode == F.MODE_REPLAY:
            # Read here: _forward drops the tag headers before going upstream.
            tags = self._eval_tags()
            try:
                keyed = self.proxy.keyed(body, received)
                hit, refused = self.proxy.lookup(body, received, keyed, tags[F.EVAL_RUN])
            except Exception:  # a cache that cannot be read is a miss, never a failed request
                self.proxy.metrics.add("analysis_errors")
                hit = None
            if hit is not None:
                self.proxy.metrics.add("completions")
                self.proxy.metrics.add("served")
                answer, saved, fingerprint, via, alternate, alternates, weight, total, seed_source = hit
                upstream = self._serve(body, answer, saved, fingerprint)
                upstream["served_via"] = via
                upstream["served_key"] = fingerprint
                upstream["served_alternate"] = alternate
                upstream["alternates"] = alternates
                upstream["served_weight"] = weight
                upstream["alternates_weight"] = total
                upstream["served_seed"] = seed_source
                upstream.update(self._eval_tags())
                self.proxy.submit(body, received, upstream, len(raw), served=saved, keyed=keyed)
                return
        upstream = self._forward(raw, observe=body is not None, streaming=bool(body and body.get("stream")))
        if body is None:
            return
        upstream["refused"] = refused
        upstream.update(self._eval_tags())
        self.proxy.metrics.add("completions")
        self.proxy.submit(body, received, upstream, len(raw), keyed=keyed)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle

    def _eval_tags(self) -> Dict[str, Optional[str]]:
        """The request's eval run tag headers, each None when absent or malformed."""

        def read(name: str, pattern: "re.Pattern[str]") -> Optional[str]:
            value = (self.headers.get(name) or "").strip()
            return value if pattern.fullmatch(value) else None

        return {F.EVAL_RUN: read(EVAL_RUN_HEADER, EVAL_RUN_RE), F.EVAL_AGENT: read(EVAL_AGENT_HEADER, EVAL_AGENT_RE)}

    def _forward(self, raw: bytes, observe: bool, streaming: bool) -> Dict[str, Any]:
        """Send the request upstream and copy the response back byte for byte."""
        config = self.proxy.config
        headers = {k: v for k, v in self.headers.items() if k.lower() not in DROPPED_REQUEST_HEADERS}
        headers[HOST_HEADER] = f"{config.upstream_host}:{config.upstream_port}"
        result: Dict[str, Any] = {"status": HTTP_BAD_GATEWAY, "headers": {}, "usage": None, "message": {},
                                  "latency_ms": None, "client_disconnected": False, "upstream_incomplete": False,
                                  "observe_failed": False, "observe_too_large": False}
        started = time.monotonic()
        conn = http.client.HTTPConnection(config.upstream_host, config.upstream_port,
                                          timeout=config.upstream_timeout_seconds)
        try:
            conn.request(self.command, self.path, body=raw if raw or self.command in BODY_METHODS else None,
                         headers=headers)
            resp = conn.getresponse()
        except UPSTREAM_ERRORS as exc:
            conn.close()
            self.proxy.metrics.add("upstream_errors")
            message = json.dumps({"error": f"replay proxy: upstream unreachable: {type(exc).__name__}"}).encode()
            try:
                self._send_local(HTTP_BAD_GATEWAY, message, JSON_CONTENT_TYPE)
            except OSError:
                result["client_disconnected"] = True
            return result
        result["status"] = resp.status
        result["headers"] = {k.lower(): v for k, v in resp.getheaders()}
        observer = ResponseObserver(streaming and resp.status == HTTP_OK) if observe else None
        length = resp.getheader(CONTENT_LENGTH_HEADER)
        has_body = (
            self.command != HEAD_METHOD
            and resp.status not in HTTP_BODYLESS
            and not HTTP_INFORMATIONAL_MIN <= resp.status < HTTP_INFORMATIONAL_END
        )
        chunked = has_body and length is None
        try:
            if not self._send_upstream_headers(resp, chunked, length):
                result["client_disconnected"] = True
                return result
            while has_body:
                try:
                    data = resp.read1(READ_CHUNK_BYTES)
                except UPSTREAM_ERRORS:
                    # The upstream stalled past the timeout, reset, or closed a
                    # chunked stream early. The client's response is left
                    # unterminated so it cannot read as complete.
                    result["upstream_incomplete"] = True
                    self.proxy.metrics.add("upstream_errors")
                    self.close_connection = True
                    break
                if not data:
                    if not chunked and length is not None and resp.length:
                        # The upstream closed before the Content-Length it
                        # promised. Closing the client's connection is what
                        # tells it the body is short; otherwise it waits.
                        result["upstream_incomplete"] = True
                        self.proxy.metrics.add("upstream_errors")
                        self.close_connection = True
                    break
                if observer is not None:
                    observer = self._observe(observer, result, data)
                if not self._send_client(chunked, data):
                    result["client_disconnected"] = True
                    break
            if chunked and not result["upstream_incomplete"] and not result["client_disconnected"]:
                if not self._send_client(chunked, b""):
                    result["client_disconnected"] = True
        finally:
            # Closed rather than drained when the client has gone: nobody reads
            # the rest, and the model may still be generating it.
            conn.close()
        result["latency_ms"] = int((time.monotonic() - started) * MS_PER_SECOND)
        cut_short = result["upstream_incomplete"] or result["client_disconnected"]
        if observer is not None and resp.status == HTTP_OK and not cut_short:
            # A cut-short response is not parsed to its end: its last event is partial.
            observer = self._observe(observer, result, None)
        if observer is not None and resp.status == HTTP_OK and not cut_short:
            result["usage"] = observer.usage if isinstance(observer.usage, dict) else None
            result["message"] = observer.message if isinstance(observer.message, dict) else {}
            result["finish_reason"] = observer.finish_reason
            result["stream_error"] = observer.stream_error
        return result

    def _serve(self, body: Dict[str, Any], answer: Dict[str, Any], entry: Dict[str, Any], fingerprint: str) -> Dict[str, Any]:
        """Replay mode: answer from the cache, streamed or not as the request asked. The model is not called."""
        started = time.monotonic()
        model = str(body.get(F.MODEL) or "")
        result: Dict[str, Any] = {"status": HTTP_OK, "headers": {}, "usage": entry.get(replay_cache.ENTRY_USAGE),
                                  "message": answer, "finish_reason": entry.get(replay_cache.ENTRY_FINISH_REASON),
                                  "latency_ms": None, "client_disconnected": False, "upstream_incomplete": False,
                                  "observe_failed": False, "observe_too_large": False}
        try:
            self.send_response(HTTP_OK)
            self.send_header(SERVED_HEADER, SERVED_HEADER_VALUE)
            if body.get(F.STREAM):
                self.send_header(CONTENT_TYPE_HEADER, EVENT_STREAM_CONTENT_TYPE)
                self.send_header(TRANSFER_ENCODING_HEADER, CHUNKED)
                self.end_headers()
                for event in replay_cache.stream_events(answer, entry, model, fingerprint) + [b""]:
                    if not self._send_client(True, event):
                        result["client_disconnected"] = True
                        break
            else:
                payload = replay_cache.completion_body(answer, entry, model, fingerprint)
                self.send_header(CONTENT_TYPE_HEADER, JSON_CONTENT_TYPE)
                self.send_header(CONTENT_LENGTH_HEADER, str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
        except OSError:
            self.close_connection = True
            result["client_disconnected"] = True
        result["latency_ms"] = int((time.monotonic() - started) * MS_PER_SECOND)
        return result

    def _observe(self, observer: "ResponseObserver", result: Dict[str, Any], data: Optional[bytes]):
        """Feed (or, with None, finish) the observer; on any failure stop observing, never the stream."""
        try:
            if data is None:
                observer.finish()
            else:
                observer.feed(data)
            return observer
        except ObserveTooLarge:
            result["observe_failed"] = True
            result["observe_too_large"] = True
            return None
        except Exception:  # an unusual chunk costs the line its usage and answer, not the client its bytes
            result["observe_failed"] = True
            self.proxy.metrics.add("analysis_errors")
            return None

    def _send_upstream_headers(self, resp: http.client.HTTPResponse, chunked: bool, length: Optional[str]) -> bool:
        """Copy the upstream status and headers to the client; False when the client has gone."""
        try:
            self.send_response_only(resp.status, resp.reason)
            for key, value in resp.getheaders():
                if key.lower() not in DROPPED_RESPONSE_HEADERS:
                    self.send_header(key, value)
            if chunked:
                self.send_header(TRANSFER_ENCODING_HEADER, CHUNKED)
            elif length is not None:
                self.send_header(CONTENT_LENGTH_HEADER, length)
            self.end_headers()
            return True
        except OSError:
            self.close_connection = True
            return False

    def _send_client(self, chunked: bool, data: bytes) -> bool:
        """Write body bytes to the client (an empty chunk ends a chunked body); False when it has gone."""
        try:
            if chunked:
                self.wfile.write(f"{len(data):x}".encode() + CRLF + data + CRLF)
            else:
                self.wfile.write(data)
            self.wfile.flush()
            return True
        except OSError:
            self.close_connection = True
            return False


def make_server(config: Config, host: str = DEFAULT_BIND_HOST, out=None) -> ThreadingHTTPServer:
    proxy = ShadowProxy(config, out=out)
    handler = type("BoundHandler", (Handler,), {"proxy": proxy})
    server = ThreadingHTTPServer((host, config.listen_port), handler)
    server.daemon_threads = True
    server.proxy = proxy  # type: ignore[attr-defined]
    return server


def main() -> None:
    """Serve until TERM or INT, then log what is queued and close the open segment.

    The handlers go in before anything else, so a TERM at any point after the
    first line ends in the same orderly close: a segment left `.open` when the
    pod goes is lost with its emptyDir.
    """
    state: Dict[str, Any] = {"server": None, "stopping": False}

    def on_signal(_signum: int, _frame: Any) -> None:
        state["stopping"] = True
        server = state["server"]
        if server is not None:
            # shutdown() waits for serve_forever to return, which runs on this
            # thread, so it is called from another one.
            threading.Thread(target=server.shutdown, name="replay-shadow-shutdown", daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    config = Config.from_env(dict(os.environ))
    try:
        server = make_server(config)
    except ValueError as exc:
        print(f"replay proxy: {exc}", file=sys.stderr)
        sys.exit(EXIT_BAD_CONFIG)
    state["server"] = server
    proxy = server.proxy  # type: ignore[attr-defined]
    try:
        proxy.log(proxy.startup_line())
        if not state["stopping"]:
            server.serve_forever()
    finally:
        server.server_close()
        proxy.close(SHUTDOWN_CLOSE_SECONDS)


if __name__ == "__main__":
    main()
