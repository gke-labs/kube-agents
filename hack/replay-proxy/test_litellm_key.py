"""The answer key (litellm_key.py): what of LiteLLM's setup can change an answer, and nothing else.

Each test changes one thing in the litellm-config ConfigMap or the image and
says whether the key must change. tests/test_litellm_replay_key.py renders the
real chart and checks that every file, setting and callback it renders is
classified.
"""

import io
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

import litellm_key as K
import normalizer
import replay_proxy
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
PINNED = frozenset(K.NEUTRAL_FILE_SHA256)
NO_REDACTION = CONFIG.replace(', "litellm_redaction_callback.proxy_handler_instance"', "")
PLANTED = "sk-PLANTEDreplaykeycanary0123456789abcdef"
CALL_LOG_CALLBACK = "litellm_call_log_callback.proxy_handler_instance"


def files(config=CONFIG, **overrides):
    """The ConfigMap's files: the chart's real redaction and neutral files, stand-ins for the other hooks."""
    out = {
        "config.yaml": config.encode(),
        "litellm_thinking_replay_callback.py": b"# thinking replay v1\n",
        "litellm_cache_control_strip_callback.py": b"# cache control strip v1\n",
        "litellm_caller_auth.py": (CHART_FILES / "litellm_caller_auth.py").read_bytes(),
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


def unredacted(**overrides):
    """The ConfigMap with the redaction hook off, as the chart renders it."""
    base = dict(litellm_redaction_callback__py=None, redaction__yaml=None, redactor__py=None)
    base.update(overrides)
    return files(NO_REDACTION, **base)


def traced(config=NO_REDACTION, **overrides):
    """The hook off and the trace logger on: redactor.py and the trace rule file are the logger's."""
    base = dict(llm_trace_logger__py=(CHART_FILES / "llm_trace_logger.py").read_bytes(),
                trace_DASH_redaction__yaml=REDACTION_CONFIG, litellm_redaction_callback__py=None,
                redaction__yaml=None)
    base.update(overrides)
    return files(config.replace('"otel", ', '"otel", "llm_trace_logger.proxy_handler_instance", '), **base)


def classify(config_files=None, image=IMAGE, checksum=None):
    config_files = files() if config_files is None else config_files
    return K.classify(config_files, image, K.chart_checksum(config_files) if checksum is None else checksum)


BODY = {"model": "model-default", "messages": [
    {"role": "system", "content": "You are the platform agent."},
    {"role": "user", "content": "How many pods are pending?"},
]}


def key(config_files=None, image=IMAGE, body=BODY):
    """The fingerprint of `body` under the answer key these files and image give."""
    chosen = classify(config_files, image)
    assert chosen.answer, chosen.fallback
    context = normalizer.KeyContext("checksum", image, litellm_answer_config=chosen.answer_config,
                                    litellm_image_tag=chosen.image_tag, litellm_redaction=chosen.redaction)
    return normalizer.fingerprint(normalizer.normalize_request(body, time.time()), context)


def edited(old, new, config=CONFIG):
    assert config.count(old) == 1, old
    return config.replace(old, new)


class MissTest(unittest.TestCase):
    """A change that can change an answer gives another key."""

    def assertMisses(self, config_files=None, image=IMAGE, base=None):
        self.assertNotEqual(key(config_files, image), key(files() if base is None else base, IMAGE))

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

    def test_each_router_setting(self):
        """Fallbacks, timeout, retries and budget decide whether or where a call goes; still keyed."""
        for old, new in (('["model-default-low"]', '["model-default-lower"]'), ("timeout: 600", "timeout: 30"),
                         ("num_retries: 2", "num_retries: 5"), ("retry_after: 5", "retry_after: 9"),
                         ("budget_limit: 10.0000", "budget_limit: 99.0000")):
            with self.subTest(new=new):
                self.assertMisses(files(edited(old, new)))

    def test_another_custom_auth_hook(self):
        self.assertMisses(files(CONFIG.replace("custom_auth: litellm_caller_auth.caller_auth",
                                               "custom_auth: my_auth.route_by_key")))
        self.assertMisses(files(CONFIG.replace("custom_auth: litellm_caller_auth.caller_auth",
                                               'custom_auth: "litellm_caller_auth.caller_auth"')))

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

    def test_the_call_log_callback_wiring(self):
        hook = (CHART_FILES / "litellm_call_log_callback.py").read_bytes()
        logged = CONFIG.replace('callbacks: ["otel", ', f'callbacks: ["otel", "{CALL_LOG_CALLBACK}", ')
        base = files(logged, litellm_call_log_callback__py=hook)
        moved = logged.replace(f'"{CALL_LOG_CALLBACK}", ', "").replace(
            '"litellm_redaction_callback.proxy_handler_instance"]',
            f'"litellm_redaction_callback.proxy_handler_instance", "{CALL_LOG_CALLBACK}"]')
        for name, config in (("removed", CONFIG), ("moved", moved)):
            with self.subTest(name=name):
                self.assertMisses(files(config, litellm_call_log_callback__py=hook), base=base)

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

    def test_a_neutral_file_that_changed_is_keyed(self):
        """A caller-auth hook that grew a pre-call hook, say: neutral no longer, until re-classified."""
        for name, base in (("litellm_caller_auth__py", files()), ("llm_trace_logger__py", traced())):
            with self.subTest(name=name):
                real = base[name.replace("__", ".")]
                once, twice = real + b"\n# edited\n", real + b"\n# edited again\n"
                overrides = {k.replace(".", "__").replace("-", "_DASH_"): v for k, v in base.items()
                             if k != "config.yaml"}
                changed = files(base["config.yaml"].decode(), **dict(overrides, **{name: once}))
                again = files(base["config.yaml"].decode(), **dict(overrides, **{name: twice}))
                self.assertNotEqual(key(changed), key(again))
                self.assertIn(name.replace("__", "."), classify(changed).unpinned)

    def test_the_trace_rule_file_and_the_redactor_with_the_hook_off(self):
        """Data no pin holds: keyed by their bytes even beside the pinned trace logger."""
        for edit in (dict(trace_DASH_redaction__yaml=REDACTION_CONFIG.replace('"off"', "mask")),
                     dict(redactor__py=b"# another redactor\n")):
            with self.subTest(edit=list(edit)):
                self.assertNotEqual(key(traced(**edit)), key(traced()))

    def test_wiring_a_neutral_hook_off_its_pin_is_keyed(self):
        """custom_auth and the trace-logger callback are neutral only while their file is at its pin."""
        edited_auth = files()["litellm_caller_auth.py"] + b"\n# edited\n"
        wired = files(litellm_caller_auth__py=edited_auth)
        unwired = files(edited("  custom_auth: litellm_caller_auth.caller_auth\n", ""), litellm_caller_auth__py=edited_auth)
        self.assertNotEqual(key(wired), key(unwired))
        missing = files(litellm_caller_auth__py=None)
        self.assertNotEqual(key(missing), key(files(edited("  custom_auth: litellm_caller_auth.caller_auth\n", ""),
                                                    litellm_caller_auth__py=None)))
        logger = (CHART_FILES / "llm_trace_logger.py").read_bytes() + b"\n# edited\n"
        bare = CONFIG.replace('"otel", ', "")
        with_cb = files(bare.replace("callbacks: [", 'callbacks: ["llm_trace_logger.proxy_handler_instance", '),
                        llm_trace_logger__py=logger)
        without_cb = files(bare, llm_trace_logger__py=logger)
        self.assertNotEqual(key(with_cb), key(without_cb))
        pinned = (CHART_FILES / "llm_trace_logger.py").read_bytes()
        self.assertEqual(key(files(bare.replace("callbacks: [", 'callbacks: ["llm_trace_logger.proxy_handler_instance", '),
                                   llm_trace_logger__py=pinned)), key(files(bare, llm_trace_logger__py=pinned)))

    def test_the_key_version_is_in_the_answer_config(self):
        before = classify().answer_config
        original = K.LITELLM_KEY_VERSION
        K.LITELLM_KEY_VERSION = "f" * len(original)
        try:
            self.assertNotEqual(classify().answer_config, before)
        finally:
            K.LITELLM_KEY_VERSION = original

    def test_an_image_version_tag(self):
        self.assertMisses(image="ghcr.io/berriai/litellm:v1.108.19@sha256:" + "1" * 64)

    def test_redaction_on_keys_every_request_on_its_whole_input(self):
        chosen = classify()
        self.assertNotEqual(chosen.redaction, K.REDACTION_NONE)
        for name, value in (("redactor__py", files()["redactor.py"] + b"\n# a fix\n"),
                            ("redaction__yaml", REDACTION_CONFIG.replace('"off"', "mask")),
                            ("litellm_redaction_callback__py", files()["litellm_redaction_callback.py"] + b"# edit\n")):
            with self.subTest(name=name):
                self.assertMisses(files(**{name: value}))

    def test_redaction_switched_on(self):
        self.assertNotEqual(key(unredacted()), key())
        self.assertEqual(classify(unredacted()).redaction, K.REDACTION_NONE)

    def test_the_redaction_hooks_position_among_the_rewriting_hooks(self):
        self.assertMisses(files(CONFIG.replace(
            '"litellm_thinking_replay_callback.proxy_handler_instance", "litellm_cache_control_strip_callback.proxy_handler_instance", "litellm_redaction_callback.proxy_handler_instance"',
            '"litellm_redaction_callback.proxy_handler_instance", "litellm_thinking_replay_callback.proxy_handler_instance", "litellm_cache_control_strip_callback.proxy_handler_instance"')))

    def test_redaction_files_with_the_hook_off(self):
        base = unredacted(redactor__py=b"# redactor v1\n", redaction__yaml=REDACTION_CONFIG)
        for edit in (dict(redactor__py=b"# redactor v2\n", redaction__yaml=REDACTION_CONFIG),
                     dict(redactor__py=b"# redactor v1\n", redaction__yaml=REDACTION_CONFIG.replace('"off"', "mask"))):
            with self.subTest(edit=edit):
                self.assertNotEqual(key(unredacted(**edit)), key(base))


class NeutralTest(unittest.TestCase):
    """A change that cannot change an answer keeps the key."""

    def assertKeeps(self, config_files, image=IMAGE, base=None):
        chosen = classify(config_files, image)
        self.assertTrue(chosen.answer, chosen.fallback)
        self.assertEqual(key(config_files, image), key(files() if base is None else base))

    def test_a_digest_only_change(self):
        self.assertKeeps(files(), image="ghcr.io/berriai/litellm:v1.108.18@sha256:" + "2" * 64)
        self.assertKeeps(files(), image="ghcr.io/berriai/litellm:v1.108.18")

    def test_each_neutral_setting(self):
        edits = {
            ("general_settings", "master_key"): ("os.environ/LITELLM_MASTER_KEY", "os.environ/OTHER_KEY"),
            ("general_settings", "custom_auth"): ("  custom_auth: litellm_caller_auth.caller_auth\n", ""),
            ("litellm_settings", "require_auth_for_metrics_endpoint"): ("endpoint: false", "endpoint: true"),
        }
        self.assertEqual(set(edits), set(K.NEUTRAL_CONFIG_PATHS), "every neutral setting is exercised")
        for path, (old, new) in edits.items():
            with self.subTest(path=path):
                self.assertKeeps(files(edited(old, new)))

    def test_each_neutral_setting_removed(self):
        for old in ("  master_key: os.environ/LITELLM_MASTER_KEY\n", "  require_auth_for_metrics_endpoint: false\n",
                    "  custom_auth: litellm_caller_auth.caller_auth\n"):
            with self.subTest(old=old):
                self.assertKeeps(files(edited(old, "")))

    def test_each_neutral_callback(self):
        bare = CONFIG.replace('"otel", "prometheus", ', "")
        # The trace logger's file at its pin, so its callback can be neutral.
        logger = (CHART_FILES / "llm_trace_logger.py").read_bytes()
        base = files(bare, llm_trace_logger__py=logger)
        self.assertKeeps(base)
        for name in ("prometheus", "otel", "llm_trace_logger.proxy_handler_instance"):
            with self.subTest(name=name):
                self.assertKeeps(files(bare.replace("callbacks: [", f'callbacks: ["{name}", '),
                                       llm_trace_logger__py=logger), base=base)

    def test_each_neutral_file(self):
        self.assertEqual(set(K.NEUTRAL_FILES), {"litellm_caller_auth.py", "llm_trace_logger.py"})
        # The hook goes with the line that wires it in.
        self.assertKeeps(files(edited("  custom_auth: litellm_caller_auth.caller_auth\n", ""),
                               litellm_caller_auth__py=None))
        self.assertKeeps(files(llm_trace_logger__py=(CHART_FILES / "llm_trace_logger.py").read_bytes()))

    def test_an_edit_to_the_call_log_hook_keeps_the_key(self):
        self.assertEqual(K.GUARDED_FILES, (K.CALL_LOG_FILE,))
        logged = CONFIG.replace('callbacks: ["otel", ', f'callbacks: ["otel", "{CALL_LOG_CALLBACK}", ')
        base = files(logged, litellm_call_log_callback__py=(CHART_FILES / K.CALL_LOG_FILE).read_bytes())
        edited_hook = files(logged, litellm_call_log_callback__py=b"# any other bytes\n")
        self.assertKeeps(edited_hook, base=base)
        self.assertIn(K.CALL_LOG_FILE, classify(edited_hook).neutral)
        self.assertNotIn(K.CALL_LOG_FILE, classify(edited_hook).unpinned)


class ImageTest(unittest.TestCase):
    def test_only_a_sha256_digest_after_a_tag_is_stripped(self):
        digest = "@sha256:" + "a" * 64
        for ref, want in (
            ("ghcr.io/berriai/litellm:v1.108.18" + digest, "ghcr.io/berriai/litellm:v1.108.18"),
            ("registry:5000/litellm:v1.2" + digest, "registry:5000/litellm:v1.2"),
            ("ghcr.io/berriai/litellm:1.108.18-stable" + digest, "ghcr.io/berriai/litellm:1.108.18-stable"),
            # Tags that move, or that don't look like a release, keep the digest.
            ("ghcr.io/berriai/litellm:latest" + digest, "ghcr.io/berriai/litellm:latest" + digest),
            ("ghcr.io/berriai/litellm:main" + digest, "ghcr.io/berriai/litellm:main" + digest),
            ("ghcr.io/berriai/litellm:main-v1.2.3" + digest, "ghcr.io/berriai/litellm:main-v1.2.3" + digest),
            ("ghcr.io/berriai/litellm:nightly-2026-12-15" + digest,
             "ghcr.io/berriai/litellm:nightly-2026-12-15" + digest),
            ("registry:5000/litellm:v1" + digest, "registry:5000/litellm:v1" + digest),
            ("ghcr.io/berriai/litellm:stable" + digest, "ghcr.io/berriai/litellm:stable" + digest),
            # Pre-release tags keep the digest too.
            ("ghcr.io/berriai/litellm:v1.108.18-nightly" + digest, "ghcr.io/berriai/litellm:v1.108.18-nightly" + digest),
            ("ghcr.io/berriai/litellm:v1.108.18.rc.1" + digest, "ghcr.io/berriai/litellm:v1.108.18.rc.1" + digest),
            ("ghcr.io/berriai/litellm:v1.108.18-dev" + digest, "ghcr.io/berriai/litellm:v1.108.18-dev" + digest),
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

    def test_a_digest_only_change_misses_without_a_release_tag(self):
        for bare in ("ghcr.io/berriai/litellm@sha256:", "ghcr.io/berriai/litellm:main-stable@sha256:",
                     "ghcr.io/berriai/litellm:latest@sha256:"):
            with self.subTest(bare=bare):
                self.assertNotEqual(key(image=bare + "1" * 64), key(image=bare + "2" * 64))

    def test_no_image_falls_back(self):
        for image in ("", "  "):
            with self.subTest(image=image):
                self.assertEqual(classify(image=image).fallback, K.FALLBACK_NO_IMAGE)


class ChecksumTest(unittest.TestCase):
    """The files must be the ones the LiteLLM pods' checksum/config describes."""

    def test_files_that_do_not_rebuild_the_checksum_fall_back(self):
        live = files()
        pods = files(edited("timeout: 600", "timeout: 30"))
        self.assertEqual(classify(live, checksum=K.chart_checksum(pods)).fallback, K.FALLBACK_CHECKSUM_MISMATCH)
        self.assertEqual(classify(live, checksum="").fallback, K.FALLBACK_NO_CHECKSUM)
        self.assertTrue(classify(live, checksum=K.chart_checksum(live)).answer)

    def test_a_yaml_file_without_its_block_newline_falls_back(self):
        self.assertIsNone(K.chart_checksum(files(redaction__yaml=REDACTION_CONFIG.rstrip("\n"))))

    def test_the_input_names_and_hashes_each_file(self):
        config_files = files()
        digest = {n: K.sha256_hex(v) for n, v in config_files.items()}
        empty = K.sha256_hex(b"")
        expected = (
            f"config.yaml {K.sha256_hex(CONFIG[:-1].encode())}\n"
            f"litellm_thinking_replay_callback.py {digest['litellm_thinking_replay_callback.py']}\n"
            f"litellm_cache_control_strip_callback.py {digest['litellm_cache_control_strip_callback.py']}\n"
            f"litellm_call_log_callback.py {empty}\n"
            f"litellm_caller_auth.py {digest['litellm_caller_auth.py']}\n"
            f"redaction.yaml {K.sha256_hex(REDACTION_CONFIG[:-1].encode())}\n"
            f"trace-redaction.yaml {empty}\n"
            f"redactor.py {digest['redactor.py']}\n"
            f"litellm_redaction_callback.py {digest['litellm_redaction_callback.py']}\n"
            f"litellm_oauth2_callback.py {empty}\nllm_trace_logger.py {empty}\n"
            f"litellm_session_affinity_callback.py {empty}\n"
            f"litellm_vertex_discovery.py {empty}\n"
        )
        self.assertEqual(K.chart_checksum(config_files), K.sha256_hex(expected.encode()))

    def test_bytes_moved_across_a_file_boundary_move_the_checksum(self):
        a = files(litellm_thinking_replay_callback__py="# one\n# two\n", litellm_cache_control_strip_callback__py="")
        b = files(litellm_thinking_replay_callback__py="# one\n", litellm_cache_control_strip_callback__py="# two\n")
        self.assertNotEqual(K.chart_checksum(a), K.chart_checksum(b))


class ReaderTest(unittest.TestCase):
    """What the config.yaml reader refuses falls back to the full key."""

    def test_the_refused_characters_are_exactly_the_controls_and_unicode_breaks(self):
        expected = (set(range(0x00, 0x0A)) | set(range(0x0B, 0x20)) | set(range(0x7F, 0xA0))
                    | {0x2028, 0x2029, 0xFEFF})
        refused = {c for c in range(0x110000) if K.REFUSED_CHARS_RE.match(chr(c))}
        self.assertEqual(refused, expected)

    def test_the_answer_config_drops_only_neutral_lines(self):
        read = K.answer_config_yaml(CONFIG, PINNED)
        for gone in ("master_key", "custom_auth", "require_auth", '"otel"', '"prometheus"', "litellm_redaction_callback"):
            self.assertNotIn(gone, read.text)
        for kept in ("model_list:", "thinking", "general_settings:", "router_settings:", "fallbacks", "timeout",
                     "num_retries", "retry_after", "budget_limit",
                     "litellm_thinking_replay_callback", "litellm_cache_control_strip_callback"):
            self.assertIn(kept, read.text)
        self.assertEqual(read.redaction_position, 2)

    def test_refusals(self):
        refused = [
            ("tab", CONFIG.replace("  master_key", "\tmaster_key")),
            ("tab in a value", edited("timeout: 600", "timeout:\t600")),
            ("duplicate key", CONFIG + "litellm_settings:\n  drop_params: true\n"),
            ("anchor in a neutral setting", edited("os.environ/LITELLM_MASTER_KEY", "&k os.environ/LITELLM_MASTER_KEY")),
            # A neutral-looking line anchors a keyed subtree that a model then merges.
            ("anchor and merge", CONFIG.replace("router_settings:\n", "router_settings:\n  &rs\n")
             + "model_list_extra:\n  - model_name: m\n    litellm_params:\n      <<: *rs\n"),
            ("alias", edited("timeout: 600", "timeout: *t")),
            ("tag", edited("timeout: 600", "timeout: !!str 600")),
            ("merge key", edited("  timeout: 600\n", "  timeout: 600\n  <<: {num_retries: 9}\n")),
            ("merge key with a plain value", edited("  timeout: 600\n", "  timeout: 600\n  <<: x\n")),
            # A quote mid-scalar opens nothing in YAML: the anchor is real, and
            # the keyed line's alias uses it. Refused wherever the character sits.
            ("anchor behind a mid-scalar quote",
             edited("  master_key: os.environ/LITELLM_MASTER_KEY\n", '  master_key: [a", &m temperature, b"]\n',
                    edited("  - model_name: hermes-agent\n",
                           '      additional_drop_params: [c", *m, d"]\n  - model_name: hermes-agent\n'))),
            ("anchor in a quoted value", edited('time_period: "1d"', 'time_period: "&1d"')),
            ("alias in a comment", edited("  timeout: 600\n", "  timeout: 600  # *t\n")),
            ("root indent", "  " + CONFIG),
            ("block scalar under a neutral key", edited("  master_key: os.environ/LITELLM_MASTER_KEY\n",
                                                        "  master_key: |\n    os.environ/LITELLM_MASTER_KEY\n")),
            ("multi-line flow", edited('thinking: {"type": "enabled"}\n  - model_name: hermes',
                                       'thinking: {"type":\n "enabled"}\n  - model_name: hermes')),
            ("unterminated quote", edited('time_period: "1d"', 'time_period: "1d')),
            ("block callbacks", CONFIG.replace('callbacks: ["otel", ', 'callbacks:\n  - "otel"\n  - ')),
            ("odd callback name", CONFIG.replace('"otel"', '"otel\\u0020"')),
            ("document marker", "---\n" + CONFIG),
            ("complex key", CONFIG + "? general_settings\n: {}\n"),
            ("redaction twice", CONFIG.replace('["otel", ', '["litellm_redaction_callback.proxy_handler_instance", ')),
        ]
        # Line breaks PyYAML honours and a "\n"-only reader would not: each
        # hides a reroute behind a neutral line.
        for name, char in (("carriage return", "\r"), ("next line", "\x85"), ("line separator", "\u2028"),
                           ("paragraph separator", "\u2029"), ("vertical tab", "\x0b"), ("form feed", "\x0c"),
                           ("NUL", "\x00"), ("DEL", "\x7f"), ("C1", "\x9b"), ("byte-order mark", "\ufeff")):
            refused.append((name, edited("  timeout: 600\n", f"  timeout: 600{char}  model_group_alias: x\n")))
        for name, config in refused:
            with self.subTest(name=name):
                chosen = classify(files(config))
                self.assertFalse(chosen.answer)
                self.assertEqual(chosen.fallback, K.FALLBACK_CONFIG_UNPARSED)

    def test_a_scalar_continuation_is_never_a_setting(self):
        # `inner` holds a string here; the indented line is part of it.
        config = CONFIG.replace("general_settings:\n  master_key: os.environ/LITELLM_MASTER_KEY\n",
                                "general_settings:\n  inner: some text\n    master_key: os.environ/LITELLM_MASTER_KEY\n")
        read = K.answer_config_yaml(config, PINNED)
        self.assertIn("master_key: os.environ/LITELLM_MASTER_KEY", read.text)
        # Under a top-level key with a value, the indented line still continues it.
        config = CONFIG.replace("general_settings:\n  master_key: os.environ/LITELLM_MASTER_KEY\n",
                                "general_settings: some text\n  master_key: os.environ/LITELLM_MASTER_KEY\n")
        self.assertIn("master_key: os.environ/LITELLM_MASTER_KEY", K.answer_config_yaml(config, PINNED).text)

    def test_a_block_indicator_on_a_top_level_or_neutral_key_falls_back(self):
        for indicator in ("|", ">", "|-", ">-", "|+", "|2"):
            for old, new in (("general_settings:\n", f"general_settings: {indicator}\n"),
                             ("  master_key: os.environ/LITELLM_MASTER_KEY\n",
                              f"  master_key: {indicator}\n    os.environ/LITELLM_MASTER_KEY\n"),
                             ("  require_auth_for_metrics_endpoint: false\n",
                              f"  require_auth_for_metrics_endpoint: {indicator}\n    false\n")):
                with self.subTest(indicator=indicator, line=new.split(":")[0]):
                    self.assertEqual(classify(files(edited(old, new))).fallback, K.FALLBACK_CONFIG_UNPARSED)
                # An empty block scalar, with nothing under it to continue.
                empty = edited("  master_key: os.environ/LITELLM_MASTER_KEY\n", f"  master_key: {indicator}\n")
                self.assertEqual(classify(files(empty)).fallback, K.FALLBACK_CONFIG_UNPARSED)

    def test_a_quote_inside_a_plain_scalar_falls_back(self):
        """A quote opens only where a scalar starts; read anywhere else, it can hide keyed lines.

        Both twins (and the same with the quotes swapped) gave one answer
        config for different models and max_tokens before the reader refused them.
        """
        twin = (
            "model_list:\n"
            "  - model_name: model-default\n"
            "    model_info:\n"
            "      x{q1}y: {q2}c{q1} # d\n"
            "general_settings:\n"
            "  master_key:\n"
            "      z{q2} # {q2}\n"
            "    litellm_params:\n"
            "      model: {model}\n"
            "      max_tokens: {tokens}\n"
            "litellm_settings:\n"
            '  callbacks: ["prometheus"]\n'
        )
        for q1, q2 in (("'", '"'), ('"', "'")):
            for model, tokens in (("gemini/gemini-3.8-flash", 8192), ("gemini/some-other-model", 16)):
                with self.subTest(q1=q1, model=model):
                    config = twin.format(q1=q1, q2=q2, model=model, tokens=tokens)
                    with self.assertRaises(K.Unparsed):
                        K.answer_config_yaml(config, PINNED)
        # A quote after a run of dashes, or after `,`, `{` or `[` outside a flow
        # collection, is part of a plain scalar too: each gave one answer config
        # for both models in this template.
        template = (
            "model_list:\n"
            "  - model_name: model-default\n"
            "    model_info:\n"
            "      {op}\n"
            "general_settings:\n"
            "  master_key:\n"
            "      ' # '\n"
            "    litellm_params:\n"
            "      model: {model}\n"
            "      max_tokens: {tokens}\n"
            "litellm_settings:\n"
            '  callbacks: ["prometheus"]\n'
        )
        operators = ("-- \"x: 'c\" # d", "b,\"x: 'c\" # d", "b{\"x: 'c\"} # d", "b[\"x: 'c\"] # d",
                     "- -- \"x: 'c\" # d")
        for op in operators:
            for model, tokens in (("gemini/gemini-3.8-flash", 8192), ("gemini/some-other-model", 16)):
                with self.subTest(op=op, model=model):
                    with self.assertRaises(K.Unparsed):
                        K.answer_config_yaml(template.format(op=op, model=model, tokens=tokens), PINNED)
            with self.subTest(op=op, alone=True):
                with self.assertRaises(K.Unparsed):
                    K._code(op)
        for line in ("  a: it's", '  a: say "hi"', "  a: [x, y'z]", "  a: -'x'", "  a:'x'", "  -'x'",
                     '  a: b["x"]', "  a: b{'x'}", '  b,"x"', '  a: x, "y"', '  a: [x]"y"', '  -- "x"',
                     '  - -- "x"', '  a: b - "x"', '  "k": "v"', '  - a: b: "c"', '  a: {k:"v"}'):
            with self.subTest(line=line):
                with self.assertRaises(K.Unparsed):
                    K.answer_config_yaml("general_settings:\n" + line + "\n", PINNED)
        for line in ("  a: 'x'", '  a: "x"', '  a: ["x", \'y\']', '  a: {"k": "v"}', '  - "x"', '  a: ["x","y"]',
                     '  - - "x"', '  - a: ["x"]', '  a: [["x"], {"k": ["y"]}]', '  a: {k: "v"}', "  'k'"):
            with self.subTest(line=line):
                K.answer_config_yaml("general_settings:\n" + line + "\n", PINNED)

    def test_a_no_break_space_never_makes_a_value_neutral(self):
        nbsp = "\u00a0"
        self.assertNotIn(nbsp, K.REFUSED_CHARS_RE.pattern)
        auth = files(CONFIG.replace("custom_auth: litellm_caller_auth.caller_auth",
                                    "custom_auth: litellm_caller_auth.caller_auth" + nbsp))
        self.assertTrue(classify(auth).answer)
        self.assertNotEqual(key(auth), key())
        self.assertNotEqual(key(auth), key(files(edited("  custom_auth: litellm_caller_auth.caller_auth\n", ""))))
        callback = files(CONFIG.replace('"otel"', '"otel' + nbsp + '"'))
        self.assertEqual(classify(callback).fallback, K.FALLBACK_CONFIG_UNPARSED)
        # Unquoted, the name keeps the no-break space YAML keeps.
        unquoted = files(CONFIG.replace('["otel", "prometheus", ', '[otel' + nbsp + ', "prometheus", '))
        self.assertEqual(classify(unquoted).fallback, K.FALLBACK_CONFIG_UNPARSED)

    def test_a_no_break_space_at_either_end_of_the_callbacks_falls_back(self):
        """PyYAML keeps it in the first or last name: `\\u00a0otel` is not the neutral `otel`."""
        nbsp = "\u00a0"
        for config in (CONFIG.replace('["otel", ', "[" + nbsp + "otel, "),
                       CONFIG.replace('proxy_handler_instance"]', 'proxy_handler_instance"' + nbsp + "]")):
            with self.subTest(config=config[:200]):
                self.assertEqual(classify(files(config)).fallback, K.FALLBACK_CONFIG_UNPARSED)

    def test_a_block_indicator_alone_on_its_line_falls_back(self):
        """PyYAML reads `general_settings` as the string below a lone `|`, which hides the keys in it."""
        for text in ("general_settings:\n  |\n  master_key: one\n",
                     "litellm_settings:\n  >\n  require_auth_for_metrics_endpoint: true\n"):
            with self.subTest(text=text):
                with self.assertRaises(K.Unparsed):
                    K.answer_config_yaml(text, frozenset())

    def test_a_line_continuing_custom_auth_falls_back(self):
        """PyYAML reads `litellm_caller_auth.caller_auth .evil`, another hook than the neutral one."""
        config = edited("  custom_auth: litellm_caller_auth.caller_auth\n",
                        "  custom_auth: litellm_caller_auth.caller_auth\n    .evil\n")
        self.assertEqual(classify(files(config)).fallback, K.FALLBACK_CONFIG_UNPARSED)

    def test_a_hash_after_no_space_is_part_of_custom_auth(self):
        """PyYAML reads `litellm_caller_auth.caller_auth#evil` whole: no comment, so not the neutral value."""
        config = files(CONFIG.replace("custom_auth: litellm_caller_auth.caller_auth",
                                      "custom_auth: litellm_caller_auth.caller_auth#evil"))
        self.assertTrue(classify(config).answer)
        self.assertNotEqual(key(config), key())

    def test_a_quote_after_a_key_the_reader_cannot_name_falls_back(self):
        """Only the line's first `KEY: ` starts a scalar; a later `word: ` (here in the key `x.y z`) does not."""
        for value in ('"a # b"', "[a, b]"):
            with self.subTest(value=value):
                config = edited("  timeout: 600\n", f"  timeout: 600\n  x.y z: {value}\n")
                self.assertEqual(classify(files(config)).fallback, K.FALLBACK_CONFIG_UNPARSED)

    def test_a_flow_collection_inside_a_plain_flow_scalar_falls_back(self):
        """`[a{b: 1}]`: the `{` follows no `[`, `{`, `,` or `: `, so it opens nothing to the reader; PyYAML refuses it."""
        for value in ("[a{b: 1}]", "{k: v[x]}"):
            with self.subTest(value=value):
                self.assertEqual(classify(files(edited("timeout: 600", f"timeout: {value}"))).fallback,
                                 K.FALLBACK_CONFIG_UNPARSED)

    def test_a_quoted_or_nested_key_is_keyed(self):
        for config in (CONFIG.replace("  master_key:", '  "master_key":'),
                       CONFIG.replace("general_settings:\n  master_key", "general_settings:\n  inner:\n    master_key"),
                       # The whole path decides, not its last two steps.
                       CONFIG + "elsewhere:\n  general_settings:\n    master_key: os.environ/OTHER_MASTER_KEY\n"):
            with self.subTest(config=config[-200:]):
                text = K.answer_config_yaml(config, PINNED).text
                self.assertTrue("os.environ/LITELLM_MASTER_KEY" in text or "os.environ/OTHER_MASTER_KEY" in text)

    def test_a_neutral_name_nested_under_another_key_is_keyed(self):
        base = CONFIG + "elsewhere:\n  general_settings:\n    master_key: a\n"
        self.assertNotEqual(key(files(base)), key(files(base.replace("master_key: a", "master_key: b"))))

    def test_missing_or_broken_inputs_fall_back(self):
        self.assertEqual(classify(files(config__yaml=None)).fallback, K.FALLBACK_NO_CONFIG)
        self.assertEqual(classify(files(config__yaml=b"\xff\xfe\n")).fallback, K.FALLBACK_CONFIG_UNPARSED)
        self.assertEqual(classify(files(redactor__py=None)).fallback, K.FALLBACK_REDACTION_FILES_MISSING)
        self.assertEqual(K.load("answer", "", IMAGE, "c").fallback, K.FALLBACK_NO_CONFIG_DIR)
        self.assertEqual(K.load("answer", "/nonexistent/litellm-config", IMAGE, "c").fallback, K.FALLBACK_UNREADABLE)
        with self.assertRaises(ValueError):
            K.load("partial", "", IMAGE, "c")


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

    def proxy(self, config_files, name="cm", mode="shadow", checksum=None, image=IMAGE, key_mode="answer", build="r"):
        directory = self.config_dir(config_files, name) if config_files is not None else ""
        config = replay_proxy.Config(
            mode=mode, allow_serve=mode == "replay", cache_dir=self.cache_dir,
            store_dir=os.path.join(self.root, "store-" + build), log_dir=os.path.join(self.root, "logs-" + build),
            redactor_path=REDACTOR, transcript_rules_path=RULES,
            litellm_config_checksum=K.chart_checksum(config_files or {}) if checksum is None else checksum,
            litellm_image=image, litellm_key_mode=key_mode, litellm_config_dir=directory, job_build=build)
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
        config_files = files()
        checksum = K.chart_checksum(config_files)
        full = self.proxy(config_files, key_mode="full")
        line = full.analyze(BODY, time.time(), self.upstream({"role": "assistant", "content": "3"}))
        old = normalizer.fingerprint(normalizer.normalize_request(BODY, time.time()),
                                     normalizer.KeyContext(checksum, IMAGE))
        self.assertEqual(line["fingerprint"], old)
        self.assertIsNone(line["litellm_answer_config"])
        start = full.startup_line()
        self.assertEqual((start["litellm_key"], start["litellm_key_fallback"]), ("full", "mode_full"))
        answer = self.proxy(config_files, name="cm2", build="s")
        self.assertEqual(answer.startup_line()["litellm_key"], "answer")
        self.assertNotEqual(answer.analyze(BODY, time.time(), self.upstream({"role": "assistant", "content": "3"}))
                            ["fingerprint"], old)
        self.assertEqual(replay_proxy.Config.from_env({"REPLAY_LITELLM_KEY": "full"}).litellm_key_mode, "full")
        self.assertEqual(replay_proxy.Config.from_env({}).litellm_key_mode, "answer")
        self.assertEqual(replay_proxy.Config.from_env({"REPLAY_LITELLM_CONFIG_DIR": "/etc/x"}).litellm_config_dir,
                         "/etc/x")

    def test_a_checksum_the_files_do_not_rebuild_gives_the_full_key(self):
        proxy = self.proxy(files(), checksum="0" * 64)
        start = proxy.startup_line()
        self.assertEqual((start["litellm_key"], start["litellm_key_fallback"]), ("full", "config_checksum_mismatch"))

    def test_an_unknown_key_mode_refuses_to_start(self):
        with self.assertRaises(ValueError):
            self.proxy(None, key_mode="partial")

    def test_nothing_from_the_configmap_is_logged(self):
        config = edited("  master_key: os.environ/LITELLM_MASTER_KEY\n", f"  master_key: {PLANTED}\n")
        config = edited("      thinking: {\"type\": \"enabled\"}\n  - model_name: hermes",
                        f"      api_key: {PLANTED}\n      thinking: {{\"type\": \"enabled\"}}\n  - model_name: hermes",
                        config)
        planted = files(config, litellm_thinking_replay_callback__py=f"TOKEN = '{PLANTED}'\n",
                        litellm_caller_auth__py=f"TOKEN = '{PLANTED}'\n",
                        **{f"hook_{PLANTED}__py": f"# {PLANTED}\n"})
        for config_files, name in ((planted, "cm"), (files(config + "\tbroken: x\n"), "broken")):
            with self.subTest(name=name):
                proxy = self.proxy(config_files, name=name, build=name)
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
        recorder = self.proxy(files(), mode="record", build="x")
        line = recorder.analyze(BODY, time.time(), self.upstream(answer))
        self.assertTrue(line["recorded"])
        self.assertEqual(line["litellm_redaction"], classify().redaction)
        recorded_checksum = line["litellm_config_checksum"]
        neutral = files(edited("os.environ/LITELLM_MASTER_KEY", "os.environ/ROTATED_MASTER_KEY"))
        replayer = self.proxy(neutral, name="cm2", mode="replay",
                              image="ghcr.io/berriai/litellm:v1.108.18@sha256:" + "2" * 64)
        self.assertNotEqual(replayer.config.litellm_config_checksum, recorded_checksum)
        hit, refused = replayer.lookup(BODY, time.time())
        self.assertIsNone(refused)
        self.assertEqual(hit[0]["content"], answer["content"])
        served = replayer.served_fields(hit[1])
        self.assertEqual((served["served_litellm_config_checksum"], served["served_litellm_image"]),
                         (recorded_checksum, IMAGE))
        model = files(CONFIG.replace("gemini-3.8-flash", "gemini-3.9-pro"))
        other = self.proxy(model, name="cm3", mode="replay", build="y")
        self.assertEqual(other.lookup(BODY, time.time()), (None, None))


if __name__ == "__main__":
    unittest.main()
