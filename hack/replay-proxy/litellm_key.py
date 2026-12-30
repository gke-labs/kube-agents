"""The part of LiteLLM's setup that can change an answer, as the replay key holds it.

The key used to hold LiteLLM's whole config checksum and its image reference
(normalizer.KeyContext), so any LiteLLM change, a logging callback included,
made every recorded answer miss. With REPLAY_LITELLM_KEY=answer (the default)
it holds what this module derives instead, from the litellm-config ConfigMap
the chart mounts into the proxy pod (REPLAY_LITELLM_CONFIG_DIR):

- the answer config: a hash of config.yaml with the neutral settings removed
  (NEUTRAL_CONFIG_PATHS, NEUTRAL_CALLBACKS) and of every other ConfigMap file
  but the pinned neutral ones (NEUTRAL_FILE_SHA256) and the guarded ones
  (GUARDED_FILES); the redaction files are
  left out of it only while the hook is on, when the redaction component
  holds them;
- the image without its digest when its tag names a release, so the LiteLLM
  version stays keyed; the whole reference otherwise (image_without_digest);
- the redaction component: `none` when the redaction hook is off, and
  otherwise a hash of the hook, redactor.py, redaction.yaml and the hook's
  place among the callbacks, for every request alike.

Deny by default: a file, a config.yaml setting or a callback is keyed unless
it is named neutral here, and a neutral file is neutral only while its bytes
are the ones it was classified as. A new hook, parameter or setting changes the
key until someone classifies it.

One exception, by design: a GUARDED_FILES file is left out of the answer config
whatever its bytes, so editing it moves no key. Tests stand in for the pin
(tests/test_litellm_call_log.py ObserveOnlyGuardTest): the registered logger
overrides only an allowlist of observe-only hooks; every hook, run on
LiteLLM-shaped requests, answers and stream chunks, leaves them as they were and
yields the same chunks in order; and the module writes into no argument it is
handed and changes nothing in a module it imports.
tests/test_litellm_replay_key.py fails if a keyed file imports a guarded one.
These catch the edits likely to slip into a logger, not every way Python can
reach the proxy, so a reviewer of a guarded file reads it as a key change
anyway. Its callback's name and place among config.yaml's callbacks stay keyed,
so wiring it in, out or elsewhere still moves the key. Anything this module cannot read with
certainty (a YAML construct it does not follow, an anchor, alias, merge key or
tag anywhere, a duplicate key, a missing directory, files that are not the ones the LiteLLM pods' checksum describes)
falls back to the full key, and REPLAY_LITELLM_KEY=full selects that key
outright. tests/test_litellm_replay_key.py renders the chart and fails on any
file, setting or callback this module has not classified.

Nothing here logs or returns ConfigMap content: only hashes, counts and the
classification names declared below. The config may name the environment
variables credentials come from.

LITELLM_KEY_VERSION is a hash of this file, part of every answer config, so a
change to a rule here changes every key it produces, as NORMALIZER_VERSION does
for the normalizer. The pins in NEUTRAL_FILE_SHA256 are in this file too, so
updating one moves every key and empties the cache, as editing the pinned file
would have before this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

# REPLAY_LITELLM_KEY: `answer` keys on what this module derives, `full` on the
# whole config checksum and image, as before it existed.
KEY_MODE_ANSWER = "answer"
KEY_MODE_FULL = "full"
KEY_MODES = (KEY_MODE_ANSWER, KEY_MODE_FULL)
DEFAULT_KEY_MODE = KEY_MODE_ANSWER

VERSION_HEX_CHARS = 16
LITELLM_KEY_VERSION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:VERSION_HEX_CHARS]
FILE_ENCODING = "utf-8"
# A ConfigMap volume's own entries (`..data`, `..<timestamp>`); Kubernetes
# refuses a key that starts this way, so no key is skipped.
CONFIGMAP_INTERNAL_PREFIX = ".."

# An image reference: `<repository>[:<tag>][@sha256:<digest>]`, the
# repository possibly starting with a registry host and port.
IMAGE_DIGEST_SEPARATOR = "@"
IMAGE_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
IMAGE_PATH_SEPARATOR = "/"
IMAGE_TAG_SEPARATOR = ":"
# A tag the digest may be dropped for: a whole release version, optionally
# `-stable` (`1.2`, `v1.108.18`, `v1.108.18-stable`), assumed never to move.
# Any other tag keeps the digest in the key: those that move by design
# (`latest`, `main`, `main-*`, `nightly*`) and pre-releases (`-nightly`, `.rc.N`,
# `-dev`) among them.
RELEASE_TAG_RE = re.compile(r"v?\d+\.\d+(?:\.\d+)?(?:-stable)?")

CONFIG_FILE = "config.yaml"
REDACTION_HOOK_FILE = "litellm_redaction_callback.py"
REDACTOR_FILE = "redactor.py"
REDACTION_CONFIG_FILE = "redaction.yaml"
REDACTION_FILES = (REDACTION_HOOK_FILE, REDACTOR_FILE, REDACTION_CONFIG_FILE)
CALLER_AUTH_FILE = "litellm_caller_auth.py"
TRACE_LOGGER_FILE = "llm_trace_logger.py"
TRACE_REDACTION_CONFIG_FILE = "trace-redaction.yaml"
CALL_LOG_FILE = "litellm_call_log_callback.py"
# ConfigMap files that cannot change what the model is asked or answers, each
# neutral only while its sha256 is the one it was classified at; any other
# bytes are keyed. tests/test_litellm_replay_key.py fails when the chart's copy
# drifts: re-classify the file before updating its pin. An updated pin moves
# LITELLM_KEY_VERSION, and with it every key: the whole cache misses once.
NEUTRAL_FILE_SHA256 = {
    # general_settings.custom_auth: decides who may call, and never edits a request.
    CALLER_AUTH_FILE: "6094459a4efb570a534589d319caca106724a892d0755076f9a5c21bf4fa63d4",
    # A success/failure logger: writes a trace file after the call.
    TRACE_LOGGER_FILE: "64356c1649191f0ff51307c01b4362b3c60fd25fd6a20d3673e09a2e00468872",
}
NEUTRAL_FILES = tuple(NEUTRAL_FILE_SHA256)
# ConfigMap files left out of the answer config whatever their bytes: a
# departure from deny-by-default, so that editing an observe-only logger does
# not empty the cache. Each one's behaviour is pinned by tests instead of its
# bytes (see the module docstring); a file joins this tuple only with such guards.
GUARDED_FILES = (
    # Logs call IDs and timings; overrides only log_pre_api_call,
    # async_log_success_event, async_log_failure_event and
    # async_post_call_streaming_iterator_hook, which yields each chunk as it came.
    CALL_LOG_FILE,
)
# ConfigMap files known to be keyed, named only so the startup line can tell
# them from a file this module has never seen (also keyed). The hooks edit the
# request: thinking-replay drops Gemini thinking blocks, cache-control-strip
# drops cache markers, the OAuth2 hook sets the upstream credential and the
# session-affinity hook adds a Vertex session_id. The trace logger's rule file
# is data, keyed since it is not pinned; the redaction files are keyed too
# (REDACTION_FILES), through the redaction component while the hook is on.
KEYED_FILES = (
    CONFIG_FILE,
    TRACE_REDACTION_CONFIG_FILE,
    "litellm_thinking_replay_callback.py",
    "litellm_cache_control_strip_callback.py",
    "litellm_oauth2_callback.py",
    "litellm_session_affinity_callback.py",
    "litellm_vertex_discovery.py",
)
# The files charts/kube-agents/templates/litellm.yaml lists in $checksumInput,
# in its order, one line each: the file's name, a space, the sha256 of its
# source and a newline, so no byte can move from one file to the next unseen.
# Its sha256 is the LiteLLM pods' checksum/config and
# REPLAY_LITELLM_CONFIG_CHECKSUM. An absent file is the empty string there.
# The YAML files are rendered without a trailing newline and the ConfigMap's
# block scalar adds one; the Python sources end in one.
CHECKSUM_ORDER = (
    CONFIG_FILE,
    "litellm_thinking_replay_callback.py",
    "litellm_cache_control_strip_callback.py",
    CALL_LOG_FILE,
    CALLER_AUTH_FILE,
    REDACTION_CONFIG_FILE,
    TRACE_REDACTION_CONFIG_FILE,
    REDACTOR_FILE,
    REDACTION_HOOK_FILE,
    "litellm_oauth2_callback.py",
    TRACE_LOGGER_FILE,
    "litellm_session_affinity_callback.py",
    "litellm_vertex_discovery.py",
)
RENDERED_YAML_SUFFIX = ".yaml"
CHECKSUM_LINE_FORMAT = "{name} {digest}\n"
BLOCK_SCALAR_NEWLINE = b"\n"
# config.yaml settings that cannot change an answer, each a path of mapping
# keys; a setting under one (a subtree) goes with it.
NEUTRAL_CONFIG_PATHS = (
    # The gateway's own key, read from the environment: who may call.
    ("general_settings", "master_key"),
    # The caller-auth hook's name (NEUTRAL_CONFIG_VALUES).
    ("general_settings", "custom_auth"),
    # Whether /metrics needs a key.
    ("litellm_settings", "require_auth_for_metrics_endpoint"),
)
# Not neutral, though each only decides whether or where a call goes: the
# router's fallbacks, timeout, retries and budget. A stream LiteLLM cuts off can
# still reach the client, and what LiteLLM stitches after a mid-stream fallback
# is not ruled out, so they stay keyed.

# A neutral setting that is neutral only with this value, written as is: any
# other custom_auth names a hook nobody classified, and is keyed.
NEUTRAL_CONFIG_VALUES = {
    ("general_settings", "custom_auth"): "litellm_caller_auth.caller_auth",
}
CALLBACKS_PATH = ("litellm_settings", "callbacks")
# Callbacks that only observe: metrics, traces and the trace file.
NEUTRAL_CALLBACKS = ("prometheus", "otel", "llm_trace_logger.proxy_handler_instance")
# A neutral setting or callback that names a file is neutral only while that
# file is at its pin (NEUTRAL_FILE_SHA256): wiring in an edited hook, or one
# that is missing, is keyed like any other line.
NEUTRAL_NAMES_FILE = {
    ("general_settings", "custom_auth"): CALLER_AUTH_FILE,
    "llm_trace_logger.proxy_handler_instance": TRACE_LOGGER_FILE,
}
REDACTION_CALLBACK = "litellm_redaction_callback.proxy_handler_instance"

# config.yaml is read line by line, as a restricted YAML: block mappings and
# sequences, one line per scalar or flow collection. A key is a plain word.
CONFIG_KEY_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.\-/]*):(?:[ ]+(.*))?$")
SEQUENCE_ITEM = "-"
SEQUENCE_ITEM_PREFIX = "- "
COMMENT_CHAR = "#"
SINGLE_QUOTE = "'"
DOUBLE_QUOTE = '"'
ESCAPE_CHAR = "\\"
FLOW_OPEN = "[{"
FLOW_CLOSE = "]}"
FLOW_SEQUENCE_OPEN = "["
FLOW_SEQUENCE_CLOSE = "]"
FLOW_SEPARATOR = ","
# Where a quoted scalar or a flow collection may open; a quote, `[` or `{`
# anywhere else belongs to a plain scalar, and the reader refuses it rather
# than guess. A scalar starts:
# - at the start of the line, after any `- ` sequence items (each dash alone,
#   then at least one space): SEQUENCE_PREFIX_RE;
# - right after a plain `KEY:` and at least one space, the key itself at such a
#   start: SCALAR_KEY_RE;
# - inside a flow collection that itself opened at a scalar start, after `[`,
#   `{` or `,` (spaces allowed), or after `:` and at least one space.
SEQUENCE_PREFIX_RE = re.compile(r"(?:-[ ]+)*")
SCALAR_KEY_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]*:[ ]+")
FLOW_ENTRY_AFTER = ("[", "{", ",")
FLOW_VALUE_AFTER = ":"
# A value that is only a block scalar indicator (`|`, `>-`, `|2+` ...): the
# lines under it are text, whatever they look like.
BLOCK_INDICATOR_RE = re.compile(r"[|>][-+0-9]*")
SPACE = " "
# An anchor, an alias or a tag, and a merge key: any of them lets one
# setting's value stand in another. The characters are refused anywhere in the
# file, inside quotes and comments too: a reader that decides where a quoted
# scalar starts can be fooled into skipping a real one.
NODE_PROPERTY_RE = re.compile(r"[&*!]|<<")
# What starts a line this reader refuses: a document marker, a directive, a
# complex key.
REFUSED_LINE_PREFIXES = ("---", "...", "%", "? ")
TAB = "\t"
# Every C0 and C1 control but `\n`, DEL, the Unicode line and paragraph
# separators and a byte-order mark. `\r`, `\x85`, U+2028 and U+2029 are line
# breaks to PyYAML, which this reader splits on `\n` alone.
REFUSED_CHARS_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029\ufeff]")
# A callback name written plain, and the labels a path step takes when it is
# not a mapping key (a sequence item, a line this reader does not parse).
PLAIN_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
SEQUENCE_STEP = "[]"
OPAQUE_STEP = "?"
CONFIG_LINE_SEPARATOR = "\n"

# Why the answer key fell back to the full key (the startup line's
# litellm_key_fallback). Names only, never content.
FALLBACK_MODE_FULL = "mode_full"
FALLBACK_NO_CONFIG_DIR = "config_dir_unset"
FALLBACK_UNREADABLE = "config_dir_unreadable"
FALLBACK_NO_CHECKSUM = "config_checksum_unset"
FALLBACK_CHECKSUM_MISMATCH = "config_checksum_mismatch"
FALLBACK_NO_CONFIG = "config_yaml_missing"
FALLBACK_CONFIG_UNPARSED = "config_yaml_unparsed"
FALLBACK_REDACTION_FILES_MISSING = "redaction_files_missing"
FALLBACK_NO_IMAGE = "litellm_image_unset"

# The redaction component when the hook is off: the model sees each request as sent.
REDACTION_NONE = "none"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stable_hash(value: Any) -> str:
    return sha256_hex(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode(FILE_ENCODING))


def image_without_digest(image: str) -> str:
    """The image reference without `@sha256:<digest>`, when a tag is left to key on.

    A reference with no digest is returned as it is, and so is one that names
    a digest and no tag (`repo@sha256:...`): stripping that would key on the
    repository alone, so any LiteLLM version would match any other. A tag that
    is not a release (`latest`, `main`, `main-*`, `nightly*`, anything not
    starting `v?<major>.<minor>`) can move to other code, so its digest stays.
    """
    name, separator, digest = image.partition(IMAGE_DIGEST_SEPARATOR)
    if not separator or not IMAGE_DIGEST_RE.fullmatch(digest):
        return image
    last = name.rsplit(IMAGE_PATH_SEPARATOR, 1)[-1]
    repository, colon, tag = last.partition(IMAGE_TAG_SEPARATOR)
    if not colon or not tag or not repository:
        return image
    if not RELEASE_TAG_RE.fullmatch(tag):
        return image
    return name


def chart_checksum(files: Dict[str, bytes]) -> Optional[str]:
    """sha256 of $checksumInput rebuilt from the ConfigMap's files; None if a YAML file lacks its block newline."""
    lines = []
    for name in CHECKSUM_ORDER:
        data = files.get(name, b"")
        if data and name.endswith(RENDERED_YAML_SUFFIX):
            if not data.endswith(BLOCK_SCALAR_NEWLINE):
                return None
            data = data[:-len(BLOCK_SCALAR_NEWLINE)]
        lines.append(CHECKSUM_LINE_FORMAT.format(name=name, digest=sha256_hex(data)))
    return sha256_hex("".join(lines).encode(FILE_ENCODING))


class Unparsed(ValueError):
    """config.yaml holds something the line reader does not follow; the key falls back to full."""


def _scalar_starts(text: str) -> FrozenSet[int]:
    """Where a scalar starts on a line outside flow collections (SEQUENCE_PREFIX_RE, SCALAR_KEY_RE)."""
    start = SEQUENCE_PREFIX_RE.match(text).end()
    key = SCALAR_KEY_RE.match(text, start)
    return frozenset((start, key.end()) if key else (start,))


def _flow_scalar_start(text: str, index: int) -> bool:
    """Inside a flow collection, whether a scalar starts at `index` (FLOW_ENTRY_AFTER, FLOW_VALUE_AFTER)."""
    before = text[:index]
    trimmed = before.rstrip(SPACE)
    if trimmed.endswith(FLOW_ENTRY_AFTER):
        return True
    return trimmed.endswith(FLOW_VALUE_AFTER) and len(before) > len(trimmed)


def _names_a_pinned_file(name: Any, pinned: FrozenSet[str]) -> bool:
    """Whether a neutral setting or callback names no file, or one at its pin."""
    named = NEUTRAL_NAMES_FILE.get(name)
    return named is None or named in pinned


def _code(text: str) -> str:
    """The line without its comment; raise Unparsed if a quote or a flow collection does not close on it.

    Also raises for a quote, `[` or `{` anywhere a scalar does not start
    (SEQUENCE_PREFIX_RE, SCALAR_KEY_RE, _flow_scalar_start).
    """
    starts = _scalar_starts(text)
    quote = None
    depth = 0
    index = 0
    end = len(text)
    while index < len(text):
        char = text[index]
        if quote == SINGLE_QUOTE:
            if char == SINGLE_QUOTE:
                if text[index + 1:index + 2] == SINGLE_QUOTE:
                    index += 2
                    continue
                quote = None
        elif quote == DOUBLE_QUOTE:
            if char == ESCAPE_CHAR:
                index += 2
                continue
            if char == DOUBLE_QUOTE:
                quote = None
        elif char in (SINGLE_QUOTE, DOUBLE_QUOTE):
            if not (index in starts if not depth else _flow_scalar_start(text, index)):
                raise Unparsed("quote inside a plain scalar")
            quote = char
        elif char == COMMENT_CHAR and (index == 0 or text[index - 1] == " "):
            end = index
            break
        elif char in FLOW_OPEN:
            if not (index in starts if not depth else _flow_scalar_start(text, index)):
                raise Unparsed("flow collection inside a plain scalar")
            depth += 1
        elif char in FLOW_CLOSE:
            depth -= 1
            if depth < 0:
                raise Unparsed("flow close")
        index += 1
    if quote is not None or depth:
        raise Unparsed("unclosed")
    # Spaces only: YAML keeps a no-break space in a plain scalar.
    return text[:end].rstrip(SPACE)


def _flow_names(value: str) -> List[str]:
    """The names in a one-line flow sequence of plain or quoted words; raise Unparsed for anything else."""
    if not (value.startswith(FLOW_SEQUENCE_OPEN) and value.endswith(FLOW_SEQUENCE_CLOSE)):
        raise Unparsed("callbacks")
    inner = value[1:-1].strip(SPACE)
    if not inner:
        return []
    names = []
    for item in inner.split(FLOW_SEPARATOR):
        item = item.strip(SPACE)
        if len(item) >= 2 and item[0] == item[-1] and item[0] in (SINGLE_QUOTE, DOUBLE_QUOTE):
            item = item[1:-1]
        if not PLAIN_NAME_RE.fullmatch(item):
            raise Unparsed("callback name")
        names.append(item)
    return names


@dataclass
class _Frame:
    indent: int
    step: str
    # A mapping key with no value on its line, or a sequence item: what is
    # indented under it is its content. Otherwise more-indented lines continue
    # its scalar.
    open: bool
    children: set = field(default_factory=set)
    neutral: bool = False


@dataclass(frozen=True)
class AnswerConfigYaml:
    """config.yaml as the key holds it: the neutral settings out, the callbacks kept in order."""

    text: str
    callbacks: Tuple[str, ...]
    # Where the redaction callback sat among the kept callbacks, or None.
    redaction_position: Optional[int]
    neutral: Tuple[str, ...]


def answer_config_yaml(text: str, pinned: FrozenSet[str]) -> AnswerConfigYaml:
    """config.yaml with every NEUTRAL_CONFIG_PATHS setting and NEUTRAL_CALLBACKS entry removed.

    `pinned` holds the neutral files present at their pins: a setting or
    callback that names one of NEUTRAL_NAMES_FILE is neutral only while its
    file is in it.

    Every other line is kept as written, so any edit outside the neutral
    settings changes the result. Raises Unparsed for anything the reader does
    not follow with certainty: a line break other than `\n` or any other
    control character (a tab included), any `&`, `*`, `!` or `<<` (an
    anchor, alias, tag or merge key, refused inside quotes too), a
    duplicate key, a document marker, a quote or bracket left open at the end
    of a line, callbacks not written as one flow sequence of names, or a line
    continuing a neutral setting's value, a quote anywhere but where a scalar
    starts, and a top-level or neutral key whose value is a block indicator.
    """
    if NODE_PROPERTY_RE.search(text):
        raise Unparsed("anchor, alias, tag or merge key")
    if REFUSED_CHARS_RE.search(text):
        # PyYAML also breaks lines at these, so a line split here would hide
        # a setting behind a neutral one.
        raise Unparsed("line break or control character")
    kept: List[str] = []
    stack: List[_Frame] = []
    root_children: set = set()
    callbacks: Optional[List[str]] = None
    redaction_position: Optional[int] = None
    neutral_found: List[str] = []
    for line in text.split(CONFIG_LINE_SEPARATOR):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stripped.startswith(TAB):
            raise Unparsed("tab")
        code = _code(stripped)
        if not code:
            if not any(frame.neutral for frame in stack) or not stripped:
                kept.append(line)
            continue
        if code.startswith(REFUSED_LINE_PREFIXES) or TAB in code:
            raise Unparsed("construct")
        sequence = code == SEQUENCE_ITEM or code.startswith(SEQUENCE_ITEM_PREFIX)
        while stack:
            top = stack[-1]
            if top.indent > indent:
                stack.pop()
            elif top.indent == indent and not (sequence and top.open and top.step != SEQUENCE_STEP):
                stack.pop()
            else:
                break
        if stack and not stack[-1].open:
            # A continuation of the scalar above: never a setting of its own.
            if any(frame.neutral for frame in stack):
                raise Unparsed("neutral continuation")
            kept.append(line)
            continue
        if not stack and indent:
            raise Unparsed("root indent")
        in_neutral = any(frame.neutral for frame in stack)
        path = tuple(frame.step for frame in stack)
        siblings = stack[-1].children if stack else root_children
        if sequence:
            stack.append(_Frame(indent, SEQUENCE_STEP, True, neutral=in_neutral))
            inner = code[len(SEQUENCE_ITEM):].lstrip(" ")
            if inner:
                inner_indent = indent + len(code) - len(inner)
                match = CONFIG_KEY_RE.match(inner)
                if match:
                    stack[-1].children.add(match.group(1))
                    stack.append(_Frame(inner_indent, match.group(1), not match.group(2), neutral=in_neutral))
                else:
                    stack.append(_Frame(inner_indent, OPAQUE_STEP, False, neutral=in_neutral))
            if not in_neutral:
                kept.append(line)
            continue
        if BLOCK_INDICATOR_RE.fullmatch(code):
            raise Unparsed("block scalar")
        match = CONFIG_KEY_RE.match(code)
        if not match:
            stack.append(_Frame(indent, OPAQUE_STEP, False, neutral=in_neutral))
            if not in_neutral:
                kept.append(line)
            continue
        key, value = match.group(1), match.group(2) or ""
        if key in siblings:
            raise Unparsed("duplicate key")
        siblings.add(key)
        full_path = path + (key,)
        if BLOCK_INDICATOR_RE.fullmatch(value) and (len(full_path) == 1 or full_path in NEUTRAL_CONFIG_PATHS):
            raise Unparsed("block scalar")
        neutral = in_neutral or (full_path in NEUTRAL_CONFIG_PATHS
                                 and NEUTRAL_CONFIG_VALUES.get(full_path, value) == value
                                 and _names_a_pinned_file(full_path, pinned))
        stack.append(_Frame(indent, key, not value, neutral=neutral))
        if neutral:
            if not in_neutral:
                neutral_found.append(".".join(full_path))
            continue
        if full_path == CALLBACKS_PATH:
            names = _flow_names(value)
            if names.count(REDACTION_CALLBACK) > 1:
                raise Unparsed("redaction callback twice")
            callbacks = []
            for name in names:
                if name in NEUTRAL_CALLBACKS and _names_a_pinned_file(name, pinned):
                    neutral_found.append(".".join(CALLBACKS_PATH) + ":" + name)
                elif name == REDACTION_CALLBACK:
                    redaction_position = len(callbacks)
                else:
                    callbacks.append(name)
            # A flow sequence closes on its line (_code), so nothing continues it;
            # a block sequence under callbacks is refused (_flow_names).
            stack[-1].open = False
            kept.append(" " * indent + key + ": " + json.dumps(callbacks))
            continue
        kept.append(line)
    return AnswerConfigYaml(
        CONFIG_LINE_SEPARATOR.join(kept), tuple(callbacks or ()), redaction_position, tuple(sorted(neutral_found)),
    )


@dataclass
class LitellmKey:
    """What KeyContext holds of LiteLLM, and what the startup line says about how it was chosen."""

    mode: str
    fallback: Optional[str] = None
    answer_config: Optional[str] = None
    image_tag: Optional[str] = None
    redaction: Optional[str] = None
    neutral: Tuple[str, ...] = ()
    keyed_files: Tuple[str, ...] = ()
    # Neutral files keyed because their bytes are not the pinned ones.
    unpinned: Tuple[str, ...] = ()
    unknown_files: int = 0

    @property
    def answer(self) -> bool:
        return self.mode == KEY_MODE_ANSWER


def _full(fallback: str) -> LitellmKey:
    return LitellmKey(KEY_MODE_FULL, fallback=fallback)


def read_config_dir(config_dir: str) -> Dict[str, bytes]:
    """Every key of the mounted ConfigMap and its bytes; raise OSError if any cannot be read."""
    files = {}
    for name in sorted(os.listdir(config_dir)):
        if name.startswith(CONFIGMAP_INTERNAL_PREFIX):
            continue
        with open(os.path.join(config_dir, name), "rb") as handle:
            files[name] = handle.read()
    return files


def classify(files: Dict[str, bytes], image: str, checksum: str) -> LitellmKey:
    """The answer key for these ConfigMap files and image, or the full key and why.

    `checksum` is REPLAY_LITELLM_CONFIG_CHECKSUM, what the LiteLLM pods run:
    files that do not rebuild it are not the config they read (an edit made
    since they rolled), and the key falls back to the full one.
    """
    if not image.strip():
        # No LiteLLM version to key on.
        return _full(FALLBACK_NO_IMAGE)
    if not checksum:
        return _full(FALLBACK_NO_CHECKSUM)
    if chart_checksum(files) != checksum:
        return _full(FALLBACK_CHECKSUM_MISMATCH)
    if CONFIG_FILE not in files:
        return _full(FALLBACK_NO_CONFIG)
    unpinned = tuple(n for n, pin in NEUTRAL_FILE_SHA256.items() if n in files and sha256_hex(files[n]) != pin)
    pinned = frozenset(n for n in NEUTRAL_FILE_SHA256 if n in files and n not in unpinned)
    try:
        config = answer_config_yaml(files[CONFIG_FILE].decode(FILE_ENCODING), pinned)
    except (Unparsed, UnicodeDecodeError):
        return _full(FALLBACK_CONFIG_UNPARSED)
    unknown = sorted(n for n in files if n not in NEUTRAL_FILES + GUARDED_FILES + KEYED_FILES + REDACTION_FILES)
    redaction_active = config.redaction_position is not None or REDACTION_HOOK_FILE in files
    neutral_files = [n for n in NEUTRAL_FILE_SHA256 if n in files and n not in unpinned]
    neutral_files += [n for n in GUARDED_FILES if n in files]
    # Everything else is keyed by its bytes: the redaction files and the trace
    # rule file too, with the hook off, since they are data no pin holds.
    hashed = {n: sha256_hex(files[n]) for n in files if n != CONFIG_FILE and n not in neutral_files}
    redaction = REDACTION_NONE
    if redaction_active:
        if any(n not in files for n in REDACTION_FILES):
            return _full(FALLBACK_REDACTION_FILES_MISSING)
        # Every request alike: what the hook changes in a given request is not
        # something the proxy can predict safely.
        redaction = stable_hash({
            "litellm_key_version": LITELLM_KEY_VERSION,
            "files": {n: sha256_hex(files[n]) for n in REDACTION_FILES},
            "position": config.redaction_position,
        })
        for name in REDACTION_FILES:
            hashed.pop(name, None)
    answer_config = stable_hash({
        "litellm_key_version": LITELLM_KEY_VERSION,
        CONFIG_FILE: config.text,
        "files": hashed,
    })
    return LitellmKey(
        KEY_MODE_ANSWER,
        answer_config=answer_config,
        image_tag=image_without_digest(image),
        redaction=redaction,
        neutral=tuple(sorted(config.neutral + tuple(neutral_files))),
        keyed_files=tuple(n for n in KEYED_FILES if n in files),
        unpinned=unpinned,
        unknown_files=len(unknown),
    )


def load(mode: str, config_dir: str, image: str, checksum: str) -> LitellmKey:
    """The key the proxy uses: `mode` from REPLAY_LITELLM_KEY, the ConfigMap at `config_dir`."""
    if mode not in KEY_MODES:
        raise ValueError(f"REPLAY_LITELLM_KEY must be one of {', '.join(KEY_MODES)}")
    if mode == KEY_MODE_FULL:
        return _full(FALLBACK_MODE_FULL)
    if not config_dir:
        return _full(FALLBACK_NO_CONFIG_DIR)
    try:
        files = read_config_dir(config_dir)
    except OSError:
        return _full(FALLBACK_UNREADABLE)
    return classify(files, image, checksum)
