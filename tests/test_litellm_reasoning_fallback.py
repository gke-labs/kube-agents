"""LiteLLM fallback alias, dropParams, and Vertex inputs from a Secret.

All of these are off by default and must stay invisible when unset: the
ConfigMap and its rollout checksum are byte-identical to a render without the
keys, so an existing install does not roll on upgrade. Set, they must render
the shape the gateway reads (router_settings fallbacks, drop_params) and the
pod spec a service-account key needs. The render cases need `helm` and skip
without it, as `test_litellm_max_tokens.py`'s do.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_MODEL = "gemini-3.8-flash"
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
_VERTEX_VALUES = f"""
litellm:
  modelProvider: vertex_ai
  modelDefaultName: {_MODEL}
  vertex:
    location: global
"""
_LAB_VALUES = f"""
litellm:
  modelProvider: vertex_ai
  modelDefaultName: {_MODEL}
  dropParams: true
  fallback:
    reasoningEffort: low
    timeoutSeconds: 120
    numRetries: 1
  vertex:
    location: global
    credentialsSecretRef:
      name: platform-agent-secrets
      key: VERTEX_SA_JSON
    projectSecretRef:
      name: platform-agent-secrets
      key: VERTEX_PROJECT_ID
"""


def _render(values_text: str | None = None, extra_args: list[str] | None = None):
    command = list(_HELM_BASE_ARGS)
    values_path = None
    if values_text is not None:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
            handle.write(values_text)
            values_path = handle.name
        command += ["-f", values_path]
    command += extra_args or []
    try:
        return subprocess.run(command, capture_output=True, text=True, check=False)
    finally:
        if values_path:
            os.unlink(values_path)


def _fallback_routes(config: dict) -> list[tuple[str, str, str]]:
    """(setting, alias, target) for every fallback a rendered config names.

    LiteLLM's router takes each fallback setting from router_settings or, as a
    module attribute, from litellm_settings: fallbacks, context_window_fallbacks
    and content_policy_fallbacks as a list of {alias: [targets]}, where the
    alias "*" means every alias, and default_fallbacks as a list of targets for
    every alias. Any list under a key naming a fallback counts, so a setting
    LiteLLM adds later is read too.
    """
    aliases = [entry["model_name"] for entry in config["model_list"]]
    routes = []
    for section in ("router_settings", "litellm_settings"):
        for setting, value in (config.get(section) or {}).items():
            if "fallback" not in setting or not isinstance(value, list):
                continue
            for item in value:
                pairs = item.items() if isinstance(item, dict) else [("*", [item])]
                for alias, targets in pairs:
                    sources = aliases if alias == "*" else [alias]
                    routes += [(setting, s, t) for t in targets for s in sources if s != t]
    return routes


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class ReasoningFallbackRenderTest(unittest.TestCase):
    def _documents(self, values_text: str | None = None, extra_args: list[str] | None = None):
        proc = _render(values_text, extra_args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        documents = [d for d in yaml.safe_load_all(proc.stdout) if d]
        by_kind = {d["kind"]: d for d in documents if d["kind"] in ("ConfigMap", "Deployment")}
        return by_kind["ConfigMap"], by_kind["Deployment"]

    def _fails(self, values_text: str, needle: str) -> None:
        proc = _render(values_text)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn(needle, proc.stderr)

    @staticmethod
    def _config(configmap: dict) -> dict:
        return yaml.safe_load(configmap["data"]["config.yaml"])

    @staticmethod
    def _checksum(deployment: dict) -> str:
        return deployment["spec"]["template"]["metadata"]["annotations"]["checksum/config"]

    @staticmethod
    def _container(deployment: dict) -> dict:
        return deployment["spec"]["template"]["spec"]["containers"][0]

    def test_unset_and_empty_values_leave_the_configmap_and_checksum_alone(self) -> None:
        unset_cm, unset_deploy = self._documents()
        explicit = """
litellm:
  dropParams: false
  fallback: {modelName: "", reasoningEffort: "", timeoutSeconds: 0, numRetries: 0, retryAfterSeconds: 0}
"""
        empty_cm, empty_deploy = self._documents(explicit)
        self.assertEqual(unset_cm["data"], empty_cm["data"])
        self.assertEqual(self._checksum(unset_deploy), self._checksum(empty_deploy))
        text = unset_cm["data"]["config.yaml"]
        for key in ("reasoning_effort", "drop_params", "fallbacks", "num_retries", "timeout", "retry_after", "router_settings"):
            self.assertNotIn(key, text)
        self.assertNotIn("MAX_RETRY_DELAY", [e["name"] for e in self._container(unset_deploy)["env"]])
        base = yaml.safe_load(
            (_REPO_ROOT / "k8s-operator/config/integrations/litellm/base/config.yaml").read_text()
        )
        self.assertEqual(set(self._config(unset_cm)), set(base))

    def test_fallback_reasoning_effort_automatically_enables_drop_params(self) -> None:
        configmap, _ = self._documents(_VERTEX_VALUES + "  fallback:\n    reasoningEffort: medium\n")
        config = self._config(configmap)
        self.assertTrue(config["litellm_settings"]["drop_params"])

    def test_drop_params_true_on_its_own(self) -> None:
        configmap, _ = self._documents(_VERTEX_VALUES + "  dropParams: true\n")
        config = self._config(configmap)
        self.assertTrue(config["litellm_settings"]["drop_params"])
        for entry in config["model_list"]:
            self.assertNotIn("reasoning_effort", entry["litellm_params"])

    def test_lab_shaped_values_render_fallbacks_drop_params_and_router_limits(self) -> None:
        configmap, _ = self._documents(_LAB_VALUES)
        config = self._config(configmap)
        params = {e["model_name"]: e["litellm_params"] for e in config["model_list"]}
        self.assertEqual(params[f"{_MODEL}-low"]["reasoning_effort"], "low")
        self.assertTrue(config["litellm_settings"]["drop_params"])
        self.assertEqual(
            config["litellm_settings"]["callbacks"],
            [
                "prometheus",
                "litellm_thinking_replay_callback.proxy_handler_instance",
                "litellm_cache_control_strip_callback.proxy_handler_instance",
                "litellm_call_log_callback.proxy_handler_instance",
                # Request redaction, on by default (#8467).
                "litellm_redaction_callback.proxy_handler_instance",
            ],
        )
        router = config["router_settings"]
        primaries = ["model-default", "hermes-agent", _MODEL]
        self.assertEqual(router["fallbacks"], [{p: [f"{_MODEL}-low"]} for p in primaries])
        self.assertEqual(router["timeout"], 120)
        self.assertEqual(router["num_retries"], 1)
        self.assertNotIn("default_litellm_params", router)

    def test_router_settings_renders_for_claude_or_router_knobs_and_gates_breakpoints_on_claude(self) -> None:
        unset_cm, _ = self._documents(_VERTEX_VALUES)
        self.assertNotIn("router_settings", self._config(unset_cm))

        timeout_only_cm, _ = self._documents(_VERTEX_VALUES + "  fallback:\n    timeoutSeconds: 300\n")
        timeout_router = self._config(timeout_only_cm)["router_settings"]
        self.assertEqual(timeout_router, {"timeout": 300})

        claude_cm, _ = self._documents(
            "litellm:\n  modelProvider: vertex_ai\n  modelDefaultName: claude-sonnet-4-5@20250929\n  fallback:\n    timeoutSeconds: 300\n"
        )
        claude_router = self._config(claude_cm)["router_settings"]
        self.assertEqual(claude_router["timeout"], 300)
        self.assertIn("default_litellm_params", claude_router)

    def test_retry_after_renders_the_floor_and_raises_the_clamp_only_above_eight(self) -> None:
        """LiteLLM applies retry_after as the floor of its retry pause and then
        clamps the pause to MAX_RETRY_DELAY, 8s unless the environment says
        otherwise; a floor above that needs the ceiling raised with it."""
        configmap, deployment = self._documents(_VERTEX_VALUES + "  fallback:\n    numRetries: 2\n    retryAfterSeconds: 20\n")
        self.assertEqual(self._config(configmap)["router_settings"], {"num_retries": 2, "retry_after": 20})
        env = {e["name"]: e.get("value") for e in self._container(deployment)["env"]}
        self.assertEqual(env["MAX_RETRY_DELAY"], "20")

        configmap, deployment = self._documents(_VERTEX_VALUES + "  fallback:\n    numRetries: 2\n    retryAfterSeconds: 5\n")
        self.assertEqual(self._config(configmap)["router_settings"], {"num_retries": 2, "retry_after": 5})
        self.assertNotIn("MAX_RETRY_DELAY", [e["name"] for e in self._container(deployment)["env"]])

    def test_a_retry_pair_whose_hold_crosses_the_agents_stale_bound_fails_the_render(self) -> None:
        """The retries are a silent hold, (numRetries + 1) pauses long; the
        Platform and Cluster Agents drop a stream with no first chunk at 120 s.
        An operator pair that would hold a call that long is refused on every
        install, not only the eval's."""
        for retries, pause in ((1, 60), (3, 30), (2, 25)):
            with self.subTest(retries=retries, pause=pause):
                self._fails(
                    _VERTEX_VALUES + f"  fallback:\n    numRetries: {retries}\n    retryAfterSeconds: {pause}\n",
                    "stale-stream bound",
                )
        configmap, _ = self._documents(_VERTEX_VALUES + "  fallback:\n    numRetries: 2\n    retryAfterSeconds: 20\n")
        self.assertEqual(self._config(configmap)["router_settings"], {"num_retries": 2, "retry_after": 20})

    def test_retry_after_without_retries_fails_the_render(self) -> None:
        self._fails(_VERTEX_VALUES + "  fallback:\n    retryAfterSeconds: 30\n", "without litellm.fallback.numRetries")

    def test_named_fallback_alias(self) -> None:
        for alias in ("slow-lane", "claude-sonnet-4-5@20250929-low"):
            with self.subTest(alias=alias):
                values = (
                    _VERTEX_VALUES
                    + f"  fallback:\n    modelName: {alias}\n    reasoningEffort: low\n"
                )
                configmap, _ = self._documents(values)
                config = self._config(configmap)
                names = [e["model_name"] for e in config["model_list"]]
                self.assertIn(alias, names)
                self.assertIn({"model-default": [alias]}, config["router_settings"]["fallbacks"])

    def test_gemini_primaries_keep_thinking_and_the_fallback_alias_never_gets_it(self) -> None:
        # thinking beside reasoning_effort on one deployment fails every Gemini
        # 3.x request, so the fallback alias, which always carries its own
        # reasoning_effort, must never take the thinking key the primaries get.
        for provider in ("gemini", "vertex_ai"):
            with self.subTest(provider=provider):
                values = (
                    f"litellm:\n  modelProvider: {provider}\n  modelDefaultName: {_MODEL}\n"
                    "  vertex:\n    location: global\n"
                    "  fallback:\n    reasoningEffort: low\n"
                )
                configmap, _ = self._documents(values)
                params = {e["model_name"]: e["litellm_params"] for e in self._config(configmap)["model_list"]}
                for primary in ("model-default", "hermes-agent", _MODEL):
                    self.assertEqual(params[primary].get("thinking"), {"type": "enabled"}, primary)
                    self.assertNotIn("reasoning_effort", params[primary])
                fallback = params[f"{_MODEL}-low"]
                self.assertNotIn("thinking", fallback)
                self.assertEqual(fallback["reasoning_effort"], "low")

    def test_claude_fallback_alias_drops_sampling_params_like_the_primaries(self) -> None:
        cases = {
            "vertex_ai": "claude-sonnet-4-5@20250929",
            "anthropic": "claude-opus-5",
            "sap": "anthropic--claude-4.5-sonnet",
        }
        for provider, model in cases.items():
            with self.subTest(provider=provider):
                values = (
                    f"litellm:\n  modelProvider: {provider}\n  modelDefaultName: {model}\n"
                    "  fallback:\n    modelName: slow-lane\n    reasoningEffort: high\n"
                )
                configmap, _ = self._documents(values)
                config = self._config(configmap)
                params = {e["model_name"]: e["litellm_params"] for e in config["model_list"]}
                for name in ("model-default", "hermes-agent", model, "slow-lane"):
                    self.assertEqual(
                        params[name].get("additional_drop_params"), ["temperature", "top_p", "top_k"], name
                    )
                    self.assertNotIn("thinking", params[name])
                router = config["router_settings"]
                self.assertIn({"model-default": ["slow-lane"]}, router["fallbacks"])
                # Of these three, sap alone gets no prompt-caching breakpoints.
                self.assertEqual("default_litellm_params" in router, provider != "sap")

    def test_fallback_alias_colliding_with_a_primary_fails(self) -> None:
        values = (
            _VERTEX_VALUES + f"  fallback:\n    modelName: {_MODEL}\n    reasoningEffort: low\n"
        )
        self._fails(values, "cannot fall back to itself")

    def test_every_fallback_serves_the_model_of_the_alias_it_backs(self) -> None:
        """A router fallback to another model is a degraded mode that the agent
        cannot see. On a test install, a default_fallbacks entry to a 2B-class
        model answered agent requests after transient errors from the primary;
        its tool calls carried schema placeholders and null bodies, and the
        delegated workers completed on them. This holds the chart to the
        primary's model: the fallback alias serves it at its own reasoning
        effort, no render routes a failed call to another model or server, and
        no alias has a second deployment, which LiteLLM retries on as well.
        A backup endpoint that does is a separate, opt-in setting that names
        the model that answered; it changes this test on purpose, not in
        passing."""
        cases = {
            "unset": _VERTEX_VALUES,
            "vertex_ai": _LAB_VALUES,
            "gemini": "litellm:\n  modelProvider: gemini\n  fallback:\n    reasoningEffort: medium\n    numRetries: 2\n",
            "anthropic": "litellm:\n  modelProvider: anthropic\n  fallback:\n    modelName: slow-lane\n    reasoningEffort: high\n",
            "openai_compatible": (
                "litellm:\n  modelProvider: openai_compatible\n  modelDefaultName: google/gemma-4-26b-a4b-it\n"
                "  openaiCompatible:\n    apiBase: http://llm.models.svc.cluster.local/v1\n    targetPort: 8000\n"
                "  fallback:\n    reasoningEffort: low\n"
            ),
        }
        for name, values in cases.items():
            with self.subTest(case=name):
                configmap, _ = self._documents(values)
                config = self._config(configmap)
                names = [e["model_name"] for e in config["model_list"]]
                self.assertEqual(len(names), len(set(names)), names)
                params = {e["model_name"]: e["litellm_params"] for e in config["model_list"]}
                routes = _fallback_routes(config)
                self.assertEqual(bool(routes), name != "unset", routes)
                for section in ("router_settings", "litellm_settings"):
                    self.assertNotIn("default_fallbacks", config.get(section) or {}, section)
                for setting, alias, target in routes:
                    route = f"{setting}: {alias} -> {target}"
                    self.assertIn(target, params, route)
                    for key in ("model", "api_base"):
                        self.assertEqual(params[target].get(key), params[alias].get(key), f"{route}, {key}")

    def test_schema_rejects_an_unknown_effort_and_unknown_fallback_keys(self) -> None:
        self._fails("litellm:\n  fallback:\n    reasoningEffort: extreme\n", "reasoningEffort")
        self._fails("litellm:\n  fallback:\n    reasoningEffort: minimal\n", "reasoningEffort")
        self._fails("litellm:\n  fallback:\n    model: x\n", "fallback")
        self._fails("litellm:\n  fallback:\n    numRetries: -1\n", "numRetries")

    def test_invalid_fallback_model_name_is_rejected_at_render_time(self) -> None:
        self._fails(
            _VERTEX_VALUES + '  fallback:\n    modelName: "slow: lane"\n    reasoningEffort: low\n',
            "must start with a letter or digit and use only letters, digits, _ . @ -",
        )
        self._fails(
            _VERTEX_VALUES + '  fallback:\n    modelName: "a, b"\n    reasoningEffort: low\n',
            "must start with a letter or digit and use only letters, digits, _ . @ -",
        )
        self._fails(
            _VERTEX_VALUES + "  fallback:\n    modelName: slow-lane\n",
            "without litellm.fallback.reasoningEffort",
        )

    def test_yaml_literal_fallback_model_names_render_as_quoted_strings(self) -> None:
        for literal in ("no", "1.0", "0x1F", "1_000", "2024-01-01"):
            with self.subTest(literal=literal):
                values = (
                    _VERTEX_VALUES
                    + f'  fallback:\n    modelName: "{literal}"\n    reasoningEffort: low\n'
                )
                configmap, _ = self._documents(values)
                config = self._config(configmap)
                fallback_entry = config["model_list"][-1]
                self.assertIsInstance(fallback_entry["model_name"], str)
                self.assertEqual(fallback_entry["model_name"], literal)
                for route in config["router_settings"]["fallbacks"]:
                    targets = next(iter(route.values()))
                    self.assertEqual(targets, [literal])
                    self.assertIsInstance(targets[0], str)

    def test_vertex_secret_refs_mount_the_key_and_read_the_project(self) -> None:
        _, deployment = self._documents(_LAB_VALUES)
        container = self._container(deployment)
        env = {e["name"]: e for e in container["env"]}
        self.assertEqual(
            env["VERTEXAI_PROJECT"]["valueFrom"]["secretKeyRef"],
            {"name": "platform-agent-secrets", "key": "VERTEX_PROJECT_ID"},
        )
        self.assertEqual(
            env["GOOGLE_APPLICATION_CREDENTIALS"]["value"], "/var/run/secrets/vertex/sa.json"
        )
        mount = next(m for m in container["volumeMounts"] if m["name"] == "vertex-sa-vol")
        self.assertEqual(mount, {"name": "vertex-sa-vol", "mountPath": "/var/run/secrets/vertex", "readOnly": True})
        volume = next(
            v for v in deployment["spec"]["template"]["spec"]["volumes"] if v["name"] == "vertex-sa-vol"
        )
        self.assertEqual(volume["secret"]["secretName"], "platform-agent-secrets")
        self.assertEqual(volume["secret"]["defaultMode"], 0o440)
        self.assertEqual(volume["secret"]["items"], [{"key": "VERTEX_SA_JSON", "path": "sa.json"}])

    def test_project_secret_ref_stands_in_for_a_missing_project_id(self) -> None:
        no_project = ["--set-string", "platformAgent.harness.projectId=", "--set", "platformAgent.enabled=false"]
        bare = "litellm:\n  modelProvider: vertex_ai\n"
        self.assertNotEqual(_render(bare, no_project).returncode, 0)
        with_ref = bare + "  vertex:\n    projectSecretRef: {name: s, key: k}\n"
        proc = _render(with_ref, no_project)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_vertex_refs_unset_leave_the_pod_spec_alone(self) -> None:
        _, deployment = self._documents(_VERTEX_VALUES)
        container = self._container(deployment)
        names = {e["name"] for e in container["env"]}
        self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", names)
        self.assertEqual(
            {"name": "VERTEXAI_PROJECT", "value": "test-project"},
            next(e for e in container["env"] if e["name"] == "VERTEXAI_PROJECT"),
        )
        volumes = {v["name"] for v in deployment["spec"]["template"]["spec"]["volumes"]}
        self.assertNotIn("vertex-sa-vol", volumes)

    def test_vertex_refs_fail_for_another_provider_or_without_a_key_or_name(self) -> None:
        self._fails(
            "litellm:\n  vertex:\n    credentialsSecretRef: {name: s, key: k}\n",
            "read only for vertex_ai",
        )
        self._fails(_VERTEX_VALUES + "    projectSecretRef: {name: s}\n", "without a key")
        self._fails(_VERTEX_VALUES + "    credentialsSecretRef: {key: k}\n", "without a name")
        self._fails(_VERTEX_VALUES + "    projectSecretRef: {key: k}\n", "without a name")

    def test_notes_txt_reflects_vertex_credentials_secret_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            chart_copy = pathlib.Path(tmpdir) / "kube-agents"
            shutil.copytree(_CHART, chart_copy)
            notes_src = (chart_copy / "templates" / "NOTES.txt").read_text()
            (chart_copy / "templates" / "notes-check.yaml").write_text(
                '{{- define "test.notes" -}}\n'
                + notes_src
                + '\n{{- end -}}\nnotes: {{ include "test.notes" . | quote }}\n'
            )

            def render_notes(values_text: str) -> str:
                with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
                    handle.write(values_text)
                    values_path = handle.name
                try:
                    proc = subprocess.run(
                        [
                            "helm",
                            "template",
                            "test-release",
                            str(chart_copy),
                            "--set-string",
                            "platformAgent.harness.clusterName=test-cluster",
                            "--set-string",
                            "platformAgent.harness.location=us-central1",
                            "--set-string",
                            "platformAgent.harness.projectId=test-project",
                            "-f",
                            values_path,
                            "-s",
                            "templates/notes-check.yaml",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    return yaml.safe_load(proc.stdout)["notes"]
                finally:
                    os.unlink(values_path)

            wi_notes = render_notes(_VERTEX_VALUES)
            self.assertIn("authenticates with\nWorkload Identity.", wi_notes)

            shared_notes = render_notes(_LAB_VALUES)
            self.assertIn(
                "and the Vertex service-account key in VERTEX_SA_JSON and the Vertex project ID in VERTEX_PROJECT_ID.",
                shared_notes,
            )
            self.assertNotIn("Workload Identity.", shared_notes.split("For GCP access")[0])

            separate_notes = render_notes(
                _VERTEX_VALUES
                + "    credentialsSecretRef:\n      name: vertex-creds\n      key: sa.json\n"
                + "    projectSecretRef:\n      name: vertex-creds\n      key: project-id\n"
            )
            self.assertIn(
                'The Vertex service-account key is read from Secret "vertex-creds" (sa.json).',
                separate_notes,
            )
            self.assertIn(
                'The Vertex project ID is read from Secret "vertex-creds" (project-id).',
                separate_notes,
            )


if __name__ == "__main__":
    unittest.main()
