"""Discover and verify Vertex AI publisher models via the gateway's Workload Identity."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger("kube_agents.litellm_vertex_discovery")

VERTEX_MODELS_ROUTE = "/v1/vertex/models"
VERTEX_PROVIDER = "vertex_ai"
VERTEX_PROVIDER_PREFIX = "vertex_ai/"
VERTEX_PROJECT_ENV = "VERTEXAI_PROJECT"
VERTEX_LOCATION_ENV = "VERTEXAI_LOCATION"
VERTEX_UNIVERSE_DOMAIN_ENV = "GOOGLE_CLOUD_UNIVERSE_DOMAIN"
DEFAULT_VERTEX_LOCATION = "global"
DEFAULT_UNIVERSE_DOMAIN = "googleapis.com"
REGIONAL_CATALOG_FALLBACK_LOCATION = "us-central1"
VERTEX_AUTH_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
VERTEX_CATALOG_API_VERSION = "v1beta1"
VERTEX_INFERENCE_API_VERSION = "v1"
VERTEX_PUBLISHERS = ("google", "anthropic")
DISCOVERY_PAGE_SIZE = 200
DISCOVERY_MAX_PAGES = 5
DISCOVERY_HTTP_TIMEOUT_SECONDS = 8.0
PROBE_TIMEOUT_SECONDS = 3.5
PROBE_CONCURRENCY = 6
DISCOVERY_CACHE_TTL_SECONDS = 600.0
DISCOVERY_FAILURE_CACHE_TTL_SECONDS = 30.0
MAX_MODELS_PER_PUBLISHER = 15
MAX_DISCOVERED_MODELS = 30
SOURCE_VERTEX_API = "vertex_ai_api"
SOURCE_LITELLM_REGISTRY = "litellm_registry"
SOURCE_NONE = "none"
HTTP_STATUS_NOT_FOUND = 404
ALLOWED_MODEL_PREFIXES = ("gemini-", "claude-")
EXCLUDED_MODEL_MARKERS = (
    "embedding", "imagen", "veo", "tts", "audio", "live", "vision",
    "image", "robotics", "computer-use", "deep-research", "aqa",
    "bisheng", "customtools", "medlm",
)
NON_REASONING_GEMINI_PREFIXES = ("gemini-1.", "gemini-2.0-")
GEMINI_PREFIX = "gemini-"
CLAUDE_PREFIX = "claude-"
CHAT_MODE = "chat"
USER_PROJECT_HEADER = "x-goog-user-project"
ANTHROPIC_VERTEX_VERSION = "vertex-2023-10-16"
GEMINI_PROBE_BODY = json.dumps({
    "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
    "generationConfig": {"maxOutputTokens": 1},
}).encode("utf-8")
CLAUDE_PROBE_BODY = json.dumps({
    "anthropic_version": ANTHROPIC_VERTEX_VERSION,
    "messages": [{"role": "user", "content": "ping"}],
    "max_tokens": 1,
}).encode("utf-8")
LOG_LEVEL = logging.INFO
LOG_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"


def _configure_logging() -> None:
    if logger.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    logger.addHandler(handler)
    logger.setLevel(LOG_LEVEL)
    logger.propagate = False


def is_chat_vertex_model(model_id: str) -> bool:
    s = model_id.strip().lower()
    if not s or "*" in s or "/" in s:
        return False
    if not any(s.startswith(p) for p in ALLOWED_MODEL_PREFIXES):
        return False
    return not any(m in s for m in EXCLUDED_MODEL_MARKERS)


def supports_reasoning(model_id: str) -> bool:
    s = model_id.strip().lower()
    return s.startswith(GEMINI_PREFIX) and not any(s.startswith(p) for p in NON_REASONING_GEMINI_PREFIXES)


def _model_entry(model_id: str, verified: bool = False) -> dict[str, Any]:
    return {
        "id": model_id,
        "provider": VERTEX_PROVIDER,
        "model_target": f"{VERTEX_PROVIDER_PREFIX}{model_id}",
        "supports_reasoning": supports_reasoning(model_id),
        "verified": verified,
    }


def _api_host(location: str, universe_domain: str) -> str:
    return f"aiplatform.{universe_domain}" if location == DEFAULT_VERTEX_LOCATION else f"{location}-aiplatform.{universe_domain}"


def _urlopen_json(req: urllib.request.Request, timeout: float) -> dict[str, Any]:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_gcp_access_token() -> str | None:
    try:
        import google.auth
        from google.auth.transport.requests import Request
    except ImportError:
        return None
    try:
        creds, _ = google.auth.default(scopes=list(VERTEX_AUTH_SCOPES))
        creds.refresh(Request())
        return getattr(creds, "token", None) or None
    except Exception as exc:  # noqa: BLE001
        logger.warning("Vertex AI ADC token failed (%s); using registry fallback", type(exc).__name__)
        return None


def _list_publisher_models_for_host(host: str, publisher: str, access_token: str, project_id: str) -> list[str]:
    found: list[str] = []
    page_token = ""
    for _ in range(DISCOVERY_MAX_PAGES):
        params: dict[str, Any] = {"pageSize": DISCOVERY_PAGE_SIZE}
        if page_token:
            params["pageToken"] = page_token
        url = f"https://{host}/{VERTEX_CATALOG_API_VERSION}/publishers/{publisher}/models?{urllib.parse.urlencode(params)}"
        headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
        if project_id:
            headers[USER_PROJECT_HEADER] = project_id
        data = _urlopen_json(urllib.request.Request(url, headers=headers, method="GET"), DISCOVERY_HTTP_TIMEOUT_SECONDS)
        for item in data.get("publisherModels") or []:
            if isinstance(item, dict):
                model_id = str(item.get("name") or "").rsplit("/", 1)[-1].strip()
                if is_chat_vertex_model(model_id):
                    found.append(model_id)
        page_token = str(data.get("nextPageToken") or "").strip()
        if not page_token:
            break
    return found


def fetch_vertex_publisher_models(
    project_id: str,
    location: str,
    universe_domain: str = DEFAULT_UNIVERSE_DOMAIN,
    access_token: str | None = None,
) -> list[dict[str, Any]]:
    token = access_token if access_token is not None else _get_gcp_access_token()
    if not token:
        return []
    primary = _api_host(location, universe_domain)
    fallback = _api_host(REGIONAL_CATALOG_FALLBACK_LOCATION, universe_domain) if location == DEFAULT_VERTEX_LOCATION else ""
    seen: set[str] = set()
    ordered: list[dict[str, Any]] = []
    for publisher in VERTEX_PUBLISHERS:
        ids: list[str] = []
        try:
            ids = _list_publisher_models_for_host(primary, publisher, token, project_id)
        except urllib.error.HTTPError as err:
            if err.code == HTTP_STATUS_NOT_FOUND and fallback:
                try:
                    ids = _list_publisher_models_for_host(fallback, publisher, token, project_id)
                except Exception as ferr:  # noqa: BLE001
                    logger.warning("Vertex catalog fallback failed for %s (%s)", publisher, type(ferr).__name__)
            else:
                logger.warning("Vertex catalog HTTP %d for %s", err.code, publisher)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Vertex catalog failed for %s (%s)", publisher, type(exc).__name__)
        count = 0
        for model_id in sorted(ids, reverse=True):
            if model_id in seen:
                continue
            seen.add(model_id)
            ordered.append(_model_entry(model_id))
            count += 1
            if count >= MAX_MODELS_PER_PUBLISHER or len(ordered) >= MAX_DISCOVERED_MODELS:
                break
        if len(ordered) >= MAX_DISCOVERED_MODELS:
            return ordered
    return ordered


def discover_from_litellm_registry() -> list[dict[str, Any]]:
    try:
        import litellm

        cost_map = getattr(litellm, "model_cost", None) or {}
    except Exception:  # noqa: BLE001
        return []
    seen: set[str] = set()
    by_prefix: dict[str, list[dict[str, Any]]] = {p: [] for p in ALLOWED_MODEL_PREFIXES}
    for raw_key, info in sorted(cost_map.items(), reverse=True):
        if not isinstance(info, dict):
            continue
        if not str(info.get("litellm_provider") or "").startswith(VERTEX_PROVIDER):
            continue
        mode = str(info.get("mode") or "")
        if mode and mode != CHAT_MODE:
            continue
        model_id = str(raw_key).removeprefix(VERTEX_PROVIDER_PREFIX)
        if not is_chat_vertex_model(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        entry = _model_entry(model_id)
        if info.get("supports_reasoning") is True:
            entry["supports_reasoning"] = True
        low = model_id.lower()
        for p in ALLOWED_MODEL_PREFIXES:
            if low.startswith(p) and len(by_prefix[p]) < MAX_MODELS_PER_PUBLISHER:
                by_prefix[p].append(entry)
                break
    return [e for p in ALLOWED_MODEL_PREFIXES for e in by_prefix[p]][:MAX_DISCOVERED_MODELS]


def probe_vertex_model(
    model_id: str,
    project_id: str,
    location: str,
    access_token: str,
    universe_domain: str = DEFAULT_UNIVERSE_DOMAIN,
) -> bool:
    """Verify live Vertex AI endpoint access for model_id using the gateway's ADC."""
    host = _api_host(location, universe_domain)
    low = model_id.lower()
    if low.startswith(CLAUDE_PREFIX):
        url = f"https://{host}/{VERTEX_INFERENCE_API_VERSION}/projects/{project_id}/locations/{location}/publishers/anthropic/models/{model_id}:rawPredict"
        body = CLAUDE_PROBE_BODY
    else:
        url = f"https://{host}/{VERTEX_INFERENCE_API_VERSION}/projects/{project_id}/locations/{location}/publishers/google/models/{model_id}:generateContent"
        body = GEMINI_PROBE_BODY
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        USER_PROJECT_HEADER: project_id,
    }
    try:
        _urlopen_json(urllib.request.Request(url, data=body, headers=headers, method="POST"), PROBE_TIMEOUT_SECONDS)
        return True
    except Exception:  # noqa: BLE001
        return False


def verify_vertex_models(
    candidates: list[dict[str, Any]],
    project_id: str,
    location: str,
    access_token: str,
    universe_domain: str = DEFAULT_UNIVERSE_DOMAIN,
) -> list[dict[str, Any]]:
    """Concurrently probe candidates against Vertex AI and return only accessible ones."""
    if not candidates or not project_id or not access_token:
        return candidates
    verified: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=PROBE_CONCURRENCY) as pool:
        futures = [
            (entry, pool.submit(probe_vertex_model, entry["id"], project_id, location, access_token, universe_domain))
            for entry in candidates
        ]
        for entry, fut in futures:
            if fut.result():
                verified.append({**entry, "verified": True})
    return verified


class _DiscoveryCache:
    def __init__(self, ttl_seconds: float = DISCOVERY_CACHE_TTL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._ttl = ttl_seconds
        self._active_ttl = ttl_seconds
        self._cached_at = 0.0
        self._payload: dict[str, Any] | None = None

    def get_or_refresh(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if self._payload is not None and (now - self._cached_at) < self._active_ttl:
                return self._payload
            project_id = os.environ.get(VERTEX_PROJECT_ENV, "").strip()
            location = os.environ.get(VERTEX_LOCATION_ENV, DEFAULT_VERTEX_LOCATION).strip() or DEFAULT_VERTEX_LOCATION
            universe = os.environ.get(VERTEX_UNIVERSE_DOMAIN_ENV, DEFAULT_UNIVERSE_DOMAIN).strip() or DEFAULT_UNIVERSE_DOMAIN
            token = _get_gcp_access_token()
            models = fetch_vertex_publisher_models(project_id, location, universe, access_token=token) if token else []
            source = SOURCE_VERTEX_API
            if not models:
                models = discover_from_litellm_registry()
                source = SOURCE_LITELLM_REGISTRY if models else SOURCE_NONE
            if token and project_id and models:
                models = verify_vertex_models(models, project_id, location, token, universe)
            # Do not hold empty, failed, or unverified discovery results for the full 10m TTL.
            is_healthy = bool(models) and source != SOURCE_NONE and any(m.get("verified") for m in models)
            self._active_ttl = self._ttl if is_healthy else min(self._ttl, DISCOVERY_FAILURE_CACHE_TTL_SECONDS)
            self._payload = {"source": source, "location": location, "models": models}
            self._cached_at = time.monotonic()
            return self._payload

    def clear(self) -> None:
        with self._lock:
            self._payload = None
            self._cached_at = 0.0


_cache = _DiscoveryCache()


def get_vertex_models_payload() -> dict[str, Any]:
    return _cache.get_or_refresh()


class VertexModelDiscoveryCallback(CustomLogger):
    """No-op CustomLogger whose import registers GET /v1/vertex/models."""


def _register_route() -> None:
    try:
        from fastapi import Depends
        from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
        from litellm.proxy.proxy_server import app
    except ImportError:
        return
    if VERTEX_MODELS_ROUTE in {getattr(r, "path", "") for r in getattr(app, "routes", [])}:
        return

    @app.get(VERTEX_MODELS_ROUTE, dependencies=[Depends(user_api_key_auth)])
    def list_vertex_models() -> dict[str, Any]:
        return get_vertex_models_payload()

    logger.info("Registered Vertex AI discovery route %s", VERTEX_MODELS_ROUTE)


_configure_logging()
_register_route()
proxy_handler_instance = VertexModelDiscoveryCallback()
