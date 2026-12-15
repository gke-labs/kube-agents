"""The part of LiteLLM's setup that can change an answer, as the replay key holds it.

The key used to hold LiteLLM's whole config checksum and its image reference
(normalizer.KeyContext), so any LiteLLM change, a logging callback included,
made every recorded answer miss. With REPLAY_LITELLM_KEY=answer (the default)
it holds what this module derives instead, from the litellm-config ConfigMap
the chart mounts into the proxy pod (REPLAY_LITELLM_CONFIG_DIR):

- the answer config: a hash of config.yaml with the neutral settings removed
  (NEUTRAL_CONFIG_PATHS, NEUTRAL_CALLBACKS) and of every ConfigMap file that is
  not neutral (NEUTRAL_FILES) and not the redaction hook's;
- the image without its digest, so the LiteLLM version tag stays keyed;
- per request, `none` when the redaction hook is off or would change nothing
  in that request, and otherwise a hash of the hook, redactor.py and
  redaction.yaml (RedactionKey).

Deny by default: a file, a config.yaml setting or a callback is keyed unless
it is named neutral here, so a new hook, parameter or setting changes the key
until someone classifies it. Anything this module cannot read with certainty
(a YAML construct it does not follow, a duplicate key, a missing directory)
falls back to the full key, and REPLAY_LITELLM_KEY=full selects that key
outright. tests/test_litellm_replay_key.py renders the chart and fails on any
file, setting or callback this module has not classified.

Nothing here logs or returns ConfigMap content: only hashes, counts and the
classification names declared below. The config may name the environment
variables credentials come from.

LITELLM_KEY_VERSION is a hash of this file, part of every answer config, so a
change to a rule here changes every key it produces, as NORMALIZER_VERSION does
for the normalizer.
"""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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

CONFIG_FILE = "config.yaml"
REDACTION_HOOK_FILE = "litellm_redaction_callback.py"
REDACTOR_FILE = "redactor.py"
REDACTION_CONFIG_FILE = "redaction.yaml"
REDACTION_FILES = (REDACTION_HOOK_FILE, REDACTOR_FILE, REDACTION_CONFIG_FILE)
# ConfigMap files that cannot change what the model is asked or answers, so no
# edit to one changes the key:
NEUTRAL_FILES = (
    # general_settings.custom_auth: decides who may call, and never edits a request.
    "litellm_caller_auth.py",
    # A success/failure logger: writes a trace file after the call.
    "llm_trace_logger.py",
    # The trace logger's own rule file; the request hook reads redaction.yaml.
    "trace-redaction.yaml",
)
# ConfigMap files known to be keyed, named only so the startup line can tell
# them from a file this module has never seen (also keyed). Each edits the
# request: thinking-replay drops Gemini thinking blocks, cache-control-strip
# drops cache markers, the OAuth2 hook sets the upstream credential and the
# session-affinity hook adds a Vertex session_id.
KEYED_FILES = (
    CONFIG_FILE,
    "litellm_thinking_replay_callback.py",
    "litellm_cache_control_strip_callback.py",
    "litellm_oauth2_callback.py",
    "litellm_session_affinity_callback.py",
)
# config.yaml settings that cannot change an answer, each a path of mapping
# keys; a setting under one (a subtree) goes with it.
NEUTRAL_CONFIG_PATHS = (
    # The gateway's own key, read from the environment: who may call.
    ("general_settings", "master_key"),
    # The caller-auth hook's name (NEUTRAL_FILES).
    ("general_settings", "custom_auth"),
    # Whether /metrics needs a key.
    ("litellm_settings", "require_auth_for_metrics_endpoint"),
    # Where a failed call goes next. A fallback's answer is never stored
    # (replay_proxy.unstorable_reasons, UNSTORABLE_FALLBACK).
    ("router_settings", "fallbacks"),
    # How long, and how often, a failed call is retried: an answer that comes
    # back is the same model's; one that does not is never stored.
    ("router_settings", "timeout"),
    ("router_settings", "num_retries"),
    ("router_settings", "retry_after"),
    # A spend ceiling: past it the call fails, and a failure is never stored.
    ("router_settings", "provider_budget_config"),
)
CALLBACKS_PATH = ("litellm_settings", "callbacks")
# Callbacks that only observe: metrics, traces and the trace file.
NEUTRAL_CALLBACKS = ("prometheus", "otel", "llm_trace_logger.proxy_handler_instance")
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
ANCHOR_CHAR = "&"
# What starts a line this reader refuses: a document marker, a directive, a
# complex key, a tab.
REFUSED_LINE_PREFIXES = ("---", "...", "%", "? ")
TAB = "\t"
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
FALLBACK_NO_CONFIG = "config_yaml_missing"
FALLBACK_CONFIG_UNPARSED = "config_yaml_unparsed"
FALLBACK_REDACTION_FILES_MISSING = "redaction_files_missing"

# The request's redaction component when the model sees the request as sent.
REDACTION_NONE = "none"
# Whether the proxy may decide per request that the redaction hook changes
# nothing (the startup line's litellm_redaction_check).
REDACTION_CHECK_OFF = "off"
REDACTION_CHECK_TRUSTED = "checked"
REDACTION_CHECK_REDACTOR_UNAVAILABLE = "redactor_unavailable"
REDACTION_CHECK_REDACTOR_DIFFERS = "redactor_differs"
REDACTION_CHECK_HOOK_UNPINNED = "hook_unpinned"
REDACTION_CHECK_CONFIG_UNPARSED = "redaction_config_unparsed"
REDACTION_CHECK_UNKNOWN_FILES = "unknown_files"
# sha256 of charts/kube-agents/files/litellm_redaction_callback.py whose
# behaviour RedactionKey.changes covers: it runs AuditRedactor (redactor.py)
# with redaction.yaml's rules over the request's fields and the JSON documents
# inside its strings, and edits nothing else. A hook with any other hash is not
# trusted to change nothing, and its requests key on the redaction input.
# tests/test_litellm_replay_key.py fails until this is updated, which is the
# point to re-read the hook against changes().
REDACTION_HOOK_SHA256 = "97c2f9cc94c04873e4487e1637268927967086b42ae0b8191f1773d1f1f72551"
# redaction.yaml as the chart renders it with no operator rules: the IP rule's
# action and allowlist. Any other shape (an operator rule above all) is not
# parsed, and its requests key on the redaction input.
REDACTION_CONFIG_RE = re.compile(
    r'\Aip:\n  action: "?(?P<action>off|mask|pseudonym)"?\n'
    r"  allowCidrs:(?P<cidrs> \[\]|(?:\n  - [0-9A-Fa-f:./]+)+)\n"
    r"rules: \[\]\n?\Z"
)
REDACTION_CIDR_PREFIX = "\n  - "
REDACTION_CONFIG_IP = "ip"
REDACTION_CONFIG_ACTION = "action"
REDACTION_CONFIG_ALLOW_CIDRS = "allowCidrs"
REDACTION_CONFIG_RULES = "rules"
MESSAGES_FIELD = "messages"
# Request parts whose redaction outcome is remembered, by their digest: every
# turn of a conversation repeats its system prompt, tools and history.
REDACTION_MEMO_CAPACITY = 50_000


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stable_hash(value: Any) -> str:
    # ASCII, so a lone surrogate in a request is hashed as its escape.
    return sha256_hex(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode(FILE_ENCODING))


def image_without_digest(image: str) -> str:
    """The image reference without `@sha256:<digest>`, when a tag is left to key on.

    A reference with no digest is returned as it is, and so is one that names
    a digest and no tag (`repo@sha256:...`): stripping that would key on the
    repository alone, so any LiteLLM version would match any other.
    """
    name, separator, digest = image.partition(IMAGE_DIGEST_SEPARATOR)
    if not separator or not IMAGE_DIGEST_RE.fullmatch(digest):
        return image
    last = name.rsplit(IMAGE_PATH_SEPARATOR, 1)[-1]
    repository, colon, tag = last.partition(IMAGE_TAG_SEPARATOR)
    if not colon or not tag or not repository:
        return image
    return name


class Unparsed(ValueError):
    """config.yaml holds something the line reader does not follow; the key falls back to full."""


def _code(text: str) -> str:
    """The line without its comment; raise Unparsed if a quote or a flow collection does not close on it."""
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
            quote = char
        elif char == COMMENT_CHAR and (index == 0 or text[index - 1] == " "):
            end = index
            break
        elif char in FLOW_OPEN:
            depth += 1
        elif char in FLOW_CLOSE:
            depth -= 1
            if depth < 0:
                raise Unparsed("flow close")
        index += 1
    if quote is not None or depth:
        raise Unparsed("unclosed")
    return text[:end].rstrip()


def _flow_names(value: str) -> List[str]:
    """The names in a one-line flow sequence of plain or quoted words; raise Unparsed for anything else."""
    if not (value.startswith(FLOW_SEQUENCE_OPEN) and value.endswith(FLOW_SEQUENCE_CLOSE)):
        raise Unparsed("callbacks")
    inner = value[1:-1].strip()
    if not inner:
        return []
    names = []
    for item in inner.split(FLOW_SEPARATOR):
        item = item.strip()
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


def answer_config_yaml(text: str) -> AnswerConfigYaml:
    """config.yaml with every NEUTRAL_CONFIG_PATHS setting and NEUTRAL_CALLBACKS entry removed.

    Every other line is kept as written, so any edit outside the neutral
    settings changes the result. Raises Unparsed for anything the reader does
    not follow with certainty: a tab, an anchor in a neutral setting, a
    duplicate key, a document marker, a quote or bracket left open at the end
    of a line, callbacks not written as one flow sequence of names, or a line
    continuing a neutral setting's value.
    """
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
        if in_neutral and ANCHOR_CHAR in code:
            raise Unparsed("anchor in a neutral setting")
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
        neutral = in_neutral or full_path in NEUTRAL_CONFIG_PATHS
        if neutral and ANCHOR_CHAR in code:
            raise Unparsed("anchor in a neutral setting")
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
                if name in NEUTRAL_CALLBACKS:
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


def redaction_rules_config(text: str) -> Optional[Dict[str, Any]]:
    """redaction.yaml as AuditRedactor.rules_from_config takes it, when it is the chart's rule-free shape; else None."""
    match = REDACTION_CONFIG_RE.match(text)
    if not match:
        return None
    cidrs_text = match.group("cidrs")
    cidrs = [] if cidrs_text.strip() == "[]" else cidrs_text.split(REDACTION_CIDR_PREFIX)[1:]
    try:
        for cidr in cidrs:
            ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None
    return {
        REDACTION_CONFIG_IP: {REDACTION_CONFIG_ACTION: match.group("action"), REDACTION_CONFIG_ALLOW_CIDRS: cidrs},
        REDACTION_CONFIG_RULES: [],
    }


def _expanded(value: Any) -> Any:
    """`value` with every string that is a whole JSON object or array replaced by what it decodes to, recursively."""
    if isinstance(value, dict):
        return {k: _expanded(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expanded(v) for v in value]
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in FLOW_OPEN:
            try:
                decoded = json.loads(text)
            except ValueError:
                return value
            if isinstance(decoded, (dict, list)):
                return _expanded(decoded)
    return value


class RedactionKey:
    """A request's redaction component: REDACTION_NONE, or the hash of what the redaction hook is."""

    def __init__(self, input_hash: str, redactor: Any = None, rules: Optional[Sequence[Any]] = None,
                 check: str = REDACTION_CHECK_OFF):
        self.input_hash = input_hash
        self.redactor = redactor
        self.rules = rules
        self.check = check
        self._memo: "OrderedDict[str, bool]" = OrderedDict()
        self._lock = threading.Lock()

    def component(self, body: Dict[str, Any]) -> str:
        if self.check != REDACTION_CHECK_TRUSTED:
            return self.input_hash
        try:
            changed = self.changes(body)
        except Exception:  # whatever the redactor raises, the request keys on the input
            changed = True
        return self.input_hash if changed else REDACTION_NONE

    def changes(self, body: Dict[str, Any]) -> bool:
        """Whether running the redactor over the request could change any of it.

        A superset of what the hook does: every field is walked, generation
        settings too, and every string that is a whole JSON document is also
        walked as that document, in place, where the hook decodes only tool
        arguments and outputs. The hook's own key-aware rules look at a value's
        key and its mapping's `kind` and `name` (redactor.py), so a request is
        checked a part at a time: everything but the messages, then each
        message under `messages` as the hook sees it.
        """
        parts: List[Any] = [{k: v for k, v in body.items() if k != MESSAGES_FIELD}]
        messages = body.get(MESSAGES_FIELD)
        if isinstance(messages, list):
            parts.extend({MESSAGES_FIELD: [message]} for message in messages)
        elif MESSAGES_FIELD in body:
            parts.append({MESSAGES_FIELD: messages})
        return any(self._part_changes(part) for part in parts)

    def _part_changes(self, part: Any) -> bool:
        digest = stable_hash(part)
        with self._lock:
            known = self._memo.get(digest)
            if known is not None:
                self._memo.move_to_end(digest)
                return known
        changed = False
        for variant in (part, _expanded(copy.deepcopy(part))):
            if self.redactor.redact(variant, self.rules) != variant:
                changed = True
                break
        with self._lock:
            self._memo[digest] = changed
            while len(self._memo) > REDACTION_MEMO_CAPACITY:
                self._memo.popitem(last=False)
        return changed


@dataclass
class LitellmKey:
    """What KeyContext holds of LiteLLM, and what the startup line says about how it was chosen."""

    mode: str
    fallback: Optional[str] = None
    answer_config: Optional[str] = None
    image_tag: Optional[str] = None
    redaction: Optional[RedactionKey] = None
    neutral: Tuple[str, ...] = ()
    keyed_files: Tuple[str, ...] = ()
    unknown_files: int = 0

    @property
    def answer(self) -> bool:
        return self.mode == KEY_MODE_ANSWER

    @property
    def redaction_check(self) -> str:
        return self.redaction.check if self.redaction is not None else REDACTION_CHECK_OFF

    def redaction_component(self, body: Dict[str, Any]) -> str:
        return self.redaction.component(body) if self.redaction is not None else REDACTION_NONE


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


def classify(files: Dict[str, bytes], image: str, redactor: Any = None,
             redactor_bytes: Optional[bytes] = None) -> LitellmKey:
    """The answer key for these ConfigMap files and image, or the full key and why.

    `redactor` is the proxy's own AuditRedactor class and `redactor_bytes` the
    file it came from; the per-request redaction check is trusted only when
    those bytes are the gateway's redactor.py.
    """
    if CONFIG_FILE not in files:
        return _full(FALLBACK_NO_CONFIG)
    try:
        config = answer_config_yaml(files[CONFIG_FILE].decode(FILE_ENCODING))
    except (Unparsed, UnicodeDecodeError):
        return _full(FALLBACK_CONFIG_UNPARSED)
    unknown = sorted(n for n in files if n not in NEUTRAL_FILES + KEYED_FILES + REDACTION_FILES)
    redaction_active = config.redaction_position is not None or REDACTION_HOOK_FILE in files
    hashed = {n: sha256_hex(files[n]) for n in files
              if n != CONFIG_FILE and n not in NEUTRAL_FILES and n not in REDACTION_FILES}
    if unknown:
        # A file never classified may read redactor.py or redaction.yaml, so
        # with one present they are keyed as a whole too. Otherwise, with the
        # hook off, they are read by nothing that edits a request (the trace
        # logger reads redactor.py).
        hashed.update({n: sha256_hex(files[n]) for n in REDACTION_FILES if n in files})
    redaction = None
    if redaction_active:
        if any(n not in files for n in REDACTION_FILES):
            return _full(FALLBACK_REDACTION_FILES_MISSING)
        input_hash = stable_hash({
            "litellm_key_version": LITELLM_KEY_VERSION,
            "files": {n: sha256_hex(files[n]) for n in REDACTION_FILES},
            "position": config.redaction_position,
        })
        redaction = _redaction_key(files, input_hash, redactor, redactor_bytes, bool(unknown))
    answer_config = stable_hash({
        "litellm_key_version": LITELLM_KEY_VERSION,
        CONFIG_FILE: config.text,
        "files": hashed,
    })
    neutral = config.neutral + tuple(n for n in NEUTRAL_FILES if n in files)
    if not redaction_active:
        neutral += tuple(n for n in REDACTION_FILES if n in files and not unknown)
    return LitellmKey(
        KEY_MODE_ANSWER,
        answer_config=answer_config,
        image_tag=image_without_digest(image),
        redaction=redaction,
        neutral=tuple(sorted(neutral)),
        keyed_files=tuple(n for n in KEYED_FILES if n in files),
        unknown_files=len(unknown),
    )


def _redaction_key(files: Dict[str, bytes], input_hash: str, redactor: Any, redactor_bytes: Optional[bytes],
                   unknown: bool) -> RedactionKey:
    if unknown:
        return RedactionKey(input_hash, check=REDACTION_CHECK_UNKNOWN_FILES)
    if redactor is None or redactor_bytes is None:
        return RedactionKey(input_hash, check=REDACTION_CHECK_REDACTOR_UNAVAILABLE)
    if redactor_bytes != files[REDACTOR_FILE]:
        return RedactionKey(input_hash, check=REDACTION_CHECK_REDACTOR_DIFFERS)
    if sha256_hex(files[REDACTION_HOOK_FILE]) != REDACTION_HOOK_SHA256:
        return RedactionKey(input_hash, check=REDACTION_CHECK_HOOK_UNPINNED)
    try:
        rules_config = redaction_rules_config(files[REDACTION_CONFIG_FILE].decode(FILE_ENCODING))
        rules = redactor.rules_from_config(rules_config) if rules_config is not None else None
    except Exception:  # a config the redactor refuses is one the gateway refuses too
        rules = None
    if rules is None:
        return RedactionKey(input_hash, check=REDACTION_CHECK_CONFIG_UNPARSED)
    return RedactionKey(input_hash, redactor, rules, REDACTION_CHECK_TRUSTED)


def load(mode: str, config_dir: str, image: str, redactor: Any = None,
         redactor_path: Optional[str] = None) -> LitellmKey:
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
    redactor_bytes = None
    if redactor is not None and redactor_path:
        try:
            redactor_bytes = Path(redactor_path).read_bytes()
        except OSError:
            redactor_bytes = None
    return classify(files, image, redactor, redactor_bytes)
