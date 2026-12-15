"""The answer key (litellm_key.py): what of LiteLLM's setup can change an answer, and nothing else.

Each test changes one thing in the litellm-config ConfigMap or the image and
says whether the key must change. tests/test_litellm_replay_key.py renders the
real chart and checks that every file, setting and callback it renders is
classified.
"""

import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

import litellm_key as K
import normalizer
import replay_proxy
import request_store
from test_replay_proxy import REDACTOR, RULES

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART_FILES = REPO_ROOT / "charts" / "kube-agents" / "files"
IMAGE = "ghcr.io/berriai/litellm:v1.108.18@sha256:" + "1" * 64
# config.yaml as the chart renders it by default, plus router settings and an
# otel callback so every neutral setting is present to change.
CONFIG = """model_list:
  - model_name: model-default
    litellm_params:
      model: gemini/gemini-3.8-flash
      thinking: {"type": "enabled"}
  - model_name: hermes-agent
    litellm_params:
      model: gemini/gemini-3.8-flash
      thinking: {"type": "enabled"}
litellm_settings:
  callbacks: ["otel", "prometheus", "litellm_thinking_replay_callback.proxy_handler_instance", "litellm_cache_control_strip_callback.proxy_handler_instance", "litellm_redaction_callback.proxy_handler_instance"]
  require_auth_for_metrics_endpoint: false
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
  custom_auth: litellm_caller_auth.caller_auth
router_settings:
  fallbacks:
    - model-default: ["model-default-low"]
  timeout: 600
  num_retries: 2
  retry_after: 5
  provider_budget_config:
    gemini:
      budget_limit: 10.0000
      time_period: "1d"
"""
REDACTION_CONFIG = 'ip:\n  action: "off"\n  allowCidrs: []\nrules: []\n'
PLANTED = "sk-PLANTEDreplaykeycanary0123456789abcdef"


def files(config=CONFIG, **overrides):
    """The ConfigMap's files: the chart's real redaction files, stand-ins for the other hooks."""
    out = {
        "config.yaml": config.encode(),
        "litellm_thinking_replay_callback.py": b"# thinking replay v1\n",
        "litellm_cache_control_strip_callback.py": b"# cache control strip v1\n",
        "litellm_caller_auth.py": b"# caller auth v1\n",
        "redaction.yaml": REDACTION_CONFIG.encode(),
        "redactor.py": (CHART_FILES / "redactor.py").read_bytes(),
        "litellm_redaction_callback.py": (CHART_FILES / "litellm_redaction_callback.py").read_bytes(),
    }
    for name, value in overrides.items():
        name = name.replace("__", ".").replace("_DASH_", "-")
        if value is None:
            out.pop(name, None)
        else:
            out[name] = value.encode() if isinstance(value, str) else value
    return out


SCRUBBER = request_store.Scrubber(REDACTOR, RULES)
REDACTOR_BYTES = Path(REDACTOR).read_bytes()


def classify(config_files=None, image=IMAGE, redactor_bytes=REDACTOR_BYTES):
    return K.classify(files() if config_files is None else config_files, image, SCRUBBER.redactor, redactor_bytes)


BODY = {"model": "model-default", "messages": [
    {"role": "system", "content": "You are the platform agent."},
    {"role": "user", "content": "How many pods are pending?"},
]}


def key(config_files=None, image=IMAGE, body=BODY, redactor_bytes=REDACTOR_BYTES):
    """The fingerprint of `body` under the answer key these files and image give."""
    chosen = classify(config_files, image, redactor_bytes)
    assert chosen.answer, chosen.fallback
    context = normalizer.KeyContext("checksum", image, litellm_answer_config=chosen.answer_config,
                                    litellm_image_tag=chosen.image_tag,
                                    litellm_redaction=chosen.redaction_component(body))
    return normalizer.fingerprint(normalizer.normalize_request(body, time.time()), context)


def edited(old, new, config=CONFIG):
    assert config.count(old) == 1, old
    return config.replace(old, new)


class MissTest(unittest.TestCase):
    """A change that can change an answer gives another key."""

    def assertMisses(self, config_files=None, image=IMAGE, body=BODY, base_body=None):
        self.assertNotEqual(key(config_files, image, body), key(files(), IMAGE, base_body or body))

    def test_a_model_change(self):
        self.assertMisses(files(edited("model: gemini/gemini-3.8-flash\n      thinking: {\"type\": \"enabled\"}\n  - model_name: hermes",
                                       "model: gemini/gemini-3.9-pro\n      thinking: {\"type\": \"enabled\"}\n  - model_name: hermes")))

    def test_a_provider_route_change(self):
        self.assertMisses(files(CONFIG.replace("gemini/gemini-3.8-flash", "vertex_ai/gemini-3.8-flash")))

    def test_a_thinking_change(self):
        self.assertMisses(files(CONFIG.replace('thinking: {"type": "enabled"}', 'thinking: {"type": "disabled"}')))

    def test_a_reasoning_effort_added(self):
        self.assertMisses(files(CONFIG.replace('thinking: {"type": "enabled"}', 'reasoning_effort: "low"')))

    def test_max_tokens_and_drop_params(self):
        for added in ("      max_tokens: 4096\n", "      additional_drop_params: [\"temperature\"]\n"):
            with self.subTest(added=added):
                self.assertMisses(files(edited("  - model_name: hermes-agent\n", added + "  - model_name: hermes-agent\n")))

    def test_an_unknown_litellm_params_field(self):
        self.assertMisses(files(edited("  - model_name: hermes-agent\n", "      seed_mode: fixed\n  - model_name: hermes-agent\n")))

    def test_a_litellm_settings_field(self):
        for added in ("drop_params: true", "modify_params: true", "brand_new_setting: 1"):
            with self.subTest(added=added):
                self.assertMisses(files(edited("  require_auth_for_metrics_endpoint: false\n",
                                               f"  require_auth_for_metrics_endpoint: false\n  {added}\n")))

    def test_an_unknown_general_or_router_setting(self):
        for old, new in (("  custom_auth: litellm_caller_auth.caller_auth\n",
                          "  custom_auth: litellm_caller_auth.caller_auth\n  pass_through_endpoints: []\n"),
                         ("  timeout: 600\n", "  timeout: 600\n  default_litellm_params:\n    temperature: 0\n")):
            with self.subTest(new=new):
                self.assertMisses(files(edited(old, new)))

    def test_a_new_callback(self):
        self.assertMisses(files(CONFIG.replace('["otel", ', '["otel", "my_hook.proxy_handler_instance", ')))

    def test_reordered_keyed_callbacks(self):
        self.assertMisses(files(CONFIG.replace(
            '"litellm_thinking_replay_callback.proxy_handler_instance", "litellm_cache_control_strip_callback.proxy_handler_instance"',
            '"litellm_cache_control_strip_callback.proxy_handler_instance", "litellm_thinking_replay_callback.proxy_handler_instance"')))

    def test_a_new_configmap_file(self):
        self.assertMisses(files(my_hook__py="# a hook nobody classified\n"))
        self.assertNotEqual(key(files(my_hook__py="# v2\n")), key(files(my_hook__py="# v1\n")),
                            "an unclassified file is keyed by its content")

    def test_a_request_rewriting_hook_source(self):
        for name in ("litellm_thinking_replay_callback__py", "litellm_cache_control_strip_callback__py"):
            with self.subTest(name=name):
                self.assertMisses(files(**{name: "# v2\n"}))

    def test_hooks_that_write_into_the_request(self):
        for name in ("litellm_oauth2_callback__py", "litellm_session_affinity_callback__py"):
            with self.subTest(name=name):
                with_hook = files(**{name: "# v1\n"})
                self.assertNotEqual(key(with_hook), key(files()))
                self.assertNotEqual(key(files(**{name: "# v2\n"})), key(with_hook))

    def test_an_image_version_tag(self):
        self.assertMisses(image="ghcr.io/berriai/litellm:v1.108.19@sha256:" + "1" * 64)

    def test_a_redactor_rewrite_keys_only_the_requests_it_changes(self):
        secret = {"model": "model-default", "messages": [
            {"role": "user", "content": "my key is api_key=" + PLANTED}]}
        email = {"model": "model-default", "messages": [{"role": "user", "content": "mail ops@example.com"}]}
        tool_json = {"model": "model-default", "messages": [{"role": "tool", "tool_call_id": "c", "content": json.dumps(
            {"env": [{"name": "DB_PASSWORD", "value": "hunter2hunter2"}]})}]}
        tools = dict(BODY, tools=[{"type": "function", "function": {
            "name": "notify", "description": "Pages oncall@example.com", "parameters": {"type": "object"}}}])
        chosen = classify()
        self.assertEqual(chosen.redaction_check, K.REDACTION_CHECK_TRUSTED)
        self.assertEqual(chosen.redaction_component(BODY), K.REDACTION_NONE)
        rewritten_redactor = files(redactor__py=files()["redactor.py"] + b"\n# a fix\n")
        for body in (secret, email, tool_json, tools):
            with self.subTest(body=json.dumps(body)[-60:]):
                self.assertEqual(chosen.redaction_component(body), chosen.redaction.input_hash)
                # The redactor's own bytes: the proxy's copy changes with it.
                self.assertNotEqual(key(rewritten_redactor, body=body,
                                        redactor_bytes=rewritten_redactor["redactor.py"]), key(body=body))
                self.assertNotEqual(key(files(redaction__yaml=REDACTION_CONFIG.replace('"off"', "mask")), body=body),
                                    key(body=body))
        self.assertEqual(key(rewritten_redactor, redactor_bytes=rewritten_redactor["redactor.py"]), key())

    def test_json_inside_a_string_is_checked_as_a_document(self):
        """The hook walks a tool's JSON output as the document it encodes; so does the check."""

        class StructureOnly:
            """A redactor whose one rule masks a value by its key: a string holding JSON is untouched."""

            @classmethod
            def redact(cls, value, rules=None):
                if isinstance(value, dict):
                    return {k: "[MASKED]" if k == "structured_only" else cls.redact(v) for k, v in value.items()}
                if isinstance(value, list):
                    return [cls.redact(v) for v in value]
                return value

        check = K.RedactionKey("input", StructureOnly, [], K.REDACTION_CHECK_TRUSTED)
        inside = {"messages": [{"role": "tool", "tool_call_id": "c",
                                "content": json.dumps({"out": json.dumps({"structured_only": "x"})})}]}
        self.assertEqual(check.component(inside), "input")
        self.assertEqual(check.component(BODY), K.REDACTION_NONE)
        self.assertEqual(check.component({"messages": [{"role": "user", "structured_only": "x"}]}), "input")

    def test_a_redactor_that_differs_from_the_proxys_keys_every_request_on_the_input(self):
        gateway = files(redactor__py=files()["redactor.py"] + b"\n# the pull request's edit\n")
        chosen = classify(gateway)
        self.assertEqual(chosen.redaction_check, K.REDACTION_CHECK_REDACTOR_DIFFERS)
        self.assertEqual(chosen.redaction_component(BODY), chosen.redaction.input_hash)
        self.assertNotEqual(key(gateway), key())

    def test_untrusted_redaction_keys_every_request_on_the_input(self):
        hook = files()["litellm_redaction_callback.py"]
        for check, config_files, redactor_bytes in (
            (K.REDACTION_CHECK_HOOK_UNPINNED, files(litellm_redaction_callback__py=hook + b"# edit\n"), REDACTOR_BYTES),
            (K.REDACTION_CHECK_CONFIG_UNPARSED,
             files(redaction__yaml=REDACTION_CONFIG.replace("rules: []", "rules:\n- literal: prod\n  name: x")),
             REDACTOR_BYTES),
            (K.REDACTION_CHECK_REDACTOR_UNAVAILABLE, files(), None),
            (K.REDACTION_CHECK_UNKNOWN_FILES, files(my_hook__py="x"), REDACTOR_BYTES),
        ):
            with self.subTest(check=check):
                chosen = classify(config_files, redactor_bytes=redactor_bytes)
                self.assertEqual(chosen.redaction_check, check)
                self.assertEqual(chosen.redaction_component(BODY), chosen.redaction.input_hash)

    def test_redaction_switched_on_for_a_request_it_changes(self):
        off = files(CONFIG.replace(', "litellm_redaction_callback.proxy_handler_instance"', ""),
                    litellm_redaction_callback__py=None, redaction__yaml=None, redactor__py=None)
        body = {"model": "model-default", "messages": [{"role": "user", "content": "mail ops@example.com"}]}
        self.assertNotEqual(key(off, body=body), key(body=body))
        self.assertEqual(key(off), key(), "a request the redactor leaves alone reaches the model as sent either way")

    def test_the_redaction_hooks_position_among_the_rewriting_hooks(self):
        moved = files(CONFIG.replace(
            '"litellm_thinking_replay_callback.proxy_handler_instance", "litellm_cache_control_strip_callback.proxy_handler_instance", "litellm_redaction_callback.proxy_handler_instance"',
            '"litellm_redaction_callback.proxy_handler_instance", "litellm_thinking_replay_callback.proxy_handler_instance", "litellm_cache_control_strip_callback.proxy_handler_instance"'))
        body = {"model": "model-default", "messages": [{"role": "user", "content": "mail ops@example.com"}]}
        self.assertNotEqual(key(moved, body=body), key(body=body))


class NeutralTest(unittest.TestCase):
    """A change that cannot change an answer keeps the key."""

    def assertKeeps(self, config_files=None, image=IMAGE):
        chosen = classify(config_files, image)
        self.assertTrue(chosen.answer, chosen.fallback)
        self.assertEqual(key(config_files, image), key())

    def test_a_digest_only_change(self):
        self.assertKeeps(image="ghcr.io/berriai/litellm:v1.108.18@sha256:" + "2" * 64)
        self.assertKeeps(image="ghcr.io/berriai/litellm:v1.108.18")

    def test_each_neutral_setting(self):
        edits = {
            ("general_settings", "master_key"): ("os.environ/LITELLM_MASTER_KEY", "os.environ/OTHER_KEY"),
            ("general_settings", "custom_auth"): ("litellm_caller_auth.caller_auth", "other.auth"),
            ("litellm_settings", "require_auth_for_metrics_endpoint"): ("endpoint: false", "endpoint: true"),
            ("router_settings", "fallbacks"): ('["model-default-low"]', '["model-default-lower"]'),
            ("router_settings", "timeout"): ("timeout: 600", "timeout: 30"),
            ("router_settings", "num_retries"): ("num_retries: 2", "num_retries: 5"),
            ("router_settings", "retry_after"): ("retry_after: 5", "retry_after: 9"),
            ("router_settings", "provider_budget_config"): ("budget_limit: 10.0000", "budget_limit: 99.0000"),
        }
        self.assertEqual(set(edits), set(K.NEUTRAL_CONFIG_PATHS), "every neutral setting is exercised")
        for path, (old, new) in edits.items():
            with self.subTest(path=path):
                self.assertKeeps(files(edited(old, new)))

    def test_each_neutral_setting_removed(self):
        for old in ("  master_key: os.environ/LITELLM_MASTER_KEY\n", "  require_auth_for_metrics_endpoint: false\n",
                    "  fallbacks:\n    - model-default: [\"model-default-low\"]\n"):
            with self.subTest(old=old):
                self.assertKeeps(files(edited(old, "")))

    def test_each_neutral_callback(self):
        bare = CONFIG.replace('"otel", "prometheus", ', "")
        self.assertKeeps(files(bare))
        for name in K.NEUTRAL_CALLBACKS:
            with self.subTest(name=name):
                self.assertKeeps(files(bare.replace("callbacks: [", f'callbacks: ["{name}", ')))

    def test_each_neutral_file(self):
        neutral = ("litellm_caller_auth.py", "llm_trace_logger.py", "trace-redaction.yaml")
        self.assertEqual(set(K.NEUTRAL_FILES), set(neutral))
        for name in neutral:
            with self.subTest(name=name):
                attr = name.replace(".", "__").replace("-", "_DASH_")
                self.assertKeeps(files(**{attr: "# v2\n"}))
                self.assertKeeps(files(**{attr: None}))

    def test_redaction_files_with_the_hook_off(self):
        off = CONFIG.replace(', "litellm_redaction_callback.proxy_handler_instance"', "")
        trace_only = files(off, litellm_redaction_callback__py=None, redaction__yaml=None)
        self.assertEqual(key(files(off, litellm_redaction_callback__py=None, redaction__yaml=None,
                                   redactor__py=b"# another redactor\n")), key(trace_only))

    def test_a_redactor_change_for_a_request_it_does_not_change(self):
        rewritten = files(redactor__py=files()["redactor.py"] + b"\n# a fix\n")
        self.assertEqual(key(rewritten, redactor_bytes=rewritten["redactor.py"]), key())


class ImageTest(unittest.TestCase):
    def test_only_a_sha256_digest_after_a_tag_is_stripped(self):
        digest = "@sha256:" + "a" * 64
        for ref, want in (
            ("ghcr.io/berriai/litellm:v1.108.18" + digest, "ghcr.io/berriai/litellm:v1.108.18"),
            ("registry:5000/litellm:v1" + digest, "registry:5000/litellm:v1"),
            ("ghcr.io/berriai/litellm" + digest, "ghcr.io/berriai/litellm" + digest),
            ("registry:5000/litellm" + digest, "registry:5000/litellm" + digest),
            ("ghcr.io/berriai/litellm:v1@sha256:short", "ghcr.io/berriai/litellm:v1@sha256:short"),
            ("ghcr.io/berriai/litellm:v1@sha512:" + "a" * 128, "ghcr.io/berriai/litellm:v1@sha512:" + "a" * 128),
            ("ghcr.io/berriai/litellm:v1", "ghcr.io/berriai/litellm:v1"),
            ("ghcr.io/berriai/litellm", "ghcr.io/berriai/litellm"),
            ("", ""),
        ):
            with self.subTest(ref=ref):
                self.assertEqual(K.image_without_digest(ref), want)

    def test_a_digest_only_change_misses_without_a_tag(self):
        bare = "ghcr.io/berriai/litellm@sha256:"
        self.assertNotEqual(key(image=bare + "1" * 64), key(image=bare + "2" * 64))


class ReaderTest(unittest.TestCase):
    """What the config.yaml reader refuses falls back to the full key."""

    def test_the_answer_config_drops_only_neutral_lines(self):
        read = K.answer_config_yaml(CONFIG)
        for gone in ("master_key", "custom_auth", "require_auth", "fallbacks", "timeout", "num_retries",
                     "retry_after", "budget", '"otel"', '"prometheus"', "litellm_redaction_callback"):
            self.assertNotIn(gone, read.text)
        for kept in ("model_list:", "thinking", "general_settings:", "router_settings:",
                     "litellm_thinking_replay_callback", "litellm_cache_control_strip_callback"):
            self.assertIn(kept, read.text)
        self.assertEqual(read.redaction_position, 2)

    def test_refusals(self):
        for name, config in (
            ("tab", CONFIG.replace("  master_key", "\tmaster_key")),
            ("duplicate key", CONFIG + "litellm_settings:\n  drop_params: true\n"),
            ("anchor in a neutral setting", edited("timeout: 600", "timeout: &t 600")),
            ("block scalar under a neutral key", edited("  timeout: 600\n", "  timeout: |\n    600\n")),
            ("multi-line flow", edited('thinking: {"type": "enabled"}\n  - model_name: hermes',
                                       'thinking: {"type":\n "enabled"}\n  - model_name: hermes')),
            ("unterminated quote", edited('time_period: "1d"', 'time_period: "1d')),
            ("block callbacks", CONFIG.replace('callbacks: ["otel", ', 'callbacks:\n  - "otel"\n  - ')),
            ("odd callback name", CONFIG.replace('"otel"', '"otel\\u0020"')),
            ("document marker", "---\n" + CONFIG),
            ("complex key", CONFIG + "? general_settings\n: {}\n"),
            ("redaction twice", CONFIG.replace('["otel", ', '["litellm_redaction_callback.proxy_handler_instance", ')),
        ):
            with self.subTest(name=name):
                chosen = classify(files(config))
                self.assertFalse(chosen.answer)
                self.assertEqual(chosen.fallback, K.FALLBACK_CONFIG_UNPARSED)

    def test_a_scalar_continuation_is_never_a_setting(self):
        # `general_settings` holds a string here; the indented line is part of it.
        config = CONFIG.replace("general_settings:\n  master_key: os.environ/LITELLM_MASTER_KEY\n",
                                "general_settings: >\n  master_key: os.environ/LITELLM_MASTER_KEY\n")
        read = K.answer_config_yaml(config)
        self.assertIn("master_key: os.environ/LITELLM_MASTER_KEY", read.text)

    def test_a_quoted_or_nested_key_is_keyed(self):
        for config in (CONFIG.replace("  master_key:", '  "master_key":'),
                       CONFIG.replace("general_settings:\n  master_key", "general_settings:\n  inner:\n    master_key")):
            with self.subTest(config=config[-200:]):
                self.assertIn("os.environ/LITELLM_MASTER_KEY", K.answer_config_yaml(config).text)

    def test_missing_or_broken_inputs_fall_back(self):
        self.assertEqual(classify(files(config__yaml=None)).fallback, K.FALLBACK_NO_CONFIG)
        self.assertEqual(classify(files(config__yaml=b"\xff\xfe")).fallback, K.FALLBACK_CONFIG_UNPARSED)
        self.assertEqual(classify(files(redactor__py=None)).fallback, K.FALLBACK_REDACTION_FILES_MISSING)
        self.assertEqual(K.load("answer", "", IMAGE).fallback, K.FALLBACK_NO_CONFIG_DIR)
        self.assertEqual(K.load("answer", "/nonexistent/litellm-config", IMAGE).fallback, K.FALLBACK_UNREADABLE)
        with self.assertRaises(ValueError):
            K.load("partial", "", IMAGE)


class KeyContextTest(unittest.TestCase):
    def test_the_full_key_is_the_old_key_byte_for_byte(self):
        normalized = normalizer.normalize_request(BODY, time.time())
        context = normalizer.KeyContext("c" * 64, IMAGE, "0123456789abcdef")
        old = normalizer.stable_hash({"request": normalized.body(), "context": {
            "litellm_config_checksum": "c" * 64, "litellm_image": IMAGE, "normalizer_version": "0123456789abcdef"}})
        self.assertEqual(normalizer.fingerprint(normalized, context), old)
        self.assertEqual(context.as_dict(), {"litellm_config_checksum": "c" * 64, "litellm_image": IMAGE,
                                             "normalizer_version": "0123456789abcdef"})

    def test_an_answer_key_without_its_redaction_component_refuses(self):
        context = normalizer.KeyContext("c", IMAGE, litellm_answer_config="a", litellm_image_tag="t")
        with self.assertRaises(ValueError):
            context.as_dict()

    def test_the_answer_key_holds_neither_checksum_nor_image(self):
        context = normalizer.KeyContext("c", IMAGE, litellm_answer_config="a", litellm_image_tag="t",
                                        litellm_redaction="none")
        self.assertEqual(set(context.as_dict()),
                         {"litellm_answer_config", "litellm_image_tag", "litellm_redaction", "normalizer_version"})


class ProxyTest(unittest.TestCase):
    """The proxy with the ConfigMap mounted: kill switch, log lines, and record then replay."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cache_dir = os.path.join(self.root, "cache")

    def config_dir(self, config_files, name="cm"):
        path = os.path.join(self.root, name)
        os.makedirs(os.path.join(path, "..2026_12_15_00_00_00.1"))
        for file_name, data in config_files.items():
            Path(path, file_name).write_bytes(data)
        return path

    def proxy(self, config_dir, mode="shadow", checksum="checksum-a", image=IMAGE, key_mode="answer", build="r"):
        config = replay_proxy.Config(
            mode=mode, allow_serve=mode == "replay", cache_dir=self.cache_dir,
            store_dir=os.path.join(self.root, "store-" + build), log_dir=os.path.join(self.root, "logs-" + build),
            redactor_path=REDACTOR, transcript_rules_path=RULES, litellm_config_checksum=checksum,
            litellm_image=image, litellm_key_mode=key_mode, litellm_config_dir=config_dir, job_build=build)
        proxy = replay_proxy.ShadowProxy(config, out=io.StringIO())
        self.addCleanup(proxy.close)
        return proxy

    @staticmethod
    def upstream(answer):
        return {"status": 200, "latency_ms": 1, "client_disconnected": False, "upstream_incomplete": False,
                "observe_failed": False, "observe_too_large": False, "usage": {"prompt_tokens": 10},
                "headers": {"x-litellm-model-group": "model-default", "x-litellm-attempted-fallbacks": "0"},
                "message": answer, "finish_reason": "stop"}

    def test_the_kill_switch_gives_the_old_key(self):
        directory = self.config_dir(files())
        full = self.proxy(directory, key_mode="full")
        line = full.analyze(BODY, time.time(), self.upstream({"role": "assistant", "content": "3"}))
        old = normalizer.fingerprint(normalizer.normalize_request(BODY, time.time()),
                                     normalizer.KeyContext("checksum-a", IMAGE))
        self.assertEqual(line["fingerprint"], old)
        self.assertIsNone(line["litellm_answer_config"])
        start = full.startup_line()
        self.assertEqual((start["litellm_key"], start["litellm_key_fallback"]), ("full", "mode_full"))
        answer = self.proxy(directory, build="s")
        self.assertNotEqual(answer.analyze(BODY, time.time(), self.upstream({"role": "assistant", "content": "3"}))
                            ["fingerprint"], old)
        self.assertEqual(replay_proxy.Config.from_env({"REPLAY_LITELLM_KEY": "full"}).litellm_key_mode, "full")
        self.assertEqual(replay_proxy.Config.from_env({}).litellm_key_mode, "answer")

    def test_an_unknown_key_mode_refuses_to_start(self):
        with self.assertRaises(ValueError):
            self.proxy("", key_mode="partial")

    def test_nothing_from_the_configmap_is_logged(self):
        config = edited("  master_key: os.environ/LITELLM_MASTER_KEY\n", f"  master_key: {PLANTED}\n")
        config = edited("      thinking: {\"type\": \"enabled\"}\n  - model_name: hermes",
                        f"      api_key: {PLANTED}\n      thinking: {{\"type\": \"enabled\"}}\n  - model_name: hermes",
                        config)
        planted = files(config, litellm_thinking_replay_callback__py=f"TOKEN = '{PLANTED}'\n",
                        **{f"hook_{PLANTED}__py": f"# {PLANTED}\n"})
        for config_files, name in ((planted, "cm"), (files(config + "\tbroken: x\n"), "broken")):
            with self.subTest(name=name):
                proxy = self.proxy(self.config_dir(config_files, name), build=name)
                proxy.log(proxy.startup_line())
                proxy.submit(BODY, time.time(), self.upstream({"role": "assistant", "content": "3"}), 10)
                proxy.close()
                written = proxy.out.getvalue()
                for root, _, names in os.walk(self.root):
                    if "logs-" in root or "store-" in root:
                        written += "".join(Path(root, n).read_text(errors="replace") for n in names)
                self.assertIn("replay_shadow_request", written)
                self.assertNotIn(PLANTED, written)
                self.assertNotIn("PLANTED", written)

    def test_record_then_replay_across_a_neutral_change(self):
        answer = {"role": "assistant", "content": "Three pods are pending."}
        recorder = self.proxy(self.config_dir(files()), mode="record", checksum="checksum-a", build="x")
        line = recorder.analyze(BODY, time.time(), self.upstream(answer))
        self.assertTrue(line["recorded"])
        self.assertEqual(line["litellm_redaction"], "none")
        self.assertEqual(line["litellm_config_checksum"], "checksum-a")
        neutral = files(edited("timeout: 600", "timeout: 30"), litellm_caller_auth__py="# v2\n")
        replayer = self.proxy(self.config_dir(neutral, "cm2"), mode="replay", checksum="checksum-b",
                              image="ghcr.io/berriai/litellm:v1.108.18@sha256:" + "2" * 64)
        hit, refused = replayer.lookup(BODY, time.time())
        self.assertIsNone(refused)
        self.assertEqual(hit[0]["content"], answer["content"])
        served = replayer.served_fields(hit[1])
        self.assertEqual((served["served_litellm_config_checksum"], served["served_litellm_image"]),
                         ("checksum-a", IMAGE))
        model = files(CONFIG.replace("gemini-3.8-flash", "gemini-3.9-pro"))
        other = self.proxy(self.config_dir(model, "cm3"), mode="replay", build="y")
        self.assertEqual(other.lookup(BODY, time.time()), (None, None))

    def test_a_slot_recorded_before_redaction_had_anything_to_change(self):
        """A conversation whose later message the redactor changes keys on the input from there on.

        Record mode keys each request under its own redaction component, and so
        does replay, for the request and for each earlier prefix it checks.
        """
        later = {"model": "model-default", "messages": BODY["messages"] + [
            {"role": "assistant", "content": "Three."}, {"role": "user", "content": "mail ops@example.com"}]}
        recorder = self.proxy(self.config_dir(files()), mode="record", build="x")
        self.assertEqual(recorder.analyze(BODY, time.time(), self.upstream({"role": "assistant", "content": "Three."}))
                         ["litellm_redaction"], "none")
        recorded = recorder.analyze(later, time.time(), self.upstream({"role": "assistant", "content": "Sent."}))
        self.assertNotEqual(recorded["litellm_redaction"], "none")
        replayer = self.proxy(self.config_dir(files(), "cm2"), mode="replay")
        hit, _ = replayer.lookup(later, time.time())
        self.assertEqual(hit[0]["content"], "Sent.")
        self.assertEqual(replayer.keyed(later, time.time())[2].litellm_redaction, recorded["litellm_redaction"])
        # The earlier answer was recorded under its own request's context
        # (`none`), and the slot check looks it up under that one too.
        now = time.time()
        digests, _ = replayer.diagnosis.first_seen_with_digests(later["messages"], now)
        prefix_seen = replayer.prefix_first_seen(later, digests, now)
        self.assertTrue(replayer.answers_recorded(later, later["messages"], digests, prefix_seen, now))


if __name__ == "__main__":
    unittest.main()
