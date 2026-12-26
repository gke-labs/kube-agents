"""Vertex AI dynamic model discovery hook and Helm chart wiring.

Verifies `charts/kube-agents/files/litellm_vertex_discovery.py` (chat model
filtering, live Vertex AI publisher catalog fetch with global->regional
fallback, bundled LiteLLM registry fallback, TTL caching, and no project ID
leakage) and that the Helm chart wires the hook and `vertex_ai/*` wildcard
route only when `litellm.modelProvider=vertex_ai` and `webConsole.enabled=true`.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import types
import unittest
import urllib.error
from typing import Any
from unittest import mock

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_HOOK_FILE = _CHART / "files" / "litellm_vertex_discovery.py"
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


def _load_module():
    """Import litellm_vertex_discovery.py with minimal stand-in litellm modules."""
    saved = {name: sys.modules.get(name) for name in ("litellm", "litellm.integrations", "litellm.integrations.custom_logger")}
    try:
        litellm_mod = types.ModuleType("litellm")
        litellm_mod.model_cost = {}  # type: ignore[attr-defined]
        integrations_mod = types.ModuleType("litellm.integrations")
        custom_logger_mod = types.ModuleType("litellm.integrations.custom_logger")

        class _CustomLogger:
            pass

        custom_logger_mod.CustomLogger = _CustomLogger  # type: ignore[attr-defined]
        sys.modules["litellm"] = litellm_mod
        sys.modules["litellm.integrations"] = integrations_mod
        sys.modules["litellm.integrations.custom_logger"] = custom_logger_mod

        spec = importlib.util.spec_from_file_location("litellm_vertex_discovery_testmod", _HOOK_FILE)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, litellm_mod
    finally:
        for name, prev in saved.items():
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


class TestModelFiltering(unittest.TestCase):
    def test_chat_model_filter_keeps_gemini_and_claude_chat_models(self) -> None:
        mod, _ = _load_module()
        for allowed in (
            "gemini-3.8-flash",
            "gemini-3.1-pro-preview",
            "gemini-2.5-pro",
            "gemini-2.5-flash-lite",
            "claude-opus-5",
            "claude-sonnet-4-5@20250929",
        ):
            with self.subTest(model=allowed):
                self.assertTrue(mod.is_chat_vertex_model(allowed))

        for excluded in (
            "",
            "vertex_ai/*",
            "publishers/google/models/gemini-2.5-pro",
            "text-embedding-005",
            "imagen-3.0-generate-002",
            "veo-2.0-generate-001",
            "gemini-2.5-flash-preview-tts",
            "gemini-live-2.5-flash",
            "gemini-2.5-flash-image-preview",
            "gemini-2.5-computer-use-preview",
            "llama-3-70b",
        ):
            with self.subTest(model=excluded):
                self.assertFalse(mod.is_chat_vertex_model(excluded))

    def test_supports_reasoning_matches_modern_gemini(self) -> None:
        mod, _ = _load_module()
        self.assertTrue(mod.supports_reasoning("gemini-2.5-pro"))
        self.assertTrue(mod.supports_reasoning("gemini-3.8-flash"))
        self.assertFalse(mod.supports_reasoning("gemini-2.0-flash"))
        self.assertFalse(mod.supports_reasoning("gemini-1.5-pro"))
        self.assertFalse(mod.supports_reasoning("claude-opus-5"))


class TestDiscoveryAndCaching(unittest.TestCase):
    def test_live_api_discovery_falls_back_from_global_404_and_caches(self) -> None:
        mod, _ = _load_module()
        mod._cache.clear()
        calls: list[str] = []

        def fake_urlopen(req, timeout=None):
            url = req.full_url
            calls.append(url)
            if req.get_method() == "GET" and url.startswith("https://aiplatform.googleapis.com/"):
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
            if "/publishers/google/models" in url and req.get_method() == "GET":
                body = {
                    "publisherModels": [
                        {"name": "publishers/google/models/gemini-2.5-pro"},
                        {"name": "publishers/google/models/gemini-2.5-flash-tts"},
                        {"name": "publishers/google/models/gemini-3.8-flash"},
                    ]
                }
            elif "/publishers/anthropic/models" in url and req.get_method() == "GET":
                body = {
                    "publisherModels": [
                        {"name": "publishers/anthropic/models/claude-opus-5"},
                    ]
                }
            elif ":generateContent" in url:
                body = {"candidates": [{"content": {"parts": [{"text": "pong"}]}}]}
            elif ":rawPredict" in url:
                raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b""))
            else:
                body = {}
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps(body).encode("utf-8")
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        env = {"VERTEXAI_PROJECT": "hidden-project-id", "VERTEXAI_LOCATION": "global"}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(mod, "_get_gcp_access_token", return_value="tok-123"), \
             mock.patch.object(mod.urllib.request, "urlopen", side_effect=fake_urlopen):
            first = mod.get_vertex_models_payload()
            second = mod.get_vertex_models_payload()

        self.assertEqual(first["source"], "vertex_ai_api")
        self.assertNotIn("project", first)
        self.assertNotIn("hidden-project-id", json.dumps(first))
        ids = [m["id"] for m in first["models"]]
        # claude-opus-5 returned 403 on live probe and is excluded; verified Gemini models remain.
        self.assertEqual(ids, ["gemini-3.8-flash", "gemini-2.5-pro"])
        self.assertTrue(all(m["verified"] for m in first["models"]))
        self.assertEqual(first, second)
        # Second call served from cache: 4 catalog calls + 3 live probe calls = 7 total.
        self.assertEqual(len(calls), 7)

    def test_falls_back_to_litellm_model_cost_when_adc_unavailable(self) -> None:
        mod, litellm_mod = _load_module()
        mod._cache.clear()
        litellm_mod.model_cost = {
            "vertex_ai/gemini-2.5-pro": {"litellm_provider": "vertex_ai-language-models", "mode": "chat", "supports_reasoning": True},
            "vertex_ai/text-embedding-005": {"litellm_provider": "vertex_ai-embedding-models", "mode": "embedding"},
            "openai/gpt-5.4": {"litellm_provider": "openai", "mode": "chat"},
            "claude-opus-5": {"litellm_provider": "vertex_ai-anthropic_models", "mode": "chat"},
        }
        with mock.patch.dict(sys.modules, {"litellm": litellm_mod}), \
             mock.patch.object(mod, "_get_gcp_access_token", return_value=None):
            payload = mod.get_vertex_models_payload()

        self.assertEqual(payload["source"], "litellm_registry")
        ids = [m["id"] for m in payload["models"]]
        self.assertEqual(ids, ["gemini-2.5-pro", "claude-opus-5"])

    def test_pagination_403_non_fallback_and_per_publisher_cap(self) -> None:
        mod, _ = _load_module()
        mod._cache.clear()
        calls: list[str] = []

        def fake_urlopen(req, timeout=None):
            url = req.full_url
            calls.append(url)
            if "/publishers/google/models" in url and req.get_method() == "GET":
                if "pageToken=p2" in url:
                    body = {
                        "publisherModels": [
                            {"name": f"publishers/google/models/gemini-3.{i}-flash"}
                            for i in range(20)
                        ]
                    }
                else:
                    body = {
                        "publisherModels": [
                            {"name": "publishers/google/models/gemini-2.5-pro"},
                        ],
                        "nextPageToken": "p2",
                    }
            elif "/publishers/anthropic/models" in url and req.get_method() == "GET":
                body = {
                    "publisherModels": [
                        {"name": "publishers/anthropic/models/claude-opus-5"},
                    ]
                }
            else:
                body = {"ok": True}
            resp = mock.MagicMock()
            resp.read.return_value = json.dumps(body).encode("utf-8")
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        env = {"VERTEXAI_PROJECT": "p", "VERTEXAI_LOCATION": "us-central1"}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(mod, "_get_gcp_access_token", return_value="tok-123"), \
             mock.patch.object(mod.urllib.request, "urlopen", side_effect=fake_urlopen):
            payload = mod.get_vertex_models_payload()

        ids = [m["id"] for m in payload["models"]]
        # Google is capped at MAX_MODELS_PER_PUBLISHER (15) so Anthropic is never starved.
        self.assertIn("claude-opus-5", ids)
        self.assertEqual(len([m for m in ids if m.startswith("gemini-")]), mod.MAX_MODELS_PER_PUBLISHER)
        self.assertTrue(any("pageToken=p2" in u for u in calls))

        # A 403 on global does NOT fall back to us-central1.
        mod._cache.clear()
        forbidden_calls: list[str] = []

        def fake_forbidden(req, timeout=None):
            forbidden_calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b""))

        with mock.patch.dict(os.environ, {"VERTEXAI_LOCATION": "global"}, clear=False), \
             mock.patch.object(mod, "_get_gcp_access_token", return_value="tok-123"), \
             mock.patch.object(mod.urllib.request, "urlopen", side_effect=fake_forbidden):
            mod.fetch_vertex_publisher_models("p", "global")
        self.assertEqual(len(forbidden_calls), 2)
        self.assertTrue(all("us-central1" not in u for u in forbidden_calls))

    def test_register_route_wires_sync_handler_with_auth_dependency(self) -> None:
        mod, _ = _load_module()
        import inspect

        registered: list[tuple[str, Any, Any]] = []

        class _FakeApp:
            routes: list[Any] = []

            def get(self, path, dependencies=None):
                def _decorator(fn):
                    registered.append((path, dependencies, fn))
                    return fn
                return _decorator

        fake_app = _FakeApp()
        fake_auth = object()
        proxy_mod = types.ModuleType("litellm.proxy")
        proxy_server_mod = types.ModuleType("litellm.proxy.proxy_server")
        proxy_server_mod.app = fake_app  # type: ignore[attr-defined]
        auth_pkg = types.ModuleType("litellm.proxy.auth")
        auth_mod = types.ModuleType("litellm.proxy.auth.user_api_key_auth")
        auth_mod.user_api_key_auth = fake_auth  # type: ignore[attr-defined]

        with mock.patch.dict(
            sys.modules,
            {
                "litellm.proxy": proxy_mod,
                "litellm.proxy.proxy_server": proxy_server_mod,
                "litellm.proxy.auth": auth_pkg,
                "litellm.proxy.auth.user_api_key_auth": auth_mod,
            },
        ):
            mod._register_route()

        self.assertEqual(len(registered), 1)
        path, deps, handler = registered[0]
        self.assertEqual(path, "/v1/vertex/models")
        self.assertEqual(len(deps), 1)
        self.assertIs(deps[0].dependency, fake_auth)
        self.assertFalse(inspect.iscoroutinefunction(handler))


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class TestChartWiring(unittest.TestCase):
    def _render(self, extra_args: list[str]) -> tuple[dict, dict]:
        proc = subprocess.run(_HELM_BASE_ARGS + extra_args, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
        cm = next(d for d in docs if d["kind"] == "ConfigMap")
        dep = next(d for d in docs if d["kind"] == "Deployment")
        return cm, dep

    def test_vertex_with_web_console_renders_discovery_hook_without_wildcard(self) -> None:
        cm, dep = self._render([
            "--set-string", "litellm.modelProvider=vertex_ai",
            "--set", "webConsole.enabled=true",
        ])
        config = yaml.safe_load(cm["data"]["config.yaml"])
        names = [e["model_name"] for e in config["model_list"]]
        # No vertex_ai/* wildcard route: access probing happens inside the discovery hook.
        self.assertNotIn("vertex_ai/*", names)
        self.assertIn("litellm_vertex_discovery.proxy_handler_instance", config["litellm_settings"]["callbacks"])
        self.assertIn("litellm_vertex_discovery.py", cm["data"])
        mounts = {m["mountPath"]: m.get("subPath") for m in dep["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]}
        self.assertEqual(mounts.get("/app/litellm_vertex_discovery.py"), "litellm_vertex_discovery.py")

    def test_default_vertex_without_web_console_renders_no_wildcard_or_hook(self) -> None:
        cm, dep = self._render(["--set-string", "litellm.modelProvider=vertex_ai"])
        config = yaml.safe_load(cm["data"]["config.yaml"])
        names = [e["model_name"] for e in config["model_list"]]
        self.assertNotIn("vertex_ai/*", names)
        self.assertNotIn("litellm_vertex_discovery.proxy_handler_instance", config["litellm_settings"]["callbacks"])
        self.assertNotIn("litellm_vertex_discovery.py", cm["data"])
        mounts = {m["mountPath"] for m in dep["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]}
        self.assertNotIn("/app/litellm_vertex_discovery.py", mounts)

    def test_non_vertex_with_web_console_renders_no_vertex_discovery(self) -> None:
        cm, _ = self._render([
            "--set-string", "litellm.modelProvider=gemini",
            "--set", "webConsole.enabled=true",
        ])
        config = yaml.safe_load(cm["data"]["config.yaml"])
        names = [e["model_name"] for e in config["model_list"]]
        self.assertNotIn("vertex_ai/*", names)
        self.assertNotIn("litellm_vertex_discovery.py", cm["data"])

    def test_discovery_hook_source_feeds_the_rollout_checksum(self) -> None:
        template = (_CHART / "templates" / "litellm.yaml").read_text()
        self.assertIn("$vertexDiscoverySource", template.split("$checksumInput :=")[1].splitlines()[0])



    def test_discovery_cache_uses_short_ttl_on_failure_or_unverified(self) -> None:
        mod, _ = _load_module()
        cache = mod._DiscoveryCache(ttl_seconds=600.0)
        with (
            mock.patch.object(mod, "_get_gcp_access_token", return_value=""),
            mock.patch.object(mod, "discover_from_litellm_registry", return_value=[]),
        ):
            payload = cache.get_or_refresh()
        self.assertEqual(payload["source"], mod.SOURCE_NONE)
        self.assertEqual(cache._active_ttl, mod.DISCOVERY_FAILURE_CACHE_TTL_SECONDS)

if __name__ == "__main__":
    unittest.main()
