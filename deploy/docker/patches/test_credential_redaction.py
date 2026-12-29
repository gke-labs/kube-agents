"""Unit tests for credential_redaction.py and apply_credential_redaction.py.

Nothing here imports Hermes: the module defers every ``agent.redact`` import to
call time, and the tests hand it a stand-in redactor. What the real engine does
with the registered pattern is ``verify_credential_redaction.py``'s job, inside
the image.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import re
import time
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import apply_credential_redaction
import credential_redaction as cr

REPO_ROOT = Path(__file__).resolve().parents[3]
GATEWAY_REDACTOR = REPO_ROOT / "agents" / "chat" / "defaults" / "plugins" / "common" / "redactor.py"

TOKEN = "ya29." + "A" * 40
TOKEN_RE = re.compile(cr.GCP_OAUTH_TOKEN_PATTERN)


def stub_redact(text: str, **_kwargs) -> str:
    """A stand-in for redact_sensitive_text: masks the token shape, nothing else; ``force`` is accepted."""
    return TOKEN_RE.sub(lambda m: m.group(0)[:6] + "..." + m.group(0)[-4:], text)


# A shape Hermes' prefix list masks and the shared module does not (``hf_``), built by
# concatenation so no token-shaped literal sits in the file.
HERMES_ONLY_SHAPE = "hf_" + "AbCdEfGhIj" * 3


def opt_out_aware_redact(text: str, *, force: bool = False, **_kwargs) -> str:
    """A stand-in that honours the profile opt-out unless forced, like upstream."""
    return text.replace(HERMES_ONLY_SHAPE, "xoxb-...ghij") if force else text


class FakeStream(io.StringIO):
    def __init__(self, tty: bool = False) -> None:
        super().__init__()
        self.tty = tty
        self.flushes = 0

    def isatty(self) -> bool:
        return self.tty

    def fileno(self) -> int:
        return 42

    def flush(self) -> None:
        self.flushes += 1
        super().flush()


class PatternTest(unittest.TestCase):
    def test_the_pattern_is_the_gateway_redactors(self):
        spec = importlib.util.spec_from_file_location("gateway_redactor", GATEWAY_REDACTOR)
        module = importlib.util.module_from_spec(spec)
        # Its frozen dataclasses resolve annotations through sys.modules.
        with mock.patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
        self.assertEqual(
            cr.GCP_OAUTH_TOKEN_PATTERN, module.AuditRedactor.GCP_OAUTH_TOKEN_PATTERN.pattern
        )

    def test_the_pattern_starts_with_a_literal_prefix(self):
        # Upstream's registry refuses a pattern whose leading literal is under
        # two characters; ``ya29`` is the literal before the first escape.
        self.assertTrue(cr.GCP_OAUTH_TOKEN_PATTERN.startswith("ya29"))
        self.assertTrue(TOKEN_RE.fullmatch(TOKEN))
        self.assertIsNone(TOKEN_RE.search("ya29.tooshort"))


class RedactToolArgumentTest(unittest.TestCase):
    def test_a_terminal_command_is_redacted_in_a_copy(self):
        args = {"command": f"curl -H 'Authorization: Bearer {TOKEN}'", "timeout": 5}
        out = cr.redact_tool_argument_for_display("terminal", args, stub_redact)
        self.assertNotIn(TOKEN, out["command"])
        self.assertEqual(out["timeout"], 5)
        self.assertIn(TOKEN, args["command"], "the caller's dict must not be mutated")

    def test_execute_code_source_is_redacted(self):
        out = cr.redact_tool_argument_for_display("execute_code", {"code": f"t='{TOKEN}'"}, stub_redact)
        self.assertNotIn(TOKEN, out["code"])

    def test_other_tools_and_shapes_pass_through_untouched(self):
        for tool, args in (
            ("web_search", {"query": TOKEN}),
            ("terminal", {"command": ["not", "a", "string"]}),
            ("terminal", {"cwd": "/tmp"}),
            ("terminal", None),
        ):
            with self.subTest(tool=tool, args=args):
                out = cr.redact_tool_argument_for_display(tool, args, stub_redact)
                self.assertIs(out, args)


class RedactingTextStreamTest(unittest.TestCase):
    def setUp(self):
        self.inner = FakeStream()
        self.stream = cr.RedactingTextStream(self.inner, stub_redact)

    def test_a_token_split_across_two_writes_is_masked(self):
        self.stream.write("export TOKEN=" + TOKEN[:12])
        self.assertEqual(self.inner.getvalue(), "", "a partial line is held")
        self.stream.write(TOKEN[12:] + "\n")
        self.assertNotIn(TOKEN, self.inner.getvalue())
        self.assertEqual(self.inner.getvalue(), f"export TOKEN={TOKEN[:6]}...{TOKEN[-4:]}\n")

    def test_lines_without_a_secret_pass_byte_for_byte(self):
        text = "┊ 💻 $  kubectl get pods\nBearer as a plain word\n\n  trailing  \n"
        self.stream.write(text)
        self.assertEqual(self.inner.getvalue(), text)

    def test_several_lines_in_one_write_are_each_redacted(self):
        self.stream.write(f"a {TOKEN}\nb {TOKEN}\nc")
        self.assertEqual(self.inner.getvalue().count("..."), 2)
        self.assertTrue(self.inner.getvalue().endswith("\n"))

    def test_flush_carries_the_partial_line_and_flushes_inner(self):
        self.stream.write("last words " + TOKEN)
        self.stream.flush()
        self.assertEqual(self.inner.getvalue(), f"last words {TOKEN[:6]}...{TOKEN[-4:]}")
        self.assertEqual(self.inner.flushes, 1)
        self.stream.flush()
        self.assertEqual(self.inner.getvalue(), f"last words {TOKEN[:6]}...{TOKEN[-4:]}")

    def test_an_overlong_partial_line_is_written_rather_than_held(self):
        self.stream.write("x" * (cr.MAX_PENDING_CHARS + 1))
        self.assertEqual(len(self.inner.getvalue()), cr.MAX_PENDING_CHARS + 1)

    def test_writelines_and_the_return_value(self):
        self.assertEqual(self.stream.write("abc\n"), 4)
        self.stream.writelines(["one\n", "two\n"])
        self.assertEqual(self.inner.getvalue(), "abc\none\ntwo\n")

    def test_non_string_writes_are_coerced(self):
        self.stream.write(42)
        self.stream.write("\n")
        self.assertEqual(self.inner.getvalue(), "42\n")

    def test_stream_protocol_is_delegated(self):
        self.assertEqual(self.stream.fileno(), 42)
        self.assertFalse(self.stream.isatty())
        self.assertEqual(self.stream.encoding, self.inner.encoding)
        self.assertEqual(self.stream.errors, self.inner.errors)
        self.assertIs(self.stream.closed, False)
        self.assertTrue(getattr(self.stream, cr.WRAPPED_MARKER))
        with self.assertRaises(AttributeError):
            getattr(self.stream, "_no_such_private_attribute")

    def test_bytes_through_buffer_share_the_line_buffer(self):
        # prompt_toolkit writes the completion line through stdout.buffer.
        self.assertTrue(hasattr(self.stream, "buffer"))
        self.stream.write("text-first ")
        written = self.stream.buffer.write(("bytes " + TOKEN + "\n").encode("utf-8"))
        self.assertEqual(written, len("bytes " + TOKEN + "\n"))
        self.assertEqual(self.inner.getvalue(), f"text-first bytes {TOKEN[:6]}...{TOKEN[-4:]}\n")
        self.stream.buffer.write(b"\xff partial")
        self.stream.buffer.flush()
        self.assertTrue(self.inner.getvalue().endswith("\ufffd partial"))
        self.assertEqual(self.inner.flushes, 1)

    def test_close_drains_then_closes(self):
        self.stream.write("tail")
        self.stream.close()
        self.assertTrue(self.inner.closed)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.out = FakeStream()
        self.err = FakeStream()
        patcher_out = mock.patch.object(sys, "stdout", self.out)
        patcher_err = mock.patch.object(sys, "stderr", self.err)
        patcher_out.start()
        patcher_err.start()
        self.addCleanup(patcher_out.stop)
        self.addCleanup(patcher_err.stop)

    def install(self, environ):
        return cr.install_worker_transcript_redaction(environ=environ, redact=stub_redact)

    def test_a_worker_gets_both_streams_wrapped(self):
        self.assertTrue(self.install({cr.WORKER_TASK_ENV: "t_123"}))
        self.assertIsInstance(sys.stdout, cr.RedactingTextStream)
        self.assertIsInstance(sys.stderr, cr.RedactingTextStream)
        print("hello " + TOKEN)
        print("oops " + TOKEN, file=sys.stderr)
        self.assertNotIn(TOKEN, self.out.getvalue())
        self.assertNotIn(TOKEN, self.err.getvalue())
        self.assertIn("hello ya29.A", self.out.getvalue())

    def test_no_op_without_the_task_variable(self):
        self.assertFalse(self.install({}))
        self.assertFalse(self.install({cr.WORKER_TASK_ENV: ""}))
        self.assertIs(sys.stdout, self.out)
        self.assertIs(sys.stderr, self.err)

    def test_no_op_on_a_terminal(self):
        self.out.tty = True
        self.assertFalse(self.install({cr.WORKER_TASK_ENV: "t_123"}))
        self.assertIs(sys.stdout, self.out)
        self.assertIs(sys.stderr, self.err)

    def test_a_second_call_does_not_stack_a_wrapper(self):
        env = {cr.WORKER_TASK_ENV: "t_123"}
        self.assertTrue(self.install(env))
        first_out, first_err = sys.stdout, sys.stderr
        self.assertFalse(self.install(env))
        self.assertIs(sys.stdout, first_out)
        self.assertIs(sys.stderr, first_err)

    def test_a_tty_stderr_is_left_alone(self):
        self.err.tty = True
        self.assertTrue(self.install({cr.WORKER_TASK_ENV: "t_123"}))
        self.assertIsInstance(sys.stdout, cr.RedactingTextStream)
        self.assertIs(sys.stderr, self.err)

    def test_install_or_report_writes_a_failure_to_stderr(self):
        with mock.patch.object(cr, "install_worker_transcript_redaction", side_effect=RuntimeError("boom")):
            self.assertFalse(cr.install_or_report())
        self.assertIn(cr.INSTALL_FAILURE_PREFIX, self.err.getvalue())
        self.assertIn("boom", self.err.getvalue())

    def test_the_default_redactor_is_the_forced_upstream_call(self):
        calls = []

        def fake_redact_sensitive_text(text, **kwargs):
            calls.append(kwargs)
            return text.replace(TOKEN, "<masked>")

        fake_module = mock.Mock(redact_sensitive_text=fake_redact_sensitive_text)
        with mock.patch.dict(sys.modules, {"agent": mock.Mock(), "agent.redact": fake_module}):
            self.assertTrue(cr.install_worker_transcript_redaction(environ={cr.WORKER_TASK_ENV: "t_1"}))
            print(TOKEN)
        self.assertEqual(self.out.getvalue(), "<masked>\n")
        self.assertEqual(calls, [{"force": True}])


#: The three upstream sites, reduced to the text the applier anchors on.

RULES_YAML = """\
ip:
  action: pseudonym
  allowCidrs: [127.0.0.0/8]
rules:
  - name: cluster-name
    literal: prod-eu-1
    action: mask
  - name: project
    pattern: "acme-[a-z]+-prod"
    action: pseudonym
"""


class OperatorRulesTest(unittest.TestCase):
    """The operator's rule file, applied after the upstream redactor (issue #1985)."""

    def setUp(self):
        cr.reset_operator_rules()
        self.addCleanup(cr.reset_operator_rules)
        self.tmp = Path(tempfile.mkdtemp())
        self.rule_file = self.tmp / "redaction.yaml"
        self.rule_file.write_text(RULES_YAML)
        self.env = {
            cr.RULE_FILE_ENV: str(self.rule_file),
            cr.REDACTOR_MODULE_ENV: str(GATEWAY_REDACTOR),
        }

    def switched_off(self):
        env = {k: v for k, v in os.environ.items() if k != cr.RULE_FILE_ENV}
        return mock.patch.dict(os.environ, env, clear=True)

    def test_without_the_variable_nothing_changes(self):
        with self.switched_off():
            self.assertFalse(cr.disk_redaction_enabled())
            self.assertIs(cr.install_operator_rules(stub_redact), stub_redact)
            self.assertEqual(cr.apply_operator_rules("prod-eu-1 at 10.1.2.3"), "prod-eu-1 at 10.1.2.3")

    def test_the_projected_file_at_the_fixed_path_is_the_switch(self):
        with self.switched_off(), mock.patch.object(cr, "DEFAULT_RULE_FILE", str(self.rule_file)):
            with mock.patch.dict(os.environ, {cr.REDACTOR_MODULE_ENV: str(GATEWAY_REDACTOR)}):
                self.assertTrue(cr.disk_redaction_enabled())
                self.assertEqual(cr.rule_file_path(), str(self.rule_file))
                redact = cr.install_operator_rules(stub_redact)
                self.assertIn("[REDACTED_CLUSTER_NAME]", redact("prod-eu-1"))

    def test_the_variable_overrides_the_fixed_path(self):
        other = self.tmp / "other.yaml"
        other.write_text("rules:\n  - name: other\n    literal: other-name\n")
        with mock.patch.dict(os.environ, {**self.env, cr.RULE_FILE_ENV: str(other)}):
            with mock.patch.object(cr, "DEFAULT_RULE_FILE", str(self.rule_file)):
                self.assertEqual(cr.rule_file_path(), str(other))

    def test_the_path_is_resolved_once(self):
        with self.switched_off(), mock.patch.object(cr, "DEFAULT_RULE_FILE", str(self.tmp / "absent.yaml")):
            self.assertFalse(cr.disk_redaction_enabled())
            (self.tmp / "absent.yaml").write_text(RULES_YAML)
            self.assertFalse(cr.disk_redaction_enabled())

    def test_the_rules_apply_after_the_upstream_redactor(self):
        with mock.patch.dict(os.environ, self.env):
            self.assertTrue(cr.disk_redaction_enabled())
            redact = cr.install_operator_rules(stub_redact)
            out = redact(
                f"deploy {TOKEN} to prod-eu-1 (acme-web-prod) at 10.1.2.3 and 127.0.0.1"
            )
        self.assertNotIn(TOKEN, out)
        self.assertIn("[REDACTED_CLUSTER_NAME]", out)
        self.assertNotIn("acme-web-prod", out)
        self.assertRegex(out, r"\[project:[0-9a-f]{12}\]")
        self.assertNotIn("10.1.2.3", out)
        self.assertIn("127.0.0.1", out)
        self.assertTrue(getattr(redact, cr.RULES_INSTALLED_MARKER))
        self.assertIs(cr.install_operator_rules(redact), redact)

    def test_keyword_arguments_reach_the_upstream_redactor(self):
        seen = {}

        def upstream(text, *, force=False, code_file=False):
            seen.update(force=force, code_file=code_file)
            return text

        with mock.patch.dict(os.environ, self.env):
            redact = cr.install_operator_rules(upstream)
            self.assertEqual(redact("plain", force=True, code_file=True), "plain")
        self.assertEqual(seen, {"force": True, "code_file": True})

    def test_an_empty_text_passes_through(self):
        with mock.patch.dict(os.environ, self.env):
            redact = cr.install_operator_rules(stub_redact)
            self.assertEqual(redact(""), "")

    def test_a_bad_rule_raises_and_names_the_file(self):
        self.rule_file.write_text("rules:\n  - name: bad\n    literal: ''\n")
        with mock.patch.dict(os.environ, self.env):
            with self.assertRaises(ValueError) as ctx:
                cr.install_operator_rules(stub_redact)
        self.assertIn(str(self.rule_file), str(ctx.exception))
        self.assertTrue(str(ctx.exception).startswith(cr.RULE_FILE_ENV + ":"))

    def test_an_error_on_the_projected_file_names_the_file_not_the_variable(self):
        self.rule_file.write_text("rules:\n  - name: bad\n    literal: ''\n")
        with self.switched_off(), mock.patch.object(cr, "DEFAULT_RULE_FILE", str(self.rule_file)):
            with mock.patch.dict(os.environ, {cr.REDACTOR_MODULE_ENV: str(GATEWAY_REDACTOR)}):
                with self.assertRaises(ValueError) as ctx:
                    cr.install_operator_rules(stub_redact)
        self.assertTrue(str(ctx.exception).startswith(cr.RULE_FILE_SOURCE_NAME + ":"))
        self.assertNotIn(cr.RULE_FILE_ENV, str(ctx.exception))

    def test_a_missing_redactor_module_raises_naming_the_path(self):
        with mock.patch.dict(os.environ, {**self.env, cr.REDACTOR_MODULE_ENV: str(self.tmp / "nowhere.py")}):
            with self.assertRaises(ValueError) as ctx:
                cr.install_operator_rules(stub_redact)
        self.assertIn("nowhere.py", str(ctx.exception))

    def test_the_default_redactor_module_is_where_the_image_puts_the_plugins(self):
        dockerfile = (REPO_ROOT / "deploy" / "docker" / "Dockerfile").read_text()
        self.assertIn("COPY --chown=hermes:hermes agents/chat/defaults/ /opt/defaults/\n", dockerfile)
        relative = Path(cr.DEFAULT_REDACTOR_MODULE).relative_to("/opt/defaults")
        self.assertTrue((REPO_ROOT / "agents" / "chat" / "defaults" / relative).is_file())
        self.assertEqual(GATEWAY_REDACTOR, REPO_ROOT / "agents" / "chat" / "defaults" / relative)

    def test_the_salt_is_resolved_before_the_composition_is_installed(self):
        env = {k: v for k, v in self.env.items()}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("SESSION_KV_SALT", None)
            module = cr._redactor_module()
            module._fallback_salt = None
            cr.install_operator_rules(stub_redact)
            self.assertIsNotNone(module._fallback_salt)

    def test_a_file_that_is_not_a_mapping_raises(self):
        self.rule_file.write_text("- a\n- b\n")
        with mock.patch.dict(os.environ, self.env):
            with self.assertRaises(ValueError) as ctx:
                cr.install_operator_rules(stub_redact)
        self.assertIn("mapping", str(ctx.exception))

    def test_a_falsy_document_is_the_default_rules_as_at_the_gateway(self):
        # The shared loader reads every falsy document as the empty mapping, as
        # the gateway hook always did, so the two pods agree on the same file.
        for document in ("", "# only a comment\n", "[]\n", "0\n", "false\n"):
            cr.reset_operator_rules()
            self.rule_file.write_text(document)
            with mock.patch.dict(os.environ, self.env):
                redact = cr.install_operator_rules(stub_redact)
                self.assertNotIn("10.1.2.3", redact("at 10.1.2.3"), document)

    def test_a_missing_file_raises(self):
        self.rule_file.unlink()
        with mock.patch.dict(os.environ, self.env):
            with self.assertRaises(ValueError) as ctx:
                cr.install_operator_rules(stub_redact)
        self.assertIn(str(self.rule_file), str(ctx.exception))

    def test_the_file_is_read_once(self):
        with mock.patch.dict(os.environ, self.env):
            cr.install_operator_rules(stub_redact)
            self.rule_file.write_text("rules:\n  - name: other\n    literal: other-name\n")
            out = cr.apply_operator_rules("prod-eu-1 other-name")
        self.assertIn("[REDACTED_CLUSTER_NAME]", out)
        self.assertIn("other-name", out)


FIXTURE = REPO_ROOT / "tests" / "conformance" / "fixtures" / "credential-shapes.json"
# Upstream's prefix masking as it reads a wrapped token: the head on its own
# line, rewritten to 6 head and 4 tail characters, and the rest on the next
# line untouched (#8484).
UPSTREAM_HEAD_RE = re.compile(r"(?:xoxb-|AIza|ya29\.|github_pat_|eyJ|sk-(?:ant|proj)-)[A-Za-z0-9_.\-]+")


def head_masking_redact(text: str, *, force: bool = False, enabled: bool = True, **_kwargs) -> str:
    """A stand-in for upstream that masks a token's head the way it does, when forced or enabled."""
    if not (force or enabled):
        return text
    return UPSTREAM_HEAD_RE.sub(lambda m: m.group(0)[:6] + "..." + m.group(0)[-4:], text)


def no_vault_values(text: str) -> str:
    """A stand-in for upstream's vault scrub with nothing registered."""
    return text


def vault_scrub_of(value: str):
    """A stand-in for upstream's vault scrub with ``value`` registered: exact match only."""
    return lambda text: text.replace(value, "<vault>")


def wrapped_rest(case: dict) -> str:
    """The line holding the wrapped rest: the one line of the text that ends the secret."""
    rests = [line for line in case["text"].split("\n") if line and case["secret"].endswith(line.strip())]
    assert len(rests) == 1, (case["id"], rests)
    return rests[0]


def wrapped_fixture_cases() -> list:
    cases = json.loads(FIXTURE.read_text())["cases"]
    return [
        case for case in cases
        if "wrapped" in case["id"] and case["expect"] == "redact" and "tool-output" in case["scope"]
    ]


class WrappedTokenPassTest(unittest.TestCase):
    """#8484: the shared wrapped-token pass runs before upstream, whenever upstream masks."""

    def setUp(self):
        cr.reset_operator_rules()
        self.addCleanup(cr.reset_operator_rules)
        patcher = mock.patch.dict(os.environ, {cr.REDACTOR_MODULE_ENV: str(GATEWAY_REDACTOR)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def install(self, enabled: bool = True):
        return cr.install_wrapped_token_pass(head_masking_redact, lambda: enabled, no_vault_values)

    def assert_no_fragment(self, secret: str, out: str) -> None:
        for start in range(len(secret) - 7):
            self.assertNotIn(secret[start:start + 8], out)

    def test_the_premise_upstream_alone_keeps_the_wrapped_rest(self):
        # Of the stand-in. Real upstream's premise is the image check's
        # (verify_credential_redaction.py), on the Slack sample.
        for case in wrapped_fixture_cases():
            with self.subTest(case=case["id"]):
                self.assertIn(wrapped_rest(case), head_masking_redact(case["text"]))

    def test_every_wrapped_fixture_case_goes_whole(self):
        cases = wrapped_fixture_cases()
        self.assertGreaterEqual(len(cases), 2)
        redact = self.install()
        for case in cases:
            with self.subTest(case=case["id"]):
                self.assert_no_fragment(case["secret"], redact(case["text"]))

    def test_the_pass_runs_before_upstream_rewrites_the_head(self):
        # Run after upstream, the pass meets `xoxb-S...PED-` and can't read it
        # as a token's head, so the rest stays.
        wrapped = cr._redactor_module().AuditRedactor._redact_wrapped_tokens
        case = wrapped_fixture_cases()[0]
        self.assertIn(wrapped_rest(case), wrapped(head_masking_redact(case["text"])))
        self.assertNotIn(wrapped_rest(case), self.install()(case["text"]))

    def test_the_opt_out_holds_unless_the_call_is_forced(self):
        case = wrapped_fixture_cases()[0]
        text, rest = case["text"], wrapped_rest(case)

        def opted_out(value, *, force=False, **kwargs):
            return head_masking_redact(value, force=force, enabled=False, **kwargs)

        redact = cr.install_wrapped_token_pass(opted_out, lambda: False, no_vault_values)
        self.assertEqual(text, redact(text))
        self.assertNotIn(rest, redact(text, force=True))

    def test_text_without_a_wrapped_token_is_upstreams_alone(self):
        redact = self.install()
        for text in ("kubectl get pods -A", f"token {TOKEN}", "xoxb-\nprefix\n", "no newline xoxb-SYNTHETIC-"):
            with self.subTest(text=text):
                self.assertEqual(head_masking_redact(text), redact(text))

    def test_a_vault_value_is_scrubbed_before_the_pass_can_split_it(self):
        # Upstream scrubs a registered vault value by exact match. Were the
        # pass first, it would rewrite the token inside the value, the match
        # would miss, and the value's start would go out in the clear.
        value = "hunter2-pw-xoxb-SYNTHETIC-"
        redact = cr.install_wrapped_token_pass(head_masking_redact, lambda: True, vault_scrub_of(value))
        out = redact(f"cfg: {value}\n00-NOT-A-TOKEN\n")
        self.assertIn("<vault>", out)
        self.assertNotIn("hunter2-pw", out)

    def test_a_vault_value_spanning_lines_goes_whole(self):
        value = "line1-secret-material\nxoxb-SYNTHETIC-WRAPPED-\n00-NOT-A-TOKEN\ntail-secret-material"
        redact = cr.install_wrapped_token_pass(head_masking_redact, lambda: True, vault_scrub_of(value))
        out = redact(f"out:\n{value}\n")
        self.assertEqual("out:\n<vault>\n", out)

    def test_a_missing_shared_module_is_named_and_upstream_still_runs(self):
        cr.reset_operator_rules()
        with mock.patch.dict(os.environ, {cr.REDACTOR_MODULE_ENV: "/nonexistent/redactor.py"}):
            with self.assertLogs(cr.__name__, "WARNING") as logs:
                redact = cr.install_wrapped_token_pass(head_masking_redact, lambda: True, no_vault_values)
        self.assertIs(redact, head_masking_redact)
        self.assertIn("/nonexistent/redactor.py", "\n".join(logs.output))
        self.assertIn(cr.DEFAULT_REDACTOR_MODULE, "\n".join(logs.output))
        self.assertEqual(f"x {TOKEN[:6]}...{TOKEN[-4:]}", redact(f"x {TOKEN}"))

    def test_upstreams_split_join_runs_after_the_vault_scrub_and_before_the_pass(self):
        # Upstream joins a token split over lines whose first line is too
        # short to match alone, and masks the span whole. Run after the pass,
        # it would find the head already taken and the rest unjoined.
        calls = []

        def vault(text):
            calls.append(("vault", text))
            return text.replace("VAULTED", "<vault>")

        def split(text, file_read):
            calls.append(("split", text, file_read))
            return text.replace("xoxb-\n1234567890-\nabcdefghij", "<joined>")

        def upstream(text, **kwargs):
            calls.append(("upstream", text))
            return text

        redact = cr.install_wrapped_token_pass(upstream, lambda: True, vault, split)
        out = redact("VAULTED\nt = xoxb-\n1234567890-\nabcdefghij\nnext = 1\n")
        self.assertEqual([c[0] for c in calls], ["vault", "split", "upstream"])
        self.assertTrue(calls[1][1].startswith("<vault>"), "the join sees the vault scrub's output")
        self.assertEqual("<vault>\nt = <joined>\nnext = 1\n", out)

    def test_the_split_join_gets_the_calls_file_read(self):
        seen = []
        redact = cr.install_wrapped_token_pass(
            head_masking_redact, lambda: True, no_vault_values, lambda text, file_read: seen.append(file_read) or text
        )
        redact("a\nb", force=True)
        redact("a\nb", force=True, file_read=True)
        self.assertEqual([False, True], seen)

    def test_text_without_a_line_break_skips_every_step_before_upstream(self):
        steps = []

        def vault(text):
            steps.append("vault")
            return text

        def split(text, file_read):
            steps.append("split")
            return text

        redact = cr.install_wrapped_token_pass(head_masking_redact, lambda: True, vault, split)
        redact(f"token {TOKEN}", force=True)
        self.assertEqual([], steps)
        redact(f"token {TOKEN}\nnext", force=True)
        self.assertEqual(["vault", "split"], steps)

    def glued_install(self, steps):
        def vault(text):
            steps.append(("vault", text))
            return text

        def assignments(line):
            steps.append(("assignments", line))
            return line.replace("=SYNTHETICvalue", "=<masked>")

        return cr.install_wrapped_token_pass(lambda text, **_kw: text, lambda: True, vault, None, assignments)

    def test_the_assignment_pass_runs_first_only_on_a_line_where_a_token_meets_its_key(self):
        # Upstream's prefix patterns run before its assignment pass, and the
        # image's ya29. pattern takes a key glued to the token's end, so the
        # assignment pass would no longer find the key (#8561).
        steps = []
        redact = self.glued_install(steps)
        glued = f"{TOKEN}token=SYNTHETICvalue1"
        text = f"{glued}\ntoken=SYNTHETICvalue2\n{TOKEN}\n"
        out = redact(text, force=True)
        self.assertEqual([("assignments", f"{glued}\n")], [s for s in steps if s[0] == "assignments"])
        self.assertEqual(f"{TOKEN}token=<masked>1\ntoken=SYNTHETICvalue2\n{TOKEN}\n", out)
        self.assertEqual("vault", steps[-2][0], "the vault scrub runs before the assignment pass")

    def test_the_vault_scrub_runs_before_the_assignment_pass_on_one_line(self):
        # Upstream scrubs registered vault values by exact match before its
        # assignment pass; a value the pass masked would no longer match.
        steps = []
        glued = f"{TOKEN}token=SYNTHETICvalue"
        self.glued_install(steps)(glued, force=True)
        self.assertEqual([("vault", glued), ("assignments", glued)], steps)

    def test_a_token_meeting_its_key_after_a_colon_or_space_is_gated_too(self):
        # Any whitespace upstream's assignment patterns allow before the sign,
        # no-break and ideographic spaces included.
        for glued in (f"{TOKEN}secret: v", f"{TOKEN}password = v", f"x {TOKEN}key:v", f"{TOKEN}token\u00a0=v", f"{TOKEN}token\u3000: v"):
            with self.subTest(glued=glued):
                steps = []
                self.glued_install(steps)(glued, force=True)
                self.assertIn(("assignments", glued), steps)

    def test_text_without_a_glued_token_skips_the_assignment_pass(self):
        steps = []
        redact = self.glued_install(steps)
        for text in ("token=SYNTHETICvalue", f"{TOKEN} next", f"{TOKEN}\ntoken=SYNTHETICvalue", "ya29.short=v"):
            redact(text, force=True)
        self.assertEqual([], [s for s in steps if s[0] == "assignments"])

    def test_a_token_where_upstreams_prefix_matcher_wont_start_one_is_not_gated(self):
        # Upstream's prefix matcher starts a token only after a character
        # outside [A-Za-z0-9_-]; where it doesn't start one, the key stays and
        # upstream's own assignment pass masks the value, so running it first
        # would mask the masked value again.
        self.assertFalse(cr.has_glued_key(f"x{TOKEN}token=SYNTHETICvalue"))
        self.assertFalse(cr.has_glued_key(f"_{TOKEN}token=SYNTHETICvalue"))
        self.assertTrue(cr.has_glued_key(f"a.{TOKEN}token=SYNTHETICvalue"))
        self.assertTrue(cr.has_glued_key(f"({TOKEN}token=SYNTHETICvalue"))

    def test_the_glued_key_scan_is_linear_on_a_long_run(self):
        # A regex with the sign after the token rescans the rest of a run from
        # every ya29. inside it: about a minute on 200 KB. The scan reads each
        # run once, in well under a millisecond; the bound is loose so a loaded
        # runner doesn't flake it, and still far under the regex's time.
        for text in ("ya29." * 40000, ("ya29." + "a" * 24) * 8000, "ya29." * 40000 + "=v"):
            with self.subTest(size=len(text), tail=text[-2:]):
                start = time.perf_counter()
                cr.has_glued_key(text)
                self.assertLess(time.perf_counter() - start, 2.0)
        self.assertTrue(cr.has_glued_key("ya29." * 40000 + "=v"))

    @staticmethod
    def fake_assignments(text):
        # Upstream's pass, as far as these tests need it: a credential key at
        # the start of the text has its value masked.
        return re.sub(r"^(token|secret|password|access_token)(\s*[=:]\s*)(\S+)", r"\1\2<masked>", text)

    def test_a_glued_token_is_masked_up_to_its_key_and_the_pass_runs_from_the_key(self):
        # Upstream's pass finds a key glued to a token only when it reads the
        # whole run as one dotted key; masked up to the key, the token no
        # longer hides it, whatever the token's length (#8828).
        for body, key in (("A" * 200, "token"), ("a0AfB_" + "x" * 150, "access_token"), ("B" * 40, "password")):
            with self.subTest(key=key):
                line = f"x ya29.{body}{key}=SYNTHETICvalue\n"
                out = cr.mask_glued_line(line, self.fake_assignments, lambda token: "<mask>")
                self.assertEqual(f"x <mask>{key}=<masked>\n", out)

    def test_each_glued_token_on_a_line_gets_its_own_segment(self):
        line = f"{TOKEN}token=v1 then {TOKEN}secret: v2"
        out = cr.mask_glued_line(line, self.fake_assignments, lambda token: "<mask>")
        self.assertEqual("<mask>token=<masked> then <mask>secret: <masked>", out)

    def test_many_glued_tokens_on_one_line_are_handled_in_one_pass(self):
        # One segment each, in a loop: no recursion to run out of.
        line = f"{TOKEN}token=v " * 5000
        start = time.perf_counter()
        out = cr.mask_glued_line(line, self.fake_assignments, lambda token: "<mask>")
        self.assertLess(time.perf_counter() - start, 2.0)
        self.assertEqual(5000, out.count("<mask>token=<masked>"))

    def test_a_glued_token_ending_in_no_credential_word_leaves_the_line_to_the_pass(self):
        seen = []
        line = f"{TOKEN}foo=bar"
        self.assertEqual(line, cr.mask_glued_line(line, lambda t: seen.append(t) or t, lambda token: "<mask>"))
        self.assertEqual([line], seen)

    def test_the_text_before_the_first_masked_token_goes_through_the_pass(self):
        # A glued token whose key this step doesn't name, ahead of one it
        # does: the pass alone masks the first one's value, so the text up to
        # the masked token must still go through it, as the whole line did.
        seen = []
        line = f"{TOKEN}.auth_header=v0 {TOKEN}token=v1"

        def recording(text):
            seen.append(text)
            return self.fake_assignments(text)

        cr.mask_glued_line(line, recording, lambda token: "<mask>")
        self.assertEqual([f"{TOKEN}.auth_header=v0 ", "token=v1"], seen)

    def test_a_token_not_glued_to_a_sign_is_left_whole_for_upstreams_mask(self):
        # On a line that already has a glued token, a second ya29. token with
        # no = or : after it, whose body happens to end in a credential word,
        # is not masked up to that word: it stays whole in its segment, so
        # upstream's prefix pass masks it as it would anywhere else.
        second = "ya29." + "B" * 30 + "secret"
        line = "ya29." + "A" * 30 + f"token=x and {second} is here"
        out = cr.mask_glued_line(line, lambda t: t, lambda token: "<mask>")
        self.assertEqual(f"<mask>token=x and {second} is here", out)

    def test_a_plural_key_is_masked_up_to_as_well(self):
        out = cr.mask_glued_line(f"ya29.{'A' * 200}tokens=v1", lambda t: t, lambda token: "<mask>")
        self.assertEqual("<mask>tokens=v1", out)

    def test_the_key_starts_where_upstreams_patterns_read_it(self):
        # The segment the pass reads starts at the key upstream's key-word
        # patterns would read: refresh and session with a separator, or
        # joined in one letter case; id and bearer with a separator or at a
        # camelCase boundary; before key or token. Any other joined spelling starts at the word, as
        # before.
        cases = {
            "refresh_token": "refresh_token",
            "REFRESHKEYS": "REFRESHKEYS",
            "session-key": "session-key",
            "SESSIONTOKEN": "SESSIONTOKEN",
            "refreshtoken": "refreshtoken",
            "Sessionkey": "Sessionkey",
            "id_token": "id_token",
            "BEARER_KEYS": "BEARER_KEYS",
            "bearer-token": "bearer-token",
            "idtoken": "token",
            "idToken": "idToken",
            "BearerKeys": "BearerKeys",
            "idTOKEN": "TOKEN",
            "IDToken": "Token",
            "BEARERKEY": "KEY",
            "idpassword": "password",
            "session_secret": "secret",
            "refreshcredential": "credential",
            "refreSHKEY": "KEY",
            "sessIONTOKEN": "TOKEN",
            "Sessiontoken": "Sessiontoken",
            "bearer_password": "password",
            "access_token": "access_token",
        }
        for glued, key in cases.items():
            with self.subTest(glued=glued):
                seen = []
                cr.mask_glued_line(f"ya29.{'A' * 40}{glued}=v1", lambda t: seen.append(t) or t, lambda token: "<mask>")
                self.assertEqual([f"{key}=v1"], seen[1:])

    def test_the_wrapper_masks_up_to_the_key_only_on_a_glued_line(self):
        redact = cr.install_wrapped_token_pass(
            lambda text, **_kw: text, lambda: True, no_vault_values, None, self.fake_assignments, lambda token: "<mask>"
        )
        text = f"{TOKEN}token=SYNTHETICvalue\ntoken=plain\n{TOKEN} next\n"
        self.assertEqual("<mask>token=<masked>\ntoken=plain\n" + f"{TOKEN} next\n", redact(text, force=True))

    def test_code_files_file_reads_and_redaction_off_skip_the_assignment_pass(self):
        # Upstream skips its assignment passes for code files and file reads;
        # so does this step, and it runs only when upstream masks.
        steps = []
        redact = cr.install_wrapped_token_pass(
            lambda text, **_kw: text,
            lambda: False,
            no_vault_values,
            None,
            lambda line: steps.append(line) or line,
        )
        glued = f"{TOKEN}token=SYNTHETICvalue"
        redact(glued, force=True, code_file=True)
        redact(glued, force=True, file_read=True)
        redact(glued)
        self.assertEqual([], steps)
        redact(glued, force=True)
        self.assertEqual([glued], steps)

    def test_a_second_install_is_a_no_op(self):
        once = self.install()
        self.assertIs(once, cr.install_wrapped_token_pass(once, lambda: True, no_vault_values))

    def test_the_operator_rules_compose_over_it(self):
        rule_file = Path(tempfile.mkdtemp()) / "redaction.yaml"
        rule_file.write_text(RULES_YAML)
        with mock.patch.dict(os.environ, {cr.RULE_FILE_ENV: str(rule_file)}):
            redact = cr.install_operator_rules(self.install())
            case = wrapped_fixture_cases()[0]
            out = redact("prod-eu-1 " + case["text"])
        self.assertIn("[REDACTED_CLUSTER_NAME]", out)
        self.assert_no_fragment(case["secret"], out)


class StoreRedactionTest(unittest.TestCase):
    """What the session store and the kanban board receive when the switch is on."""

    MESSAGE = {
        "role": "tool",
        "content": [
            {"type": "text", "text": f"token {TOKEN}"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
        "api_content": TOKEN,
        "reasoning": f"saw {TOKEN}",
        "reasoning_content": None,
        "reasoning_details": [{"type": "text", "text": TOKEN}],
        "tool_call_id": "c1",
        "tool_name": "terminal",
        "token_count": 3,
        "observed": True,
    }
    TOOL_CALLS = [
        {
            "id": "c1",
            "type": "function",
            "function": {
                "name": "terminal",
                "arguments": json.dumps({"command": f"curl -H 'Authorization: Bearer {TOKEN}'"}),
            },
        }
    ]

    def setUp(self):
        cr.reset_operator_rules()
        self.addCleanup(cr.reset_operator_rules)
        self.tmp = Path(tempfile.mkdtemp())
        rule_file = self.tmp / "redaction.yaml"
        rule_file.write_text(RULES_YAML)
        self.env = {cr.RULE_FILE_ENV: str(rule_file), cr.REDACTOR_MODULE_ENV: str(GATEWAY_REDACTOR)}

    def switched_off(self):
        env = {k: v for k, v in os.environ.items() if k != cr.RULE_FILE_ENV}
        return mock.patch.dict(os.environ, env, clear=True)

    def test_a_message_and_its_tool_calls_are_redacted_in_copies(self):
        msg = json.loads(json.dumps(self.MESSAGE))
        calls = json.loads(json.dumps(self.TOOL_CALLS))
        with mock.patch.dict(os.environ, self.env):
            out_msg, out_calls = cr.redact_message_for_store(msg, calls, redact=stub_redact)
        self.assertNotIn(TOKEN, json.dumps(out_msg))
        self.assertNotIn(TOKEN, json.dumps(out_calls))
        self.assertIn(TOKEN, json.dumps(msg))
        self.assertIn(TOKEN, json.dumps(calls))
        self.assertEqual(out_msg["role"], "tool")
        self.assertEqual(out_msg["token_count"], 3)
        self.assertIs(out_msg["observed"], True)
        self.assertIsNone(out_msg["reasoning_content"])
        self.assertEqual(out_msg["content"][1], self.MESSAGE["content"][1])
        self.assertEqual(out_calls[0]["function"]["name"], "terminal")
        command = json.loads(out_calls[0]["function"]["arguments"])["command"]
        self.assertTrue(command.startswith("curl -H 'Authorization: Bearer "))
        self.assertNotIn(TOKEN, command)

    def test_tool_call_ids_names_and_types_are_structure_and_stay(self):
        rules = self.tmp / "loose.yaml"
        rules.write_text("ip:\n  action: \"off\"\nrules:\n  - name: project\n    pattern: \"[a-z][a-z0-9_-]{5,28}\"\n    action: pseudonym\n")
        calls = [{"id": "call_abcdef123456", "type": "function", "function": {
            "name": "terminal", "arguments": json.dumps({"command": "kubectl get pods -n acme-prod"})}}]
        with mock.patch.dict(os.environ, {**self.env, cr.RULE_FILE_ENV: str(rules)}):
            redact = cr.install_operator_rules(stub_redact)
            out_msg, out_calls = cr.redact_message_for_store(
                {"role": "assistant", "content": "", "tool_call_id": None}, calls, redact=redact
            )
        self.assertEqual(out_calls[0]["id"], "call_abcdef123456")
        self.assertEqual(out_calls[0]["type"], "function")
        self.assertEqual(out_calls[0]["function"]["name"], "terminal")
        arguments = json.loads(out_calls[0]["function"]["arguments"])
        self.assertNotIn("acme-prod", arguments["command"])
        # Applied once: the rules ran in the key-aware pass and not again over the
        # leaves, so every marker is whole and none nests inside another.
        self.assertRegex(arguments["command"], r"^(\[project:[0-9a-f]{12}\]|[^\[\]]+)+$")
        self.assertIn(" get pods -n [project:", arguments["command"])

    def test_arguments_are_masked_by_key_name_as_the_hook_does(self):
        calls = [{"id": "c1", "type": "function", "function": {"name": "mcp_login", "arguments": json.dumps(
            {"user": "svc-reader", "password": "hunter2-example-pw", "env": [{"name": "API_TOKEN", "value": "plain-looking-value"}]})}}]
        with mock.patch.dict(os.environ, self.env):
            redact = cr.install_operator_rules(stub_redact)
            _, out_calls = cr.redact_message_for_store({"role": "assistant"}, calls, redact=redact)
        arguments = json.loads(out_calls[0]["function"]["arguments"])
        self.assertNotIn("hunter2-example-pw", json.dumps(arguments))
        self.assertNotIn("plain-looking-value", json.dumps(arguments))
        self.assertEqual(arguments["user"], "svc-reader")
        self.assertEqual(arguments["env"][0]["name"], "API_TOKEN")

    def test_opaque_parts_stay_byte_for_byte_under_a_loose_rule(self):
        rules = self.tmp / "loose.yaml"
        rules.write_text("ip:\n  action: \"off\"\nrules:\n  - name: project\n    pattern: \"[a-z][a-z0-9_-]{5,28}\"\n    action: pseudonym\n")
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8gcHJvZC1ldS0x"}}
        signed = {"type": "reasoning.text", "text": "thinking about acme-prod", "signature": "abcdefgh12345678"}
        encrypted = {"type": "reasoning.encrypted", "data": "encryptedpayloadvalue"}
        msg = {"role": "assistant", "content": [{"type": "text", "text": "deploy acme-prod"}, image],
               "reasoning_details": [signed, encrypted]}
        with mock.patch.dict(os.environ, {**self.env, cr.RULE_FILE_ENV: str(rules)}):
            redact = cr.install_operator_rules(stub_redact)
            out_msg, _ = cr.redact_message_for_store(msg, None, redact=redact)
        self.assertNotIn("acme-prod", out_msg["content"][0]["text"])
        self.assertEqual(out_msg["content"][1], image)
        self.assertEqual(out_msg["reasoning_details"][0]["signature"], "abcdefgh12345678")
        self.assertNotIn("acme-prod", out_msg["reasoning_details"][0]["text"])
        self.assertEqual(out_msg["reasoning_details"][1], encrypted)

    def test_argument_leaves_are_redacted_forced_despite_the_profile_opt_out(self):
        calls = [{"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": json.dumps(
            {"command": f"curl -H 'X-Hermes: {HERMES_ONLY_SHAPE}' https://example.invalid/"})}}]
        with mock.patch.dict(os.environ, self.env):
            module = cr._redactor_module()
            # The premise: the shared module leaves this shape alone, so only the Hermes layer can mask it.
            self.assertIn(HERMES_ONLY_SHAPE, module.AuditRedactor.redact_text(f"x {HERMES_ONLY_SHAPE} y"))
            redact = cr.install_operator_rules(opt_out_aware_redact)
            _, out_calls = cr.redact_message_for_store({"role": "assistant"}, calls, redact=redact)
        self.assertNotIn(HERMES_ONLY_SHAPE, out_calls[0]["function"]["arguments"])
        # And with the leaves unforced the shape would survive: the stub honours the opt-out.
        cr.reset_operator_rules()
        with mock.patch.dict(os.environ, self.env):
            cr.install_operator_rules(opt_out_aware_redact)
            cr._UPSTREAM_REDACTOR[:] = [opt_out_aware_redact]
            _, leaked = cr.redact_message_for_store({"role": "assistant"}, calls, redact=redact)
        self.assertIn(HERMES_ONLY_SHAPE, leaked[0]["function"]["arguments"])

    def test_responses_and_openrouter_shapes_have_their_prose_redacted(self):
        rules = self.tmp / "literal.yaml"
        rules.write_text("ip:\n  action: \"off\"\nrules:\n  - name: cluster-name\n    literal: prod-eu-1\n")
        msg = {
            "role": "assistant",
            "codex_message_items": [{"type": "message", "role": "assistant", "id": "msg_1",
                                     "content": [{"type": "output_text", "text": "deploy to prod-eu-1"}]}],
            "codex_reasoning_items": [{"type": "reasoning", "id": "rs_1", "encrypted_content": "prod-eu-1-looking-blob",
                                       "summary": [{"type": "summary_text", "text": "about prod-eu-1"}]}],
            "reasoning_details": [{"type": "reasoning.summary", "summary": "summary of prod-eu-1"},
                                  {"text": "untyped prod-eu-1"}],
        }
        with mock.patch.dict(os.environ, {**self.env, cr.RULE_FILE_ENV: str(rules)}):
            redact = cr.install_operator_rules(stub_redact)
            out, _ = cr.redact_message_for_store(msg, None, redact=redact)
        self.assertEqual(out["codex_message_items"][0]["content"][0]["text"], "deploy to [REDACTED_CLUSTER_NAME]")
        self.assertEqual(out["codex_message_items"][0]["id"], "msg_1")
        self.assertEqual(out["codex_reasoning_items"][0]["summary"][0]["text"], "about [REDACTED_CLUSTER_NAME]")
        self.assertEqual(out["codex_reasoning_items"][0]["encrypted_content"], "prod-eu-1-looking-blob")
        self.assertEqual(out["reasoning_details"][0]["summary"], "summary of [REDACTED_CLUSTER_NAME]")
        self.assertEqual(out["reasoning_details"][1]["text"], "untyped [REDACTED_CLUSTER_NAME]")
        self.assertIn("prod-eu-1", json.dumps(msg))

    def test_a_greedy_pattern_leaves_the_arguments_parseable(self):
        rules = self.tmp / "greedy.yaml"
        rules.write_text("ip:\n  action: \"off\"\nrules:\n  - name: ctx\n    pattern: \"gke_\\\\S+\"\n")
        raw = json.dumps({"command": "kubectl --context=gke_acme_us_prod get ns"})
        calls = [{"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": raw}}]
        with mock.patch.dict(os.environ, {**self.env, cr.RULE_FILE_ENV: str(rules)}):
            redact = cr.install_operator_rules(stub_redact)
            _, out_calls = cr.redact_message_for_store({"role": "assistant"}, calls, redact=redact)
            _, out_text = cr.redact_message_for_store({"role": "assistant"}, json.dumps(calls), redact=redact)
        parsed = json.loads(out_calls[0]["function"]["arguments"])
        self.assertEqual(parsed["command"], "kubectl --context=[REDACTED_CTX] get ns")
        self.assertEqual(json.loads(json.loads(out_text)[0]["function"]["arguments"]), parsed)

    def test_unchanged_arguments_keep_their_original_text(self):
        raw = '{"command":   "echo hi"}'
        calls = [{"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": raw}}]
        with mock.patch.dict(os.environ, self.env):
            _, out_calls = cr.redact_message_for_store({"role": "assistant"}, calls, redact=stub_redact)
            _, out_text = cr.redact_message_for_store({"role": "assistant"}, json.dumps(calls), redact=stub_redact)
        self.assertIs(out_calls[0]["function"]["arguments"], raw)
        self.assertEqual(out_text, json.dumps(calls))

    def test_a_string_content_and_a_string_tool_calls_column_are_redacted(self):
        with mock.patch.dict(os.environ, self.env):
            out_msg, out_calls = cr.redact_message_for_store(
                {"role": "user", "content": TOKEN}, json.dumps(self.TOOL_CALLS), redact=stub_redact
            )
        self.assertNotIn(TOKEN, out_msg["content"])
        self.assertIsInstance(out_calls, str)
        self.assertNotIn(TOKEN, out_calls)
        self.assertEqual(json.loads(out_calls)[0]["id"], "c1")

    def test_the_operator_rules_reach_the_store_through_the_wrapped_redactor(self):
        with mock.patch.dict(os.environ, self.env):
            redact = cr.install_operator_rules(stub_redact)
            out_msg, _ = cr.redact_message_for_store(
                {"role": "assistant", "content": "prod-eu-1 is at 10.1.2.3"}, None, redact=redact
            )
        self.assertEqual(out_msg["content"].count("[REDACTED_CLUSTER_NAME]"), 1)
        self.assertNotIn("10.1.2.3", out_msg["content"])

    def test_nothing_is_touched_without_the_switch(self):
        msg, calls = dict(self.MESSAGE), list(self.TOOL_CALLS)
        with self.switched_off():
            out_msg, out_calls = cr.redact_message_for_store(msg, calls, redact=stub_redact)
            self.assertIs(out_msg, msg)
            self.assertIs(out_calls, calls)
            text = f"a {TOKEN}"
            self.assertIs(cr.redact_store_text(text, redact=stub_redact), text)

    def test_store_text_is_redacted_with_the_switch(self):
        with mock.patch.dict(os.environ, self.env):
            self.assertNotIn(TOKEN, cr.redact_store_text(f"a {TOKEN}", redact=stub_redact))
            self.assertIsNone(cr.redact_store_text(None, redact=stub_redact))
            self.assertEqual(cr.redact_store_text(7, redact=stub_redact), 7)

    def test_the_default_redactor_is_the_forced_upstream_call(self):
        calls = []
        fake_module = mock.Mock()
        fake_module.redact_sensitive_text = lambda text, **kw: calls.append(kw) or text.replace(TOKEN, "x")
        with mock.patch.dict(sys.modules, {"agent": mock.Mock(), "agent.redact": fake_module}):
            with mock.patch.dict(os.environ, self.env):
                out = cr.redact_store_text(f"a {TOKEN}")
        self.assertEqual(out, "a x")
        self.assertEqual(calls, [{"force": True}])


UPSTREAM_STATE = '''\
import json


class SessionMessagesMixin:
    """Message rows."""

    def _message_row_params(self, session_id: str, role: str, msg, tool_calls,
        message_timestamp: float, *, keep_reasoning: bool) -> tuple:
        """Bind values for ``_INSERT_MESSAGE_SQL`` from one message dict."""
        encoded_content = msg.get("content")
        return (session_id, role, encoded_content, tool_calls, message_timestamp, keep_reasoning)

    def append_message(self, session_id, role, msg):
        return self._message_row_params(session_id, role, msg, None, 0.0, keep_reasoning=True)
'''

UPSTREAM_KANBAN = '''\
import sqlite3
from typing import Optional


def create_task(
    conn: sqlite3.Connection, *, title: str, body: Optional[str] = None,
    assignee: Optional[str] = None, priority: int = 0,
) -> str:
    """Create a task."""
    conn.execute("INSERT INTO tasks (title, body) VALUES (?, ?)", (title, body))
    return "t_1"


def complete_task(
    conn: sqlite3.Connection, task_id: str, *, result: Optional[str] = None,
    summary: Optional[str] = None, metadata: Optional[dict] = None,
) -> bool:
    """``running -> done``; records ``result``."""
    handoff_summary = summary if summary is not None else result
    conn.execute("UPDATE tasks SET result = ? WHERE id = ?", (result, task_id))
    return handoff_summary is not None


def edit_completed_task_result(
    conn: sqlite3.Connection, task_id: str, *, result: str, summary: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> bool:
    """Backfill the user-visible result for an already completed task."""
    conn.execute("UPDATE tasks SET result = ? WHERE id = ?", (result, task_id))
    return True


def add_comment(conn: sqlite3.Connection, task_id: str, author: str, body: str) -> int:
    if not body or not body.strip():
        raise ValueError("comment body is required")
    return conn.execute("INSERT INTO task_comments (task_id, author, body) VALUES (?, ?, ?)", (task_id, author, body)).lastrowid


def block_task(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str] = None,
    kind: Optional[str] = None, expected_run_id: Optional[int] = None,
) -> bool:
    """``running``/``ready`` -> ``blocked``."""
    conn.execute("UPDATE tasks SET status = 'blocked', block_reason = ? WHERE id = ?", (reason, task_id))
    return True
'''


UPSTREAM_MCP_CONFIG = '''\
import os
import sys
import threading
from typing import Any, Dict

_mcp_stderr_log_fh: Dict[str, Any] = {}  # profile home key -> handle
_mcp_stderr_log_lock = threading.Lock()


def _get_mcp_stderr_log() -> Any:
    """Shared append-mode handle for MCP subprocess stderr."""
    from hermes_constants import get_hermes_home, hermes_home_key
    home_key = hermes_home_key()
    with _mcp_stderr_log_lock:
        fh = _mcp_stderr_log_fh.get(home_key)
        if fh is None:
            try:
                log_dir = get_hermes_home() / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                # Line-buffered so output lands promptly; errors="replace" tolerates garbled binary.
                fh = open(log_dir / "mcp-stderr.log", "a", encoding="utf-8", errors="replace", buffering=1)
                fh.fileno()  # confirm a real fd before committing
            except Exception as exc:  # pragma: no cover
                try:
                    fh = open(os.devnull, "w", encoding="utf-8")
                except Exception:
                    fh = sys.stderr
            _mcp_stderr_log_fh[home_key] = fh
        return fh
'''

UPSTREAM_REDACT = '''\
import logging

logger = logging.getLogger(__name__)

_PREFIX_PATTERNS = [
    r"sk-[A-Za-z0-9_-]{10,}",
]


def redact_registered_vault_values(text):
    return text


def _redact_enabled():
    return True


def _mask_control_split_tokens(text, mask_fn):
    return text


def _mask_token(token):
    return token


def _mask_token_nonreusable(token):
    return token


def _redact_assignments(text):
    return text


def redact_sensitive_text(text, *, force=False):
    return text


def register_redaction_patterns(patterns, source: str = "plugin") -> int:
    return len(list(patterns))
'''

UPSTREAM_DISPLAY = '''\
import logging

from agent.redact import redact_sensitive_text

logger = logging.getLogger(__name__)


def redact_tool_args_for_display(tool_name: str, args: dict | None) -> dict | None:
    """Return a copy of tool args safe for logs/progress UI."""
    if not isinstance(args, dict):
        return args
    if tool_name == "browser_type" and isinstance(args.get("text"), str):
        return {**args, "text": redact_sensitive_text(args["text"], force=True)}
    return args


def _delegate_task_goal_parts(tasks):
    return 0, []
'''

UPSTREAM_MAIN = '''\
import os
import sys


def _set_process_title():
    pass


def main():
    """Main entry point for hermes CLI."""
    # Cosmetic: make the process show up as 'hermes' instead of 'python3.11'
    _set_process_title()
    if _try_fast_chat_launch():
        return
    return 0
'''


class ApplierTest(unittest.TestCase):
    def write_tree(self) -> Path:
        root = Path(tempfile.mkdtemp())
        for relative, source in (
            (apply_credential_redaction.REDACT_RELATIVE, UPSTREAM_REDACT),
            (apply_credential_redaction.DISPLAY_RELATIVE, UPSTREAM_DISPLAY),
            (apply_credential_redaction.MAIN_RELATIVE, UPSTREAM_MAIN),
            (apply_credential_redaction.STATE_RELATIVE, UPSTREAM_STATE),
            (apply_credential_redaction.KANBAN_RELATIVE, UPSTREAM_KANBAN),
            (apply_credential_redaction.MCP_CONFIG_RELATIVE, UPSTREAM_MCP_CONFIG),
        ):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
        return root

    def read(self, root: Path, relative: str) -> str:
        return (root / relative).read_text()

    def test_each_site_is_patched_once_and_parses(self):
        root = self.write_tree()
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            apply_credential_redaction.apply(root)

        redact = self.read(root, apply_credential_redaction.REDACT_RELATIVE)
        display = self.read(root, apply_credential_redaction.DISPLAY_RELATIVE)
        main = self.read(root, apply_credential_redaction.MAIN_RELATIVE)
        for source in (redact, display, main):
            ast.parse(source)

        self.assertTrue(redact.startswith(UPSTREAM_REDACT), "the trailer is appended, not spliced")
        self.assertEqual(redact.count("_kube_agents_register_patterns()"), 1)

        self.assertEqual(display.count("_kube_agents_redact_tool_argument"), 2)
        self.assertIn('return {**args, "text": redact_sensitive_text(args["text"], force=True)}', display)
        self.assertNotIn('force=True)}\n    return args\n', display)

        # The prologue is main()'s first statement, after the docstring and
        # ahead of the comment that introduces upstream's first statement.
        main_def = [n for n in ast.parse(main).body if isinstance(n, ast.FunctionDef) and n.name == "main"][0]
        self.assertIsInstance(main_def.body[1], ast.Try)
        self.assertIn("install_or_report", ast.unparse(main_def.body[1]))
        self.assertIn(
            '    """Main entry point for hermes CLI."""\n    # kube-agents patch:',
            main,
        )
        self.assertIn(
            "        _kube_agents_install_transcript_redaction()\n\n    # Cosmetic:",
            main,
        )

    def test_the_patch_is_not_applied_twice(self):
        root = self.write_tree()
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            apply_credential_redaction.apply(root)
            with self.assertRaises(SystemExit) as ctx:
                apply_credential_redaction.apply(root)
        self.assertIn("already patched", str(ctx.exception))

    def test_a_missing_registry_function_fails_before_writing(self):
        root = self.write_tree()
        target = root / apply_credential_redaction.REDACT_RELATIVE
        target.write_text(UPSTREAM_REDACT.replace("def register_redaction_patterns", "def register_patterns"))
        with self.assertRaises(SystemExit) as ctx:
            apply_credential_redaction.apply(root)
        self.assertIn("pattern registry", str(ctx.exception))
        self.assertNotIn("_kube_agents", target.read_text())

    def test_a_moved_display_branch_fails_loudly(self):
        root = self.write_tree()
        target = root / apply_credential_redaction.DISPLAY_RELATIVE
        target.write_text(UPSTREAM_DISPLAY.replace("force=True", "force=False"))
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as ctx:
                apply_credential_redaction.apply(root)
        self.assertIn("tool-args display branch", str(ctx.exception))
        self.assertNotIn("_kube_agents", target.read_text())

    def test_an_upstream_without_its_vault_scrub_fails_before_writing(self):
        # The pass must run after the vault scrub; without one to name, the
        # trailer would raise NameError at import, so the build stops here.
        root = self.write_tree()
        target = root / apply_credential_redaction.REDACT_RELATIVE
        target.write_text(UPSTREAM_REDACT.replace("def redact_registered_vault_values", "def renamed_vault_scrub"))
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as ctx:
                apply_credential_redaction.apply(root)
        self.assertIn("redact_registered_vault_values", str(ctx.exception))
        self.assertNotIn("_kube_agents", target.read_text())

    def test_each_upstream_name_the_wrapped_token_trailer_calls_is_checked_before_writing(self):
        # A renamed one would raise NameError at import or at the first
        # multi-line redaction; the build stops here, naming it.
        for name, _label in apply_credential_redaction.WRAPPED_TOKENS_UPSTREAM_NAMES:
            with self.subTest(name=name):
                root = self.write_tree()
                target = root / apply_credential_redaction.REDACT_RELATIVE
                target.write_text(UPSTREAM_REDACT.replace(f"def {name}(", f"def {name}_renamed("))
                with mock.patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaises(SystemExit) as ctx:
                        apply_credential_redaction.apply(root)
                self.assertIn(name, str(ctx.exception))
                self.assertNotIn("_kube_agents", target.read_text())

    def test_a_file_holding_only_the_wrapped_token_marker_is_refused(self):
        # Without the other two markers, only this one tells a patched file
        # from a fresh one.
        root = self.write_tree()
        target = root / apply_credential_redaction.REDACT_RELATIVE
        target.write_text(UPSTREAM_REDACT + f"\n{apply_credential_redaction.WRAPPED_TOKENS_MARKER} = None\n")
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as ctx:
                apply_credential_redaction.apply(root)
        self.assertIn("already patched", str(ctx.exception))
        self.assertIn(apply_credential_redaction.WRAPPED_TOKENS_MARKER, str(ctx.exception))

    def test_the_operator_rules_trailer_wraps_the_redactor_outside_the_guard(self):
        root = self.write_tree()
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            apply_credential_redaction.apply(root)
        patched = self.read(root, apply_credential_redaction.REDACT_RELATIVE)
        self.assertEqual(patched.count("_kube_agents_install_operator_rules("), 1)
        self.assertIn(
            "redact_sensitive_text = _kube_agents_install_operator_rules(redact_sensitive_text)",
            patched,
        )
        # The rule-file error must reach the importer: the install call is not
        # inside the registration trailer's try block.
        tree = ast.parse(patched)
        guarded = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Try)
            and "_kube_agents_install_operator_rules(" in ast.unparse(node)
        ]
        self.assertEqual(guarded, [])

    def test_the_wrapped_token_trailer_wraps_the_redactor_before_the_operator_rules(self):
        root = self.write_tree()
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            apply_credential_redaction.apply(root)
        patched = self.read(root, apply_credential_redaction.REDACT_RELATIVE)
        install = (
            "    redact_sensitive_text = _kube_agents_install_wrapped_token_pass(\n"
            "        redact_sensitive_text,\n"
            "        _redact_enabled,\n"
            "        redact_registered_vault_values,\n"
            "        _kube_agents_mask_split_tokens,\n"
            "        _redact_assignments,\n"
            "        _mask_token,\n"
            "    )\n"
        )
        self.assertEqual(patched.count(install), 1)
        # Before the rules wrap it, so they compose over the pass; and not
        # inside any try block, nor behind any switch but the import's own.
        self.assertLess(
            patched.index(install),
            patched.index("redact_sensitive_text = _kube_agents_install_operator_rules(redact_sensitive_text)"),
        )
        tree = ast.parse(patched)
        guarded = [
            node for node in ast.walk(tree)
            if isinstance(node, (ast.Try, ast.If))
            and "_kube_agents_install_wrapped_token_pass(redact_sensitive_text" in ast.unparse(node)
            and ast.unparse(getattr(node, "test", ast.Constant(None)))
            != "_kube_agents_install_wrapped_token_pass is not None"
        ]
        self.assertEqual(guarded, [])

    def test_the_message_binder_gets_a_prologue_before_its_first_statement(self):
        root = self.write_tree()
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            apply_credential_redaction.apply(root)
        patched = self.read(root, apply_credential_redaction.STATE_RELATIVE)
        self.assertEqual(patched.count("_kube_agents_redact_message_for_store("), 1)
        self.assertIn(
            '        """Bind values for ``_INSERT_MESSAGE_SQL`` from one message dict."""\n'
            "        # kube-agents patch:",
            patched,
        )
        self.assertIn(
            "        msg, tool_calls = _kube_agents_redact_message_for_store(msg, tool_calls)\n"
            '        encoded_content = msg.get("content")',
            patched,
        )

    def test_each_kanban_writer_rebinds_its_text_parameters(self):
        root = self.write_tree()
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            apply_credential_redaction.apply(root)
        patched = self.read(root, apply_credential_redaction.KANBAN_RELATIVE)
        self.assertEqual(patched.count("_kube_agents_redact_store_text("), 8)
        self.assertIn("    title = _kube_agents_redact_store_text(title)\n", patched)
        self.assertEqual(patched.count("    body = _kube_agents_redact_store_text(body)\n"), 2)
        self.assertEqual(patched.count("    result = _kube_agents_redact_store_text(result)\n"), 2)
        self.assertEqual(patched.count("    summary = _kube_agents_redact_store_text(summary)\n"), 2)
        self.assertIn("    reason = _kube_agents_redact_store_text(reason)\n", patched)
        # add_comment has no docstring: the prologue lands ahead of its first statement.
        self.assertIn("    body = _kube_agents_redact_store_text(body)\n    if not body or not body.strip():", patched)
        self.assertEqual(patched.count("from agent.credential_redaction import"), 5)

    def test_a_renamed_binder_parameter_fails_before_writing(self):
        root = self.write_tree()
        target = root / apply_credential_redaction.STATE_RELATIVE
        target.write_text(UPSTREAM_STATE.replace("msg, tool_calls,", "msg, calls,"))
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as ctx:
                apply_credential_redaction.apply(root)
        self.assertIn("tool_calls", str(ctx.exception))
        self.assertNotIn("_kube_agents", target.read_text())

    def test_a_kanban_writer_without_its_parameter_fails_before_writing(self):
        root = self.write_tree()
        target = root / apply_credential_redaction.KANBAN_RELATIVE
        target.write_text(
            UPSTREAM_KANBAN.replace("summary: Optional[str] = None, metadata", "metadata", 1)
        )
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as ctx:
                apply_credential_redaction.apply(root)
        self.assertIn("complete_task", str(ctx.exception))
        self.assertIn("summary", str(ctx.exception))
        self.assertNotIn("_kube_agents", target.read_text())

    def test_the_prologue_indent_follows_the_body(self):
        root = self.write_tree()
        target = root / apply_credential_redaction.MAIN_RELATIVE
        target.write_text(UPSTREAM_MAIN.replace("    ", "  "))
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            apply_credential_redaction.apply(root)
        patched = target.read_text()
        ast.parse(patched)
        self.assertIn('\n  """Main entry point for hermes CLI."""\n  # kube-agents patch:', patched)
        self.assertIn("\n  try:\n      from agent.credential_redaction import (", patched)


class MCPStderrApplierTest(unittest.TestCase):
    write_tree = ApplierTest.write_tree
    read = ApplierTest.read

    def test_the_log_open_becomes_the_masked_pipe_inside_upstreams_try(self):
        root = self.write_tree()
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            apply_credential_redaction.apply(root)
        patched = self.read(root, apply_credential_redaction.MCP_CONFIG_RELATIVE)
        tree = ast.parse(patched)
        func = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_get_mcp_stderr_log"][0]
        tries = [n for n in ast.walk(func) if isinstance(n, ast.Try)]
        opener = tries[0]
        body = "\n".join(ast.unparse(stmt) for stmt in opener.body)
        self.assertIn("from agent.credential_redaction import open_masked_log", body)
        self.assertIn("fh = _kube_agents_open_masked_log(log_dir / 'mcp-stderr.log')", body)
        self.assertNotIn('"mcp-stderr.log", "a"', patched)
        # Upstream's fallback is still what a failure reaches.
        self.assertIn("os.devnull", ast.unparse(opener.handlers[0]))

    def test_an_open_outside_the_function_fails_before_writing(self):
        root = self.write_tree()
        target = root / apply_credential_redaction.MCP_CONFIG_RELATIVE
        moved = UPSTREAM_MCP_CONFIG.replace(
            '                fh = open(log_dir / "mcp-stderr.log", "a", encoding="utf-8", errors="replace", buffering=1)\n',
            '                fh = _open_log(log_dir)\n',
        ) + (
            "\n\ndef _open_log(log_dir):\n    if True:\n        if True:\n            if True:\n"
            '                fh = open(log_dir / "mcp-stderr.log", "a", encoding="utf-8", errors="replace", buffering=1)\n'
            "    return fh\n"
        )
        target.write_text(moved)
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as ctx:
                apply_credential_redaction.apply(root)
        self.assertIn("not inside _get_mcp_stderr_log", str(ctx.exception))
        self.assertNotIn("_kube_agents_open_masked_log", target.read_text())


def failing_redact(text: str) -> str:
    raise RuntimeError("redactor broke")


class MaskingLineWriterTest(unittest.TestCase):
    def setUp(self):
        self.sink = FakeStream()
        self.writer = cr.MaskingLineWriter(self.sink, stub_redact)

    def test_a_token_split_across_feeds_is_masked_whole(self):
        self.writer.feed("auth " + TOKEN[:10])
        self.assertEqual(self.sink.getvalue(), "")
        self.writer.feed(TOKEN[10:] + " done\nnext")
        self.assertEqual(self.sink.getvalue(), "auth ya29.A...AAAA done\n")
        self.writer.close()
        self.assertEqual(self.sink.getvalue(), "auth ya29.A...AAAA done\nnext")

    def test_a_line_with_no_newline_is_written_in_capped_pieces(self):
        self.writer.feed("x" * (cr.MAX_PENDING_CHARS * 2 + 5))
        self.assertEqual(len(self.sink.getvalue()), cr.MAX_PENDING_CHARS * 2)
        self.assertLessEqual(len(self.writer._pending), cr.MAX_PENDING_CHARS)

    def test_a_private_key_block_split_over_lines_is_dropped(self):
        body = "".join("MIIB" + "Q" * 60 + "\n" for _ in range(5))
        self.writer.feed("key follows: -----BEGIN RSA PRIVATE KEY-----\n")
        self.writer.feed(body[:30])
        self.writer.feed(body[30:] + "-----END RSA PRIVATE KEY----- tail " + TOKEN + "\nafter\n")
        out = self.sink.getvalue()
        self.assertNotIn("MIIB", out)
        self.assertEqual(
            out,
            "key follows: [REDACTED PRIVATE KEY]\n tail ya29.A...AAAA\nafter\n",
        )

    def test_a_begin_with_no_end_stops_dropping_after_the_cap(self):
        self.writer.feed("-----BEGIN PRIVATE KEY-----\n")
        self.writer.feed("".join(f"line {i}\n" for i in range(cr.PEM_MAX_LINES + 3)))
        out = self.sink.getvalue()
        self.assertTrue(out.startswith("[REDACTED PRIVATE KEY]\n"))
        self.assertNotIn(f"line {cr.PEM_MAX_LINES - 1}\n", out)
        self.assertIn(f"line {cr.PEM_MAX_LINES}\n", out)

    def test_a_line_that_ends_one_block_and_begins_another_drops_both(self):
        body = "MIIB" + "Q" * 60 + "\n"
        self.writer.feed("-----BEGIN PRIVATE KEY-----\n" + body)
        self.writer.feed("-----END PRIVATE KEY----- -----BEGIN PRIVATE KEY-----\n" + body)
        self.writer.feed("-----END PRIVATE KEY-----\nafter\n")
        out = self.sink.getvalue()
        self.assertNotIn("MIIB", out)
        self.assertTrue(out.endswith("after\n"), out)

    def test_a_one_line_block_followed_by_a_begin_drops_the_next_body(self):
        self.writer.feed("a -----BEGIN PRIVATE KEY-----x-----END PRIVATE KEY----- -----BEGIN PRIVATE KEY-----\n")
        self.writer.feed("MIIB" + "Q" * 60 + "\n-----END PRIVATE KEY-----\n")
        out = self.sink.getvalue()
        self.assertNotIn("MIIB", out)
        self.assertEqual(out.count(cr.PEM_REDACTED), 2, out)

    def test_the_cap_never_cuts_a_begin_marker(self):
        marker = "-----BEGIN PRIVATE KEY-----"
        # The longest key type the pattern admits, spaces included.
        long_marker = "-----BEGIN " + "A" * (cr._PEM_KEY_TYPE_MAX - 2) + " PRIVATE KEY-----"
        self.assertRegex(long_marker, cr._PEM_BEGIN_RE)
        cases = [(marker, offset) for offset in range(1, cr._PEM_MARKER_HOLD + 8)]
        cases += [(long_marker, offset) for offset in range(1, len(long_marker) + 8)]
        for marker, offset in cases:
            sink = FakeStream()
            writer = cr.MaskingLineWriter(sink, stub_redact)
            # No newline yet: the held line passes the cap with the marker
            # across it, as a writer that never sends one would leave it.
            # Text after the marker on the same line, so the held line passes
            # the cap however far before it the marker starts.
            writer.feed("x" * (cr.MAX_PENDING_CHARS - offset) + marker + "y" * 200)
            writer.feed("\n" + "MIIB" + "Q" * 60 + "\n")
            writer.feed("-----END PRIVATE KEY-----\n")
            with self.subTest(marker=len(marker), offset=offset):
                self.assertFalse("MIIB" in sink.getvalue(), "the key body was written")

    def test_a_line_of_dashes_past_the_cap_still_drains(self):
        # Dashes at the end may yet be a marker's start, so a few are held;
        # what matters is that it drains and the held line stays bounded.
        self.writer.feed("-" * (cr.MAX_PENDING_CHARS * 2 + 3))
        self.assertGreaterEqual(len(self.sink.getvalue()), cr.MAX_PENDING_CHARS * 2 - cr._PEM_MARKER_HOLD)
        self.assertLessEqual(len(self.writer._pending), cr.MAX_PENDING_CHARS)
        self.writer.close()
        self.assertEqual(len(self.sink.getvalue()), cr.MAX_PENDING_CHARS * 2 + 3)

    def test_a_key_after_a_stray_begin_is_dropped_whole(self):
        # The stray BEGIN's line limit would run out partway through the real
        # key's body unless the real BEGIN starts the count again.
        self.writer.feed("quoting -----BEGIN PRIVATE KEY----- in an error\n")
        self.writer.feed("".join(f"filler {i}\n" for i in range(cr.PEM_MAX_LINES - 10)))
        self.writer.feed("-----BEGIN RSA PRIVATE KEY-----\n")
        self.writer.feed("".join("MIIB" + "Q" * 60 + "\n" for _ in range(30)))
        self.writer.feed("-----END RSA PRIVATE KEY-----\nafter\n")
        out = self.sink.getvalue()
        self.assertNotIn("MIIB", out)
        self.assertTrue(out.endswith("after\n"), out[-200:])

    def test_repeated_begins_cannot_silence_the_log_for_good(self):
        # A BEGIN every 100 lines restarts the block's count only so many times.
        self.writer.feed("-----BEGIN PRIVATE KEY-----\n")
        total = (cr.PEM_MAX_RESTARTS + 2) * cr.PEM_MAX_LINES
        for i in range(total):
            self.writer.feed("-----BEGIN PRIVATE KEY-----\n" if i % 100 == 99 else f"line {i}\n")
        out = self.sink.getvalue()
        self.assertNotIn("line 150\n", out)
        # The last restart came at line 399; its count ends after line 599,
        # and a BEGIN arriving in that window no longer extends the block.
        last = 99 + 100 * (cr.PEM_MAX_RESTARTS - 1)
        self.assertNotIn(f"line {last + cr.PEM_MAX_LINES - 2}\n", out)
        self.assertIn(f"line {last + cr.PEM_MAX_LINES + 1}\n", out)

    def test_a_key_opening_late_in_a_restarted_block_still_gets_its_full_count(self):
        # The fourth stray BEGIN restarts the count, so a key right behind it
        # has PEM_MAX_LINES to close, however long the chain already ran.
        self.writer.feed("-----BEGIN PRIVATE KEY-----\n")
        for _ in range(cr.PEM_MAX_RESTARTS - 1):
            self.writer.feed("".join(f"filler\n" for _ in range(cr.PEM_MAX_LINES - 5)))
            self.writer.feed("-----BEGIN PRIVATE KEY-----\n")
        self.writer.feed("".join(f"filler\n" for _ in range(cr.PEM_MAX_LINES - 5)))
        self.writer.feed("-----BEGIN RSA PRIVATE KEY-----\n")
        self.writer.feed("".join("MIIB" + "Q" * 60 + "\n" for _ in range(60)))
        self.writer.feed("-----END RSA PRIVATE KEY-----\nafter\n")
        out = self.sink.getvalue()
        self.assertNotIn("MIIB", out)
        self.assertTrue(out.endswith("after\n"), out[-200:])

    def test_a_closed_block_leaves_the_next_block_its_own_restarts(self):
        # A block that used up its restarts and then closed doesn't spend the
        # next block's: a key behind a later stray BEGIN is still dropped whole.
        self.writer.feed("-----BEGIN PRIVATE KEY-----\n")
        for _ in range(cr.PEM_MAX_RESTARTS):
            self.writer.feed("filler\n-----BEGIN PRIVATE KEY-----\n")
        self.writer.feed("-----END PRIVATE KEY-----\nbetween\n")
        self.writer.feed("-----BEGIN PRIVATE KEY-----\n")
        self.writer.feed("".join(f"filler\n" for _ in range(cr.PEM_MAX_LINES - 5)))
        self.writer.feed("-----BEGIN RSA PRIVATE KEY-----\n")
        self.writer.feed("".join("MIIB" + "Q" * 60 + "\n" for _ in range(60)))
        self.writer.feed("-----END RSA PRIVATE KEY-----\nafter\n")
        out = self.sink.getvalue()
        self.assertIn("between\n", out)
        self.assertNotIn("MIIB", out)
        self.assertTrue(out.endswith("after\n"), out[-200:])

    def test_long_key_type_markers_open_a_block(self):
        # The marker pattern's key-type bound has to admit the long types.
        for key_type in ("OPENSSH", "ENCRYPTED", "DSA", "RSA"):
            with self.subTest(key_type=key_type):
                sink = io.StringIO()
                writer = cr.MaskingLineWriter(sink, stub_redact)
                writer.feed(f"-----BEGIN {key_type} PRIVATE KEY-----\n")
                writer.feed("".join("MIIB" + "Q" * 60 + "\n" for _ in range(3)))
                writer.feed(f"-----END {key_type} PRIVATE KEY-----\nafter\n")
                out = sink.getvalue()
                self.assertNotIn("MIIB", out)
                self.assertIn(cr.PEM_REDACTED, out)
                self.assertTrue(out.endswith("after\n"), out)

    def test_a_whole_block_in_one_line_is_replaced(self):
        self.writer.feed("a -----BEGIN EC PRIVATE KEY-----abc-----END EC PRIVATE KEY----- b\n")
        self.assertEqual(self.sink.getvalue(), "a [REDACTED PRIVATE KEY] b\n")


class PumpMaskedTest(unittest.TestCase):
    def pump(self, payload: bytes, redact=stub_redact) -> str:
        read_fd, write_fd = os.pipe()
        sink = io.StringIO()
        writer = __import__("threading").Thread(target=lambda: (os.write(write_fd, payload), os.close(write_fd)))
        writer.start()
        cr.pump_masked(read_fd, sink, redact)
        writer.join()
        os.close(read_fd)
        return sink.getvalue()

    def test_masks_to_end_of_file_and_writes_the_last_partial_line(self):
        out = self.pump(("one " + TOKEN + "\ntwo " + TOKEN).encode())
        self.assertEqual(out, "one ya29.A...AAAA\ntwo ya29.A...AAAA")

    def test_undecodable_bytes_are_replaced_not_fatal(self):
        out = self.pump(b"bad \xff byte " + TOKEN.encode() + b"\n")
        self.assertEqual(out, "bad � byte ya29.A...AAAA\n")

    def test_a_failing_redactor_drops_with_one_line_and_keeps_draining(self):
        # Far more than a pipe holds: the writer finishes only if the pump keeps reading.
        payload = (TOKEN + "\n").encode() * 50000
        with self.assertLogs(cr.__name__, "WARNING"):
            out = self.pump(payload, failing_redact)
        self.assertEqual(out, cr.PUMP_DROPPING_LINE)
        self.assertNotIn("ya29", out)

    def test_a_failing_sink_keeps_draining(self):
        class BrokenSink(io.StringIO):
            def write(self, text):
                raise OSError("disk full")

        read_fd, write_fd = os.pipe()
        payload = b"x\n" * 200000
        writer = __import__("threading").Thread(target=lambda: (os.write(write_fd, payload), os.close(write_fd)))
        writer.start()
        with self.assertLogs(cr.__name__, "WARNING"):
            cr.pump_masked(read_fd, BrokenSink(), stub_redact)
        writer.join(10)
        self.assertFalse(writer.is_alive())
        os.close(read_fd)


class PumpStopsTest(unittest.TestCase):
    def test_an_unreadable_descriptor_is_said(self):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        os.close(write_fd)
        with self.assertLogs(cr.__name__, "WARNING") as logs:
            cr.pump_masked(read_fd, io.StringIO(), stub_redact)
        self.assertIn("can no longer be read", logs.output[0])


class OpenMaskedLogTest(unittest.TestCase):
    def test_a_child_writing_to_the_handle_lands_masked(self):
        import subprocess

        log = Path(tempfile.mkdtemp()) / "mcp-stderr.log"
        log.write_text("earlier\n")
        handle = cr.open_masked_log(log, stub_redact)
        self.assertIsInstance(handle.fileno(), int)
        handle.write("===== header =====\n")
        handle.flush()
        subprocess.run(
            [sys.executable, "-c", f"import sys; sys.stderr.write('child {TOKEN}\\n')"],
            stderr=handle,
            check=True,
        )
        handle.close()  # the last write end: the pump reaches end of file
        deadline = time.monotonic() + 5
        while "child" not in log.read_text() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(log.read_text(), "earlier\n===== header =====\nchild ya29.A...AAAA\n")

    def test_a_setup_failure_warns_and_raises(self):
        log = Path(tempfile.mkdtemp()) / "missing-dir" / "mcp-stderr.log"
        with self.assertLogs(cr.__name__, "WARNING") as logs:
            with self.assertRaises(OSError):
                cr.open_masked_log(log, stub_redact)
        self.assertIn(cr.PUMP_SETUP_FAILURE_PREFIX, logs.output[0])

    def test_a_pipe_or_thread_failure_raises_and_never_hands_back_the_log(self):
        from unittest import mock

        for target in ("os.pipe", "threading.Thread.start"):
            with self.subTest(failing=target):
                log = Path(tempfile.mkdtemp()) / "mcp-stderr.log"
                with mock.patch(target, side_effect=OSError("no")):
                    with self.assertLogs(cr.__name__, "WARNING") as logs:
                        with self.assertRaises(OSError):
                            cr.open_masked_log(log, stub_redact)
                self.assertIn(cr.PUMP_SETUP_FAILURE_PREFIX, logs.output[0])


if __name__ == "__main__":
    unittest.main()
