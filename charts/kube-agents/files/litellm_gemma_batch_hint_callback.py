"""Add a parallel read-only batching hint to shell-tool requests bound for Gemma.

Gemma models tend to run independent read-only diagnostic commands (such as
``kubectl`` and ``gcloud`` lookups) one turn at a time and continue inspecting
after the root cause is already established. Appending a short instruction to
batch independent read-only commands in parallel and stop once the root cause
is confirmed trims tool-call turn counts without altering agent personas for
other model families.

Agents request ``model-default`` through LiteLLM without knowing which backend
model sits behind the alias, so this pre-call hook resolves the alias through
LiteLLM's router and modifies only requests whose every deployment names a
Gemma model (and never Gemini, Claude, or OpenAI). It runs only when the
request declares a shell execution tool (such as ``terminal`` or ``bash``),
leaving the Planning Agent, tool-free probes, classifiers, and embeddings
untouched. It handles OpenAI ``/v1/chat/completions``, Anthropic
``/v1/messages``, and Gemini ``:generateContent`` / ``:streamGenerateContent``
(``core-agent``) payloads, checks only system instructions and the opening user
turn for deduplication so mid-conversation tool output cannot bust prefix
caching, and leaves requests carrying the hint unchanged.

The chart renders this file into the litellm-config ConfigMap and mounts it
beside config.yaml, where LiteLLM resolves a callback module. The kustomize
dev base does not carry it.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any

from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger("kube_agents.litellm_gemma_batch_hint")

# Instruction injected into Gemma shell-tool requests to reduce sequential
# diagnostic turns. Deduplication checks the core phrase without trailing
# punctuation so a caller-supplied copy with or without a period is not doubled.
GEMMA_BATCH_HINT_CORE = (
    "Batch independent read-only kubectl/gcloud commands in parallel "
    "and stop once the root cause is confirmed"
)
GEMMA_BATCH_HINT = f"{GEMMA_BATCH_HINT_CORE}."
HINT_SEPARATOR = "\n\n"

# Request fields the hook reads and updates across OpenAI, Anthropic, and
# Gemini (core-agent) wire shapes.
MODEL_KEY = "model"
SYSTEM_KEY = "system"
MESSAGES_KEY = "messages"
CONTENTS_KEY = "contents"
PARTS_KEY = "parts"
TOOLS_KEY = "tools"
TOOL_FUNCTION_KEY = "function"
TOOL_NAME_KEY = "name"
ROLE_KEY = "role"
CONTENT_KEY = "content"
PART_TYPE_KEY = "type"
TEXT_KEY = "text"
TEXT_PART_TYPE = "text"
SYSTEM_ROLE = "system"
USER_ROLE = "user"
SYSTEM_ROLES = frozenset({"system", "developer"})
ANTHROPIC_CALL_TYPE = "anthropic_messages"
GEMINI_CALL_TYPES = frozenset(
    {"agenerate_content", "agenerate_content_stream", "generate_content", "generate_content_stream"}
)
GEMINI_SYSTEM_KEYS = ("systemInstruction", "system_instruction")
GEMINI_DEFAULT_SYSTEM_KEY = "systemInstruction"
GEMINI_FUNCTION_DECL_KEYS = ("functionDeclarations", "function_declarations")

# Tool names that can execute kubectl/gcloud shell commands. Gating on these
# keeps the hint out of tool-bearing callers that have no shell access (such as
# the Planning Agent, whose tools are kanban, roster, and memory only).
SHELL_TOOL_NAMES = frozenset(
    {"terminal", "bash", "shell", "run_command", "run_shell_command", "execute_command", "exec"}
)

# A deployment's parameters, and the provider-qualified model string in them.
DEPLOYMENT_PARAMS_KEY = "litellm_params"
DEPLOYMENT_MODEL_KEY = "model"

# Final path-segment prefixes that identify a Gemma model across providers
# (vLLM / openai_compatible, Vertex AI Model Garden, Ollama, or bare names).
# Explicitly disjoint from Gemini ("gemini-"), Claude ("claude-"), and OpenAI
# ("gpt-"). Operators running custom Gemma checkpoints under a non-"gemma"
# alias may add comma-separated prefixes via LITELLM_GEMMA_MODEL_PREFIXES.
DEFAULT_GEMMA_MODEL_PREFIXES = ("gemma",)
GEMMA_MODEL_PREFIXES_ENV = "LITELLM_GEMMA_MODEL_PREFIXES"
PREFIX_LIST_SEPARATOR = ","
PROVIDER_SEPARATOR = "/"

# The proxy leaves the root logger at WARNING and this logger has no handler
# of its own, so without these the per-request log never reaches the pod log.
LOG_LEVEL = logging.INFO
LOG_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"

# Whether the hook has already warned that it cannot see the router, so a
# LiteLLM change that blinds it logs once rather than on every request.
_blind_warned = False


def _configured_gemma_prefixes() -> tuple[str, ...]:
    raw = os.environ.get(GEMMA_MODEL_PREFIXES_ENV, "")
    if not raw.strip():
        return DEFAULT_GEMMA_MODEL_PREFIXES
    prefixes = tuple(p.strip().lower() for p in raw.split(PREFIX_LIST_SEPARATOR) if p.strip())
    return prefixes or DEFAULT_GEMMA_MODEL_PREFIXES


def is_gemma_model(model: str) -> bool:
    """Whether a deployment's ``litellm_params.model`` names a Gemma model."""
    leaf = str(model or "").strip().lower().rsplit(PROVIDER_SEPARATOR, 1)[-1]
    return bool(leaf) and any(leaf.startswith(prefix) for prefix in _configured_gemma_prefixes())


def routes_to_gemma(model_name: str, router: Any) -> bool:
    """Whether every deployment ``router`` serves ``model_name`` with is a Gemma model.

    False when the alias cannot be resolved: the hook then leaves the request
    as sent and logs once that it is blind.
    """
    if router is None:
        _warn_blind("no LiteLLM router to resolve aliases with")
        return False
    if not model_name:
        return False
    try:
        deployments = router.get_model_list(model_name=model_name) or []
    except Exception as exc:  # noqa: BLE001 - an unresolvable alias is left alone
        _warn_blind(f"the router could not resolve {model_name!r} ({exc})")
        return False
    models = [(d.get(DEPLOYMENT_PARAMS_KEY) or {}).get(DEPLOYMENT_MODEL_KEY, "") for d in deployments]
    if not models or not any(models):
        logger.debug("no deployment model for %r; request left as sent", model_name)
        return False
    return all(is_gemma_model(m) for m in models)


def _has_shell_tool(tools: Any) -> bool:
    """Whether ``tools`` declares a shell/command-execution tool in any supported wire format."""
    if not isinstance(tools, list) or not tools:
        return False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        # Anthropic / Responses tool: {"name": "Bash", ...}
        direct_name = tool.get(TOOL_NAME_KEY)
        if isinstance(direct_name, str) and direct_name.strip().lower() in SHELL_TOOL_NAMES:
            return True
        # OpenAI tool: {"type": "function", "function": {"name": "terminal", ...}}
        func = tool.get(TOOL_FUNCTION_KEY)
        if isinstance(func, dict):
            fn_name = func.get(TOOL_NAME_KEY)
            if isinstance(fn_name, str) and fn_name.strip().lower() in SHELL_TOOL_NAMES:
                return True
        # Gemini / core-agent tool: {"functionDeclarations": [{"name": "bash", ...}]}
        for decl_key in GEMINI_FUNCTION_DECL_KEYS:
            decls = tool.get(decl_key)
            if not isinstance(decls, list):
                continue
            for decl in decls:
                if isinstance(decl, dict):
                    decl_name = decl.get(TOOL_NAME_KEY)
                    if isinstance(decl_name, str) and decl_name.strip().lower() in SHELL_TOOL_NAMES:
                        return True
    return False


def _content_contains_hint(content: Any) -> bool:
    if isinstance(content, str):
        return GEMMA_BATCH_HINT_CORE in content
    if isinstance(content, dict):
        if _content_contains_hint(content.get(PARTS_KEY)):
            return True
        text = content.get(TEXT_KEY)
        return isinstance(text, str) and GEMMA_BATCH_HINT_CORE in text
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                text = block.get(TEXT_KEY)
                if isinstance(text, str) and GEMMA_BATCH_HINT_CORE in text:
                    return True
            elif isinstance(block, str) and GEMMA_BATCH_HINT_CORE in block:
                return True
    return False


def _request_contains_hint(data: dict[str, Any]) -> bool:
    """Check only system instructions and the opening user turn for the hint.

    Never scans later assistant or tool turns so a tool output quoting the
    hint cannot suppress system-prompt injection mid-conversation and bust
    prefix caching.
    """
    if _content_contains_hint(data.get(SYSTEM_KEY)):
        return True
    for sys_key in GEMINI_SYSTEM_KEYS:
        if _content_contains_hint(data.get(sys_key)):
            return True
    messages = data.get(MESSAGES_KEY)
    if isinstance(messages, list):
        checked_first_user = False
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get(ROLE_KEY)
            if role in SYSTEM_ROLES:
                if _content_contains_hint(message.get(CONTENT_KEY)):
                    return True
            elif role == USER_ROLE and not checked_first_user:
                checked_first_user = True
                if _content_contains_hint(message.get(CONTENT_KEY)):
                    return True
    contents = data.get(CONTENTS_KEY)
    if isinstance(contents, list):
        for turn in contents:
            # In Gemini generateContent, role is optional on user turns.
            if isinstance(turn, dict) and turn.get(ROLE_KEY) in (None, "", USER_ROLE):
                if _content_contains_hint(turn.get(PARTS_KEY)):
                    return True
                break
    return False


def _append_to_text_or_blocks(value: Any) -> tuple[Any, bool]:
    if isinstance(value, str):
        updated = f"{value}{HINT_SEPARATOR}{GEMMA_BATCH_HINT}" if value.strip() else GEMMA_BATCH_HINT
        return updated, True
    if isinstance(value, list):
        return list(value) + [{PART_TYPE_KEY: TEXT_PART_TYPE, TEXT_KEY: GEMMA_BATCH_HINT}], True
    if value is None:
        return GEMMA_BATCH_HINT, True
    return value, False


def _append_to_gemini_system(value: Any) -> tuple[Any, bool]:
    if isinstance(value, str):
        updated = f"{value}{HINT_SEPARATOR}{GEMMA_BATCH_HINT}" if value.strip() else GEMMA_BATCH_HINT
        return updated, True
    if isinstance(value, dict):
        parts = value.get(PARTS_KEY)
        if parts is None:
            updated = dict(value)
            updated[PARTS_KEY] = [{TEXT_KEY: GEMMA_BATCH_HINT}]
            return updated, True
        if isinstance(parts, list):
            updated = dict(value)
            updated[PARTS_KEY] = list(parts) + [{TEXT_KEY: GEMMA_BATCH_HINT}]
            return updated, True
    return value, False


def _is_gemini_wire_request(data: dict[str, Any], call_type: Any) -> bool:
    if call_type in GEMINI_CALL_TYPES:
        return True
    if any(k in data for k in GEMINI_SYSTEM_KEYS):
        return True
    return CONTENTS_KEY in data and MESSAGES_KEY not in data


def inject_gemma_batch_hint(data: Any, call_type: Any = None) -> bool:
    """Append ``GEMMA_BATCH_HINT`` to a shell-tool request's system instructions.

    Returns True when the request was modified, False when skipped (no shell
    tool declared, malformed payload, or hint already present).
    """
    if not isinstance(data, dict):
        return False
    if not _has_shell_tool(data.get(TOOLS_KEY)):
        return False
    if _request_contains_hint(data):
        return False

    # Gemini / core-agent generateContent format: systemInstruction + contents.
    if _is_gemini_wire_request(data, call_type):
        for sys_key in GEMINI_SYSTEM_KEYS:
            if sys_key in data and data[sys_key] is not None:
                updated, changed = _append_to_gemini_system(data[sys_key])
                if changed:
                    data[sys_key] = updated
                    return True
                return False
        data[GEMINI_DEFAULT_SYSTEM_KEY] = {PARTS_KEY: [{TEXT_KEY: GEMMA_BATCH_HINT}]}
        return True

    # Anthropic /v1/messages format: top-level `system` (string or text blocks).
    if SYSTEM_KEY in data and data[SYSTEM_KEY] is not None:
        updated, changed = _append_to_text_or_blocks(data[SYSTEM_KEY])
        if changed:
            data[SYSTEM_KEY] = updated
            return True
        return False
    if call_type == ANTHROPIC_CALL_TYPE:
        data[SYSTEM_KEY] = GEMMA_BATCH_HINT
        return True

    # OpenAI /v1/chat/completions format: system/developer instructions in `messages`.
    messages = data.get(MESSAGES_KEY)
    if not isinstance(messages, list) or not messages:
        return False
    for message in messages:
        if isinstance(message, dict) and message.get(ROLE_KEY) in SYSTEM_ROLES:
            updated, changed = _append_to_text_or_blocks(message.get(CONTENT_KEY))
            if changed:
                message[CONTENT_KEY] = updated
                return True
            return False

    messages.insert(0, {ROLE_KEY: SYSTEM_ROLE, CONTENT_KEY: GEMMA_BATCH_HINT})
    return True


def _warn_blind(reason: str) -> None:
    global _blind_warned
    if not _blind_warned:
        _blind_warned = True
        logger.warning("gemma batch hint: hook inactive, %s; Gemma requests left as sent", reason)


def _configure_logger() -> None:
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        logger.addHandler(handler)
    logger.setLevel(LOG_LEVEL)
    logger.propagate = False


def _router() -> Any:
    try:
        from litellm.proxy.proxy_server import llm_router
    except Exception:  # noqa: BLE001 - outside the proxy there is no router
        return None
    return llm_router


class GemmaBatchHintInjector(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict: Any, cache: Any, data: dict, call_type: Any) -> dict:
        model_name = data.get(MODEL_KEY, "") if isinstance(data, dict) else ""
        if routes_to_gemma(model_name, _router()):
            if inject_gemma_batch_hint(data, call_type=call_type):
                logger.info("gemma batch hint: injected parallel read-only hint for %r", model_name)
        return data


_configure_logger()
proxy_handler_instance = GemmaBatchHintInjector()
