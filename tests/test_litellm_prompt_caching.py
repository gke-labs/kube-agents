"""The gateway adds prompt-caching breakpoints for Anthropic-family models only.

LiteLLM turns `cache_control_injection_points` into Anthropic cache markers on
a Claude route, which is what they are for. On a Gemini route it turns the same
markers into Vertex explicit context caching: a cachedContents list before
every call and a create whenever the cached prefix is new, and a create Vertex holds past its request
credential's life fails the turn. So the chart renders the breakpoints for a
Claude model only: `anthropic`, `vertex_ai` with a `claude-` model name, and
`openrouter` with an `anthropic/claude-` one, which OpenRouter bills in full on
every call without them. The kustomize base keeps them in an anthropic overlay
that the anthropic provider selects. The render cases need `helm` and skip
without it.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_LITELLM = _REPO_ROOT / "k8s-operator" / "config" / "integrations" / "litellm"
_DEFAULT_SYSTEM_TTL = "1h"
_OVERLAY_TTL_VARIABLE = "LITELLM_SYSTEM_CACHE_TTL"


def _breakpoints(system_ttl: str) -> list[dict]:
    return [
        {"location": "message", "role": "system", "control": {"type": "ephemeral", "ttl": system_ttl}},
        {"location": "message", "index": -3},
        {"location": "message", "index": -1},
    ]


_BREAKPOINTS = _breakpoints(_DEFAULT_SYSTEM_TTL)
# OpenRouter's name for a Claude model: <vendor>/<model>.
_OPENROUTER_CLAUDE = "anthropic/claude-opus-5"
# Its alias for the newest model of a family: the same name behind a "~".
_OPENROUTER_CLAUDE_LATEST = "~anthropic/claude-opus-latest"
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


def _model_args(provider: str, model: str | None = None) -> list[str]:
    args = ["--set-string", f"litellm.modelProvider={provider}"]
    if model is not None:
        args += ["--set-string", f"litellm.modelDefaultName={model}"]
    return args


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class TestChartRender(unittest.TestCase):
    def _config(self, extra_args: list[str]) -> dict:
        proc = subprocess.run(_HELM_BASE_ARGS + extra_args, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        documents = [d for d in yaml.safe_load_all(proc.stdout) if d]
        configmap = next(d for d in documents if d["kind"] == "ConfigMap")
        return yaml.safe_load(configmap["data"]["config.yaml"])

    def test_claude_gets_the_breakpoints(self) -> None:
        for args in (
            _model_args("anthropic"),
            _model_args("vertex_ai", "claude-opus-5"),
            _model_args("openrouter", _OPENROUTER_CLAUDE),
            _model_args("openrouter", _OPENROUTER_CLAUDE_LATEST),
        ):
            with self.subTest(args=args):
                points = self._config(args)["router_settings"]["default_litellm_params"]["cache_control_injection_points"]
                self.assertEqual(points, _BREAKPOINTS)

    def test_the_system_ttl_is_a_value(self) -> None:
        for ttl in ("5m", "1h"):
            with self.subTest(ttl=ttl):
                args = _model_args("anthropic") + ["--set-string", f"litellm.promptCache.systemTTL={ttl}"]
                points = self._config(args)["router_settings"]["default_litellm_params"]["cache_control_injection_points"]
                self.assertEqual(points, _breakpoints(ttl))

    def test_the_schema_refuses_another_ttl(self) -> None:
        args = _model_args("anthropic") + ["--set-string", "litellm.promptCache.systemTTL=24h"]
        proc = subprocess.run(_HELM_BASE_ARGS + args, capture_output=True, text=True, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("systemTTL", proc.stderr)

    def test_gemini_and_the_rest_get_none(self) -> None:
        for args in (
            [],
            _model_args("gemini"),
            _model_args("vertex_ai"),
            _model_args("vertex_ai", "gemini-3.1-pro-preview"),
            _model_args("openai"),
            _model_args("openrouter", "google/gemini-3.8-flash"),
            _model_args("openrouter", "openai/gpt-5.4"),
            # The test is a prefix of the whole OpenRouter name: the vendor and
            # the model family both, at the start.
            _model_args("openrouter", "example/anthropic/claude-opus-5"),
            _model_args("openrouter", "anthropic/not-claude"),
            # A latest alias of another vendor, and a "~" anywhere but the start.
            _model_args("openrouter", "~google/gemini-flash-latest"),
            _model_args("openrouter", "anthropic/~claude-opus-latest"),
            # Another router's Claude names are not OpenRouter's.
            _model_args("azure", _OPENROUTER_CLAUDE),
        ):
            with self.subTest(args=args):
                self.assertNotIn("router_settings", self._config(args))

    def test_claude_behind_openrouter_is_cached_and_keeps_its_sampling_keys(self) -> None:
        # The caching gate and the drop's each hold a route the other lacks:
        # sap is dropped and not cached, and openrouter is cached and not
        # dropped, because OpenRouter answers temperature, top_p and top_k for
        # a Claude model. So this render gets the breakpoints without
        # additional_drop_params.
        config = self._config(_model_args("openrouter", _OPENROUTER_CLAUDE))
        points = config["router_settings"]["default_litellm_params"]["cache_control_injection_points"]
        self.assertEqual(points, _BREAKPOINTS)
        self.assertEqual(len(config["model_list"]), 3)
        for entry in config["model_list"]:
            self.assertEqual(entry["litellm_params"]["model"], f"openrouter/{_OPENROUTER_CLAUDE}", entry["model_name"])
            self.assertNotIn("additional_drop_params", entry["litellm_params"], entry["model_name"])

    def test_the_breakpoints_sit_beside_a_fallback_and_a_budget(self) -> None:
        # router_settings is one block with five other tenants; the caching
        # gate must add to it, not replace it, on the openrouter route too.
        config = self._config(
            _model_args("openrouter", _OPENROUTER_CLAUDE)
            + ["--set-string", "litellm.fallback.reasoningEffort=low", "--set", "litellm.budget.usd=5"]
        )
        router = config["router_settings"]
        self.assertEqual(router["default_litellm_params"]["cache_control_injection_points"], _BREAKPOINTS)
        self.assertIn("fallbacks", router)
        self.assertIn("openrouter", router["provider_budget_config"])
        # The fallback alias is a fourth model_list entry with its own
        # litellm_params, and it keeps the sampling keys like the other three.
        fallback = f"{_OPENROUTER_CLAUDE}-low"
        self.assertIn({"model-default": [fallback]}, router["fallbacks"])
        params = {entry["model_name"]: entry["litellm_params"] for entry in config["model_list"]}
        self.assertEqual(len(params), 4)
        self.assertEqual(params[fallback]["model"], f"openrouter/{_OPENROUTER_CLAUDE}")
        self.assertNotIn("additional_drop_params", params[fallback])


class TestKustomize(unittest.TestCase):
    def _config(self, path: pathlib.Path) -> dict:
        return yaml.safe_load(path.read_text())

    def test_the_base_carries_no_breakpoints(self) -> None:
        self.assertNotIn("router_settings", self._config(_LITELLM / "base" / "config.yaml"))

    def test_the_anthropic_overlay_is_the_base_plus_the_breakpoints(self) -> None:
        base = self._config(_LITELLM / "base" / "config.yaml")
        overlay = self._config(_LITELLM / "overlays" / "anthropic" / "config.yaml")
        points = overlay.pop("router_settings")["default_litellm_params"]["cache_control_injection_points"]
        self.assertEqual(points, _breakpoints(f"${{{_OVERLAY_TTL_VARIABLE}}}"))
        self.assertEqual(overlay, base)

    def test_the_overlay_ttl_defaults_to_the_chart_default_and_is_substituted(self) -> None:
        makefile = (_REPO_ROOT / "k8s-operator" / "Makefile").read_text()
        self.assertIn(f"{_OVERLAY_TTL_VARIABLE} ?= {_DEFAULT_SYSTEM_TTL}", makefile)
        self.assertIn(f"export {_OVERLAY_TTL_VARIABLE}", makefile)
        litellm_vars = next(line for line in makefile.splitlines() if line.startswith("LITELLM_VARS ="))
        self.assertIn(f"$${_OVERLAY_TTL_VARIABLE}", litellm_vars)
        values = yaml.safe_load((_CHART / "values.yaml").read_text())
        self.assertEqual(values["litellm"]["promptCache"]["systemTTL"], _DEFAULT_SYSTEM_TTL)

    def test_the_anthropic_overlay_merges_its_config_over_the_base(self) -> None:
        kustomization = self._config(_LITELLM / "overlays" / "anthropic" / "kustomization.yaml")
        self.assertIn("../../base", kustomization["resources"])
        generator = next(g for g in kustomization["configMapGenerator"] if g["name"] == "litellm-config")
        self.assertEqual(generator["behavior"], "merge")
        self.assertEqual(generator["files"], ["config.yaml"])

    @unittest.skipUnless(shutil.which("kubectl"), "kubectl is not installed")
    def test_the_built_anthropic_overlay_keeps_the_base_keys_and_mount(self) -> None:
        proc = subprocess.run(
            ["kubectl", "kustomize", str(_LITELLM / "overlays" / "anthropic")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        documents = [d for d in yaml.safe_load_all(proc.stdout) if d]
        configmap = next(d for d in documents if d["kind"] == "ConfigMap")
        self.assertEqual(
            sorted(configmap["data"]), ["config.yaml", "litellm_caller_auth.py", "litellm_thinking_replay_callback.py"]
        )
        self.assertIn("router_settings", yaml.safe_load(configmap["data"]["config.yaml"]))
        deployment = next(d for d in documents if d["kind"] == "Deployment")
        volumes = {v["name"]: v for v in deployment["spec"]["template"]["spec"]["volumes"]}
        self.assertEqual(volumes["config-volume"]["configMap"]["name"], configmap["metadata"]["name"])

    def test_only_the_anthropic_provider_selects_it(self) -> None:
        providers = json.loads((_LITELLM / "providers.json").read_text())["providers"]
        overlays = {p["id"]: p["overlay"] for p in providers}
        self.assertEqual(overlays["anthropic"], "anthropic")
        self.assertEqual([p for p, o in overlays.items() if o == "anthropic"], ["anthropic"])
        makefile = (_REPO_ROOT / "k8s-operator" / "Makefile").read_text()
        branches = [line for line in makefile.splitlines() if '"$$MODEL_PROVIDER" = "anthropic"' in line]
        self.assertEqual(len(branches), 2)
        for line in makefile.splitlines():
            if "litellm/overlays/anthropic" in line:
                self.assertIn("$(KUSTOMIZE) build", line)
        self.assertEqual(makefile.count("config/integrations/litellm/overlays/anthropic"), 2)


if __name__ == "__main__":
    unittest.main()
