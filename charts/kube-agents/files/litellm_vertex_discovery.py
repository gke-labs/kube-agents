"""Discover Vertex AI publisher models available to the inference gateway.

The Web Console runs under its own Kubernetes ServiceAccount with no Google
Cloud identity. Only the LiteLLM gateway holds the Vertex AI Workload Identity
(or service-account key Secret) and ``VERTEXAI_PROJECT`` / ``VERTEXAI_LOCATION``
environment variables.

When the chart renders LiteLLM for ``vertex_ai`` with the Web Console enabled,
this module is mounted beside ``config.yaml`` and loaded through
``litellm_settings.callbacks``. At import time it registers a read-only
``GET /v1/vertex/models`` route on LiteLLM's FastAPI application (gated by
LiteLLM's ``user_api_key_auth`` and ``litellm_caller_auth``).

Discovery order:

1. Query Vertex AI Model Garden ``ListPublisherModels`` for the ``google`` and
   ``anthropic`` publishers using ``google.auth.default()`` credentials, with
   an in-process TTL cache so repeated Web Console loads do not fan out to
   Vertex AI. When ``VERTEXAI_LOCATION`` is ``global`` and the global host
   returns 404 for the catalog endpoint, fall back to ``us-central1`` for
   listing while keeping the configured location for inference.
2. If the live Model Garden API call is unavailable or returns no chat models
   (for example under a restricted VPC-SC perimeter or missing catalog
   permission), fall back to LiteLLM's bundled ``model_cost`` registry filtered
   to ``vertex_ai`` chat models.

The response never includes ``VERTEXAI_PROJECT`` so installs using
``litellm.vertex.projectSecretRef`` keep the project identifier out of API
responses.
"""

from __future__ import annotations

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
VERTEX_COST_PROVIDER_PREFIX = "vertex_ai"
VERTEX_PROJECT_ENV = "VERTEXAI_PROJECT"
VERTEX_LOCATION_ENV = "VERTEXAI_LOCATION"
VERTEX_UNIVERSE_DOMAIN_ENV = "GOOGLE_CLOUD_UNIVERSE_DOMAIN"
DEFAULT_VERTEX_LOCATION = "global"
DEFAULT_UNIVERSE_DOMAIN = "googleapis.com"
REGIONAL_CATALOG_FALLBACK_LOCATION = "us-central1"
VERTEX_AUTH_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
VERTEX_API_VERSION = "v1beta1"
VERTEX_PUBLISHERS = ("google", "anthropic")
DISCOVERY_PAGE_SIZE = 200
DISCOVERY_MAX_PAGES = 5
DISCOVERY_HTTP_TIMEOUT_SECONDS = 8.0
DISCOVERY_CACHE_TTL_SECONDS = 600.0
MAX_MODELS_PER_PUBLISHER = 15
MAX_DISCOVERED_MODELS = 30
SOURCE_VERTEX_API = "vertex_ai_api"
SOURCE_LITELLM_REGISTRY = "litellm_registry"
SOURCE_NONE = "none"
HTTP_STATUS_NOT_FOUND = 404

# Chat-capable model prefixes on Vertex AI Model Garden.
ALLOWED_MODEL_PREFIXES = ("gemini-", "claude-")
# Non-chat or specialized model markers excluded from the Web Console chat picker.
EXCLUDED_MODEL_MARKERS = (
    "embedding",
    "imagen",
    "veo",
    "tts",
    "audio",
    "live",
    "vision",
    "image",
    "robotics",
    "computer-use",
    "deep-research",
    "aqa",
    "bisheng",
    "customtools",
    "medlm",
)
# Legacy Gemini generations that do not support reasoning configuration.
NON_REASONING_GEMINI_PREFIXES = ("gemini-1.", "gemini-2.0-")
GEMINI_PREFIX = "gemini-"
CHAT_MODE = "chat"
USER_PROJECT_HEADER = "x-goog-user-project"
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
    """Return whether ``model_id`` is a chat-capable Gemini or Claude model."""
    normalized = model_id.strip().lower()
    if not normalized or "*" in normalized or "/" in normalized:
        return False
    if not any(normalized.startswith(prefix) for prefix in ALLOWED_MODEL_PREFIXES):
        return False
    return not any(marker in normalized for marker in EXCLUDED_MODEL_MARKERS)


def supports_reasoning(model_id: str) -> bool:
    """Return whether ``model_id`` supports reasoning/thinking configuration."""
    normalized = model_id.strip().lower()
    if not normalized.startswith(GEMINI_PREFIX):
        return False
    return not any(normalized.startswith(prefix) for prefix in NON_REASONING_GEMINI_PREFIXES)


def _model_entry(model_id: str) -> dict[str, Any]:
    return {
        "id": model_id,
        "provider": VERTEX_PROVIDER,
        "model_target": f"{VERTEX_PROVIDER_PREFIX}{model_id}",
        "supports_reasoning": supports_reasoning(model_id),
    }


def _api_host(location: str, universe_domain: str) -> str:
    if location == DEFAULT_VERTEX_LOCATION:
        return f"aiplatform.{universe_domain}"
    return f"{location}-aiplatform.{universe_domain}"


def _get_gcp_access_token() -> str | None:
    """Obtain an OAuth2 access token from ADC / Workload Identity."""
    try:
        import google.auth
        from google.auth.transport.requests import Request
    except ImportError:
        logger.debug("google-auth is not installed; skipping live Vertex AI catalog fetch")
        return None
    try:
        creds, _ = google.auth.default(scopes=list(VERTEX_AUTH_SCOPES))
        creds.refresh(Request())
        return getattr(creds, "token", None) or None
    except Exception as exc:  # noqa: BLE001 - fall back to bundled registry on any ADC failure
        logger.warning("Vertex AI ADC token acquisition failed (%s); falling back to LiteLLM registry", type(exc).__name__)
        return None


def _fetch_publisher_page(
    host: str,
    publisher: str,
    access_token: str,
    project_id: str,
    page_token: str,
) -> dict[str, Any]:
    params: dict[str, Any] = {"pageSize": DISCOVERY_PAGE_SIZE}
    if page_token:
        params["pageToken"] = page_token
    query = urllib.parse.urlencode(params)
    url = f"https://{host}/{VERTEX_API_VERSION}/publishers/{publisher}/models?{query}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    if project_id:
        headers[USER_PROJECT_HEADER] = project_id
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=DISCOVERY_HTTP_TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _list_publisher_models_for_host(
    host: str,
    publisher: str,
    access_token: str,
    project_id: str,
) -> list[str]:
    found: list[str] = []
    page_token = ""
    for _ in range(DISCOVERY_MAX_PAGES):
        data = _fetch_publisher_page(host, publisher, access_token, project_id, page_token)
        for item in data.get("publisherModels") or []:
            if not isinstance(item, dict):
                continue
            raw_name = str(item.get("name") or "")
            # Format: publishers/{publisher}/models/{model_id}
            model_id = raw_name.rsplit("/", 1)[-1].strip()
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
) -> list[dict[str, Any]]:
    """Query Vertex AI Model Garden publisher catalogs using the gateway's ADC."""
    access_token = _get_gcp_access_token()
    if not access_token:
        return []
    primary_host = _api_host(location, universe_domain)
    fallback_host = (
        _api_host(REGIONAL_CATALOG_FALLBACK_LOCATION, universe_domain)
        if location == DEFAULT_VERTEX_LOCATION
        else ""
    )

    seen: set[str] = set()
    ordered: list[dict[str, Any]] = []
    for publisher in VERTEX_PUBLISHERS:
        ids: list[str] = []
        try:
            ids = _list_publisher_models_for_host(primary_host, publisher, access_token, project_id)
        except urllib.error.HTTPError as err:
            if err.code == HTTP_STATUS_NOT_FOUND and fallback_host:
                try:
                    ids = _list_publisher_models_for_host(fallback_host, publisher, access_token, project_id)
                except Exception as fallback_err:  # noqa: BLE001 - best-effort per publisher
                    logger.warning(
                        "Vertex AI catalog fetch failed for publisher %s on %s (%s)",
                        publisher,
                        fallback_host,
                        type(fallback_err).__name__,
                    )
            else:
                logger.warning(
                    "Vertex AI catalog fetch returned HTTP %d for publisher %s on %s",
                    err.code,
                    publisher,
                    primary_host,
                )
        except Exception as exc:  # noqa: BLE001 - best-effort per publisher
            logger.warning(
                "Vertex AI catalog fetch failed for publisher %s on %s (%s)",
                publisher,
                primary_host,
                type(exc).__name__,
            )
        publisher_count = 0
        for model_id in sorted(ids, reverse=True):
            if model_id in seen:
                continue
            seen.add(model_id)
            ordered.append(_model_entry(model_id))
            publisher_count += 1
            if publisher_count >= MAX_MODELS_PER_PUBLISHER or len(ordered) >= MAX_DISCOVERED_MODELS:
                break
        if len(ordered) >= MAX_DISCOVERED_MODELS:
            return ordered
    return ordered


def discover_from_litellm_registry() -> list[dict[str, Any]]:
    """Fallback: list Vertex AI chat models known to LiteLLM's bundled cost map."""
    try:
        import litellm

        cost_map = getattr(litellm, "model_cost", None) or {}
    except Exception:  # noqa: BLE001 - litellm may not be importable in isolated tests
        return []

    seen: set[str] = set()
    by_prefix: dict[str, list[dict[str, Any]]] = {prefix: [] for prefix in ALLOWED_MODEL_PREFIXES}
    for raw_key, info in sorted(cost_map.items(), reverse=True):
        if not isinstance(info, dict):
            continue
        provider = str(info.get("litellm_provider") or "")
        if not provider.startswith(VERTEX_COST_PROVIDER_PREFIX):
            continue
        mode = str(info.get("mode") or "")
        if mode and mode != CHAT_MODE:
            continue
        model_id = str(raw_key)
        if model_id.startswith(VERTEX_PROVIDER_PREFIX):
            model_id = model_id[len(VERTEX_PROVIDER_PREFIX) :]
        if not is_chat_vertex_model(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        entry = _model_entry(model_id)
        if info.get("supports_reasoning") is True:
            entry["supports_reasoning"] = True
        normalized = model_id.lower()
        for prefix in ALLOWED_MODEL_PREFIXES:
            if normalized.startswith(prefix) and len(by_prefix[prefix]) < MAX_MODELS_PER_PUBLISHER:
                by_prefix[prefix].append(entry)
                break

    ordered: list[dict[str, Any]] = []
    for prefix in ALLOWED_MODEL_PREFIXES:
        for entry in by_prefix[prefix]:
            ordered.append(entry)
            if len(ordered) >= MAX_DISCOVERED_MODELS:
                return ordered
    return ordered


class _DiscoveryCache:
    """Thread-safe TTL cache for discovered Vertex AI publisher models."""

    def __init__(self, ttl_seconds: float = DISCOVERY_CACHE_TTL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._ttl_seconds = ttl_seconds
        self._cached_at = 0.0
        self._payload: dict[str, Any] | None = None

    def get_or_refresh(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if self._payload is not None and (now - self._cached_at) < self._ttl_seconds:
                return self._payload

        project_id = os.environ.get(VERTEX_PROJECT_ENV, "").strip()
        location = os.environ.get(VERTEX_LOCATION_ENV, DEFAULT_VERTEX_LOCATION).strip() or DEFAULT_VERTEX_LOCATION
        universe = os.environ.get(VERTEX_UNIVERSE_DOMAIN_ENV, DEFAULT_UNIVERSE_DOMAIN).strip() or DEFAULT_UNIVERSE_DOMAIN

        models = fetch_vertex_publisher_models(project_id, location, universe)
        source = SOURCE_VERTEX_API
        if not models:
            models = discover_from_litellm_registry()
            source = SOURCE_LITELLM_REGISTRY if models else SOURCE_NONE

        payload: dict[str, Any] = {
            "source": source,
            "location": location,
            "models": models,
        }
        with self._lock:
            self._payload = payload
            self._cached_at = time.monotonic()
        return payload

    def clear(self) -> None:
        with self._lock:
            self._payload = None
            self._cached_at = 0.0


_cache = _DiscoveryCache()


def get_vertex_models_payload() -> dict[str, Any]:
    """Return the cached or freshly discovered Vertex AI models payload."""
    return _cache.get_or_refresh()


class VertexModelDiscoveryCallback(CustomLogger):
    """No-op CustomLogger whose import registers the Vertex discovery route."""


def _register_route() -> None:
    """Attach GET /v1/vertex/models to LiteLLM's FastAPI app when running in proxy mode."""
    try:
        from fastapi import Depends
        from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
        from litellm.proxy.proxy_server import app
    except ImportError:
        logger.debug("LiteLLM proxy server is not loaded; skipping %s registration", VERTEX_MODELS_ROUTE)
        return

    existing_paths = {getattr(route, "path", "") for route in getattr(app, "routes", [])}
    if VERTEX_MODELS_ROUTE in existing_paths:
        return

    @app.get(VERTEX_MODELS_ROUTE, dependencies=[Depends(user_api_key_auth)])
    def list_vertex_models() -> dict[str, Any]:
        # Synchronous handler so FastAPI dispatches blocking ADC/HTTP catalog
        # fetches to its worker threadpool instead of blocking the event loop.
        return get_vertex_models_payload()

    logger.info("Registered Vertex AI model discovery route %s", VERTEX_MODELS_ROUTE)


_configure_logging()
_register_route()
proxy_handler_instance = VertexModelDiscoveryCallback()
