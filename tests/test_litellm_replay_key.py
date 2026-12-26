"""Every file, config.yaml setting and callback the chart renders into litellm-config is classified.

The replay proxy keys on the LiteLLM setup that can change an answer
(hack/replay-proxy/litellm_key.py): a file, a setting or a callback is keyed
unless that module names it neutral. Keyed by default is safe, but silent: a
new hook nobody looked at still costs every recorded answer. So each value
variant that adds a file, a setting or a callback is rendered here, and the
test fails until each one is named neutral there or keyed here. It also
checks that the module reads each render without falling back to the full
key, that dropping the neutral lines means to YAML what it means to the
module, and that the proxy pod gets the ConfigMap it reads.

The render tests need helm: without it they skip on a laptop and fail with CI
set, the rule tests/test_rendered_workloads_rollout_quota.py follows.
"""

import ast
import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import sys
import unittest

import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "hack" / "replay-proxy"))

import litellm_key  # noqa: E402

_CHART = _ROOT / "charts" / "kube-agents"
_TEMPLATE = _CHART / "templates" / "litellm.yaml"
_CHART_FILES = _CHART / "files"
_HELM_TIMEOUT_SECONDS = 120
_REQUIRED = (
    "platformAgent.harness.clusterName=ci-cluster",
    "platformAgent.harness.location=us-central1",
    "platformAgent.harness.projectId=ci-project",
)
_PROXY = "inference-replay-shadow"
_PROXY_ON = (
    "litellm.replayShadow.enabled=true",
    "litellm.replayShadow.image.repository=us-central1-docker.pkg.dev/pool/kube-agents/replay-proxy-shadow",
    "litellm.replayShadow.image.tag=t1",
    "litellm.replayShadow.job.kind=presubmit",
)
# Each value variant that adds or changes a ConfigMap file, a config.yaml
# setting or a callback.
_VARIANTS = {
    "default": (),
    "redaction off": ("litellm.redaction.enabled=false",),
    "redaction with rules and an IP action": (
        "litellm.redaction.ip.action=mask",
        "litellm.redaction.ip.allowCidrs={10.0.0.0/8}",
        "litellm.redaction.rules[0].name=cluster",
        "litellm.redaction.rules[0].literal=prod-eu-1",
    ),
    "trace log, redaction on": ("litellm.traceLogEnabled=true",),
    "trace log, redaction off": ("litellm.traceLogEnabled=true", "litellm.redaction.enabled=false"),
    "otel": ("litellm.otel=true",),
    "vertex with session affinity": (
        "litellm.modelProvider=vertex_ai",
        "litellm.vertex.sessionAffinity.enabled=true",
    ),
    "vertex with web console discovery": (
        "litellm.modelProvider=vertex_ai",
        "webConsole.enabled=true",
    ),
    "claude on vertex": ("litellm.modelProvider=vertex_ai", "litellm.modelDefaultName=claude-sonnet-4-5"),
    "anthropic": ("litellm.modelProvider=anthropic", "litellm.modelDefaultName=claude-sonnet-4-5"),
    "openai compatible with the OAuth2 hook": (
        "litellm.modelProvider=openai_compatible",
        "litellm.modelDefaultName=served-model",
        "litellm.openaiCompatible.apiBase=https://llm.example.com/v1",
        "litellm.openaiCompatible.caBundleSecretRef.name=ca",
        "litellm.openaiCompatible.caBundleSecretRef.key=ca.crt",
        "litellm.envFromSecret=llm-env",
    ),
    "openrouter claude": ("litellm.modelProvider=openrouter", "litellm.modelDefaultName=anthropic/claude-sonnet-4.5"),
    "params, fallback, retries and budget": (
        "litellm.maxTokens=8192",
        "litellm.reasoningEffort=high",
        "litellm.dropParams=true",
        "litellm.fallback.reasoningEffort=low",
        "litellm.fallback.timeoutSeconds=30",
        "litellm.fallback.numRetries=1",
        "litellm.fallback.retryAfterSeconds=5",
        "litellm.budget.usd=10",
        "litellm.budget.period=1d",
    ),
}
# config.yaml settings known to change an answer, so keyed (any setting not
# listed here or neutral in litellm_key.py fails the test, though it would be
# keyed anyway). "[]" is a sequence item; a path in _KEYED_VALUES is keyed
# whole, whatever is under it.
_KEYED_PATHS = {
    ("model_list",),
    ("model_list", "[]"),
    ("model_list", "[]", "model_name"),
    ("model_list", "[]", "litellm_params"),
    ("model_list", "[]", "litellm_params", "model"),
    ("model_list", "[]", "litellm_params", "api_base"),
    ("model_list", "[]", "litellm_params", "ssl_verify"),
    ("model_list", "[]", "litellm_params", "max_tokens"),
    ("model_list", "[]", "litellm_params", "reasoning_effort"),
    ("litellm_settings",),
    ("litellm_settings", "drop_params"),
    ("general_settings",),
    ("router_settings",),
    # They decide whether or where a call goes; a stream LiteLLM cuts off can
    # still reach the client, so they stay keyed.
    ("router_settings", "timeout"),
    ("router_settings", "num_retries"),
    ("router_settings", "retry_after"),
}
_KEYED_VALUES = {
    # Gemini thinking on.
    ("model_list", "[]", "litellm_params", "thinking"),
    # Sampling parameters dropped for Claude.
    ("model_list", "[]", "litellm_params", "additional_drop_params"),
    # Where Claude prompts get cache markers: edits the request.
    ("router_settings", "default_litellm_params"),
    ("router_settings", "fallbacks"),
    ("router_settings", "provider_budget_config"),
}
# What a keyed hook must not read: were one to, the files it reads would carry
# its behaviour while keyed only as data, and a later relaxation of how they
# are keyed would silently stop covering it.
_REDACTION_REFERENCE_RE = re.compile(r"redactor|redaction\.yaml|trace-redaction|[A-Z_]*REDACTION_CONFIG")
# Callbacks known to edit the request (each one's file is in KEYED_FILES).
_KEYED_CALLBACKS = {
    "litellm_thinking_replay_callback.proxy_handler_instance",
    "litellm_cache_control_strip_callback.proxy_handler_instance",
    "litellm_oauth2_callback.proxy_handler_instance",
    "litellm_session_affinity_callback.proxy_handler_instance",
    "litellm_vertex_discovery.proxy_handler_instance",
}
# Callbacks that only observe, whose file is in GUARDED_FILES: the file is left
# out of the answer config, but the callback's name and place in config.yaml stay
# keyed, so wiring one in, out or elsewhere moves the key. What makes leaving the
# file out safe is tests/test_litellm_call_log.py's ObserveOnlyGuardTest.
_GUARDED_CALLBACKS = {
    "litellm_call_log_callback.proxy_handler_instance",
}
# A --set value that is a boolean, a whole number or a list, not a string.
_TYPED_VALUE_RE = re.compile(r"=(true|false|[0-9]+|\{.*\})$")
# The litellm-config ConfigMap's data block in the template: each line at two
# spaces is a literal key opening a block scalar, or a template control; each
# deeper line is one value's source. Anything else (a templated key, an inline
# value, binaryData) fails the template test, since it could render a key no
# render here shows.
_CONFIGMAP_KEY_RE = re.compile(r"^  ([A-Za-z0-9_.\-]+): [|>][-+]?$")
_CONFIGMAP_CONTROL_RE = re.compile(r"^  \{\{- (if|else|else if|end)\b[^}]*\}\}$")
_CONFIGMAP_VALUE_RE = re.compile(r"^    \{\{- \$[A-Za-z]+ \| nindent 4 \}\}$")


def _helm():
    if shutil.which("helm") is None:
        if os.environ.get("CI"):
            raise AssertionError("helm is not on PATH but CI is set: install helm rather than skipping")
        raise unittest.SkipTest("helm not installed and CI is unset")
    return "helm"


def _helm_template(sets=(), extra=()):
    args = [_helm(), "template", "test-release", str(_CHART), "--show-only", "templates/litellm.yaml", *extra]
    for value in (*_REQUIRED, *sets):
        typed = _TYPED_VALUE_RE.search(value) is not None
        args += ["--set" if typed else "--set-string", value]
    return subprocess.run(args, capture_output=True, text=True, timeout=_HELM_TIMEOUT_SECONDS)


def _render(sets=()):
    res = _helm_template(sets)
    if res.returncode != 0:
        raise AssertionError(res.stderr)
    return [d for d in yaml.safe_load_all(res.stdout) if isinstance(d, dict)]


def _find(docs, kind, name):
    for doc in docs:
        if doc.get("kind") == kind and doc["metadata"]["name"] == name:
            return doc
    raise AssertionError(f"no {kind}/{name} rendered")


def _paths(value, path=()):
    """Every path in a parsed config, containers included; a sequence item is "[]"."""
    if path:
        yield path
    if path in _KEYED_VALUES:
        return
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _paths(child, path + (str(key),))
    elif isinstance(value, list):
        for child in value:
            yield from _paths(child, path + ("[]",))


def _without_neutral(config):
    """The parsed config less what litellm_key drops: neutral settings, neutral and redaction callbacks."""
    for path in litellm_key.NEUTRAL_CONFIG_PATHS:
        parent = config
        for step in path[:-1]:
            parent = parent.get(step) if isinstance(parent, dict) else None
        if isinstance(parent, dict):
            parent.pop(path[-1], None)
    settings = config.get(litellm_key.CALLBACKS_PATH[0]) or {}
    if litellm_key.CALLBACKS_PATH[1] in settings:
        settings[litellm_key.CALLBACKS_PATH[1]] = [
            c for c in settings[litellm_key.CALLBACKS_PATH[1]]
            if c not in litellm_key.NEUTRAL_CALLBACKS and c != litellm_key.REDACTION_CALLBACK]
    return {k: (v or None) for k, v in config.items()}


class RenderedConfigMapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rendered, cls.checksums = {}, {}
        for name, sets in _VARIANTS.items():
            docs = _render(_PROXY_ON + sets)
            cls.rendered[name] = _find(docs, "ConfigMap", "litellm-config")["data"]
            [container] = _find(docs, "Deployment", _PROXY)["spec"]["template"]["spec"]["containers"]
            env = {e["name"]: e.get("value") for e in container["env"]}
            cls.checksums[name] = env["REPLAY_LITELLM_CONFIG_CHECKSUM"]

    def test_every_file_is_classified(self):
        known = (set(litellm_key.NEUTRAL_FILES) | set(litellm_key.GUARDED_FILES) | set(litellm_key.KEYED_FILES)
                 | set(litellm_key.REDACTION_FILES))
        for name, data in self.rendered.items():
            with self.subTest(variant=name):
                self.assertEqual(set(data) - known, set(), "classify each new file in hack/replay-proxy/litellm_key.py")

    def test_every_setting_is_classified(self):
        for name, data in self.rendered.items():
            config = yaml.safe_load(data["config.yaml"])
            for path in _paths(config):
                with self.subTest(variant=name, path=path):
                    neutral = any(path[:len(n)] == n for n in litellm_key.NEUTRAL_CONFIG_PATHS)
                    self.assertTrue(neutral or path in _KEYED_PATHS or path in _KEYED_VALUES
                                    or path[:2] == litellm_key.CALLBACKS_PATH,
                                    "name the setting neutral in litellm_key.py or keyed here")

    def test_every_callback_is_classified(self):
        known = set(litellm_key.NEUTRAL_CALLBACKS) | _KEYED_CALLBACKS | _GUARDED_CALLBACKS | {litellm_key.REDACTION_CALLBACK}
        for name, data in self.rendered.items():
            callbacks = yaml.safe_load(data["config.yaml"])["litellm_settings"]["callbacks"]
            with self.subTest(variant=name):
                self.assertEqual(set(callbacks) - known, set())

    def test_every_render_gets_the_answer_key(self):
        for name, data in self.rendered.items():
            with self.subTest(variant=name):
                files = {k: v.encode() for k, v in data.items()}
                chosen = litellm_key.classify(files, "ghcr.io/berriai/litellm:v1@sha256:" + "0" * 64,
                                              self.checksums[name])
                self.assertTrue(chosen.answer, chosen.fallback)
                self.assertEqual(chosen.unknown_files, 0)
                self.assertEqual(chosen.unpinned, ())

    def test_the_mounted_files_rebuild_the_pods_checksum(self):
        """The proxy compares them (litellm_key.chart_checksum); a change to $checksumInput must follow here."""
        for name, data in self.rendered.items():
            with self.subTest(variant=name):
                files = {k: v.encode() for k, v in data.items()}
                self.assertEqual(litellm_key.chart_checksum(files), self.checksums[name])

    def test_no_anchor_alias_tag_or_merge_key(self):
        """The module's reader refuses `&`, `*`, `!` and `<<` anywhere; the chart renders none."""
        for name, data in self.rendered.items():
            with self.subTest(variant=name):
                self.assertIsNone(litellm_key.NODE_PROPERTY_RE.search(data["config.yaml"]))

    def test_no_keyed_hook_reads_the_redaction_files(self):
        # The guarded hooks too: one that read the redaction files would carry
        # behaviour through files its own exclusion leaves unkeyed.
        hooks = [n for n in litellm_key.KEYED_FILES + litellm_key.GUARDED_FILES if n.endswith(".py")]
        self.assertTrue(hooks)
        for name in hooks:
            with self.subTest(hook=name):
                self.assertIsNone(_REDACTION_REFERENCE_RE.search((_CHART_FILES / name).read_text()))

    def test_custom_auth_names_the_neutral_hook(self):
        for name, data in self.rendered.items():
            with self.subTest(variant=name):
                settings = yaml.safe_load(data["config.yaml"])["general_settings"]
                for path, value in litellm_key.NEUTRAL_CONFIG_VALUES.items():
                    self.assertEqual(settings[path[1]], value)

    def test_dropping_the_neutral_lines_means_the_same_to_yaml(self):
        for name, data in self.rendered.items():
            with self.subTest(variant=name):
                read = litellm_key.answer_config_yaml(data["config.yaml"], frozenset(litellm_key.NEUTRAL_FILE_SHA256))
                self.assertEqual(yaml.safe_load(read.text), _without_neutral(yaml.safe_load(data["config.yaml"])))

    def test_each_neutral_file_is_pinned_at_the_charts_copy(self):
        for name, pin in litellm_key.NEUTRAL_FILE_SHA256.items():
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((_CHART_FILES / name).read_bytes()).hexdigest(), pin,
                                 f"{name} changed: re-classify before updating the pin in "
                                 "hack/replay-proxy/litellm_key.py (NEUTRAL_FILE_SHA256)")


class GuardedFileTest(unittest.TestCase):
    def test_no_other_hook_imports_a_guarded_file(self):
        # A guarded file's bytes are outside the key, so code that is keyed
        # must not run it: an import would make that code's behaviour depend
        # on bytes no key covers.
        guarded = {pathlib.Path(n).stem for n in litellm_key.GUARDED_FILES}
        for path in sorted(_CHART_FILES.glob("*.py")):
            if path.name in litellm_key.GUARDED_FILES:
                continue
            found = []
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    found += [a.name for a in node.names if a.name.split(".")[0] in guarded]
                elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in guarded:
                    found.append(node.module)
                elif isinstance(node, ast.Constant) and node.value in guarded:
                    found.append(node.value)
            with self.subTest(file=path.name):
                self.assertEqual([], found)


class TemplateTest(unittest.TestCase):
    def test_every_configmap_key_the_template_can_render_is_classified(self):
        text = _TEMPLATE.read_text()
        start = text.index("  name: litellm-config\n")
        document = text[start:text.index("{{- if $generateMasterKey }}")]
        self.assertNotIn("binaryData", document)
        block = document[document.index("\ndata:\n") + len("\ndata:\n"):]
        keys = set()
        for line in block.splitlines():
            if not line.strip():
                continue
            match = _CONFIGMAP_KEY_RE.match(line)
            if match:
                keys.add(match.group(1))
                continue
            self.assertTrue(_CONFIGMAP_CONTROL_RE.match(line) or _CONFIGMAP_VALUE_RE.match(line),
                            f"a litellm-config line this test cannot classify: {line!r}")
        self.assertIn("config.yaml", keys)
        known = (set(litellm_key.NEUTRAL_FILES) | set(litellm_key.GUARDED_FILES) | set(litellm_key.KEYED_FILES)
                 | set(litellm_key.REDACTION_FILES))
        self.assertEqual(keys - known, set())


class ProxyMountTest(unittest.TestCase):
    def test_the_proxy_reads_the_configmap_read_only(self):
        docs = _render(_PROXY_ON)
        pod = _find(docs, "Deployment", _PROXY)["spec"]["template"]["spec"]
        [container] = pod["containers"]
        env = {e["name"]: e.get("value") for e in container["env"]}
        [mount] = [m for m in container["volumeMounts"] if m["mountPath"] == env["REPLAY_LITELLM_CONFIG_DIR"]]
        self.assertIs(mount.get("readOnly"), True)
        [volume] = [v for v in pod["volumes"] if v["name"] == mount["name"]]
        self.assertEqual(volume, {"name": mount["name"], "configMap": {"name": "litellm-config"}})
        self.assertNotIn("subPath", mount)
        self.assertEqual(env["REPLAY_LITELLM_KEY"], "answer", "the answer key is the default")
        for name in ("REPLAY_LITELLM_CONFIG_CHECKSUM", "REPLAY_LITELLM_IMAGE"):
            self.assertTrue(env[name])


class KillSwitchTest(unittest.TestCase):
    """litellm.replayShadow.litellmKey sets REPLAY_LITELLM_KEY, answer or full and nothing else."""

    @staticmethod
    def env(sets):
        [container] = _find(_render(sets), "Deployment", _PROXY)["spec"]["template"]["spec"]["containers"]
        return {e["name"]: e.get("value") for e in container["env"]}

    def test_both_values(self):
        for value in ("answer", "full"):
            with self.subTest(value=value):
                self.assertEqual(self.env(_PROXY_ON + (f"litellm.replayShadow.litellmKey={value}",))
                                 ["REPLAY_LITELLM_KEY"], value)

    def test_any_other_value_fails_the_render(self):
        sets = _PROXY_ON + ("litellm.replayShadow.litellmKey=partial",)
        res = _helm_template(sets)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("schema", res.stderr, "the schema refuses it")
        res = _helm_template(sets, extra=("--skip-schema-validation",))
        self.assertNotEqual(res.returncode, 0, "so does the template, without the schema")
        self.assertIn("litellmKey", res.stderr)


if __name__ == "__main__":
    unittest.main()
