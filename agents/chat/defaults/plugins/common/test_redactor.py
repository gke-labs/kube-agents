"""Tests for the shared audit redactor.

Two properties matter more than the individual patterns and are asserted
throughout: nothing in here raises (the callers are `pre_gateway_dispatch` and
`start_span`), and a value that is not a credential survives unchanged — an
over-eager redactor makes the audit log useless, which is the failure mode that
gets redaction switched off.
"""

import importlib
import inspect
import json
import logging
import math
import os
import random
import re
import sys
import multiprocessing
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.redactor import SALT_ENV_VAR, AuditRedactor, RedactionRule  # noqa: E402
import common.redactor as redactor_module  # noqa: E402

# Four copies of one unit so `scales_linearly` splits a quarter cleanly.
SCALES_LINEARLY_SAMPLE = "aaaa"
# Interleaved (full, quarter) readings over three repetitions with one slow reading.
# The first two durations are scales_linearly's calibration timings (one call
# of the quarter, which sets how many calls each timing makes, and one of the
# full text, which caps that count); then full and quarter in turn.
SCALES_LINEARLY_LINEAR_SPIKE_DURATIONS = (1.0, 4.0, 100.0, 1.0, 4.0, 1.0, 4.0, 1.0)
SCALES_LINEARLY_QUADRATIC_SPIKE_DURATIONS = (1.0, 16.0, 16.0, 10.0, 16.0, 1.0, 16.0, 1.0)
# Short deadline and long sleep so `finishes_within` always kills the child first.
SCALES_LINEARLY_DEADLINE_SECONDS = 0.05
SCALES_LINEARLY_SLEEP_SECONDS = 60.0


class SecondPassTest(unittest.TestCase):
    """A second pass over redacted text is a no-op: markers are never rewritten."""

    def test_a_loose_pattern_rule_does_not_nest_its_own_marker(self):
        rules = AuditRedactor.rules_from_config({
            "ip": {"action": "off"},
            "rules": [{"name": "project", "pattern": "[a-z][a-z0-9_-]{5,28}", "action": "pseudonym"}],
        })
        once, counts = AuditRedactor.apply_rules("pods in acme-prod now", rules)
        self.assertRegex(once, r"^pods in \[project:[0-9a-f]{12}\] now$")
        self.assertEqual(counts, {"project": 1})
        twice, counts_again = AuditRedactor.apply_rules(once, rules)
        self.assertEqual(twice, once)
        self.assertEqual(counts_again, {})

    def test_a_mask_marker_is_not_rewritten_by_an_upper_case_pattern(self):
        rules = AuditRedactor.rules_from_config({
            "ip": {"action": "off"},
            "rules": [{"name": "cluster-name", "pattern": "[A-Za-z0-9-]{8,}"}],
        })
        once, _ = AuditRedactor.apply_rules("on prod-eu-cluster-1 today", rules)
        self.assertEqual(once, "on [REDACTED_CLUSTER_NAME] today")
        self.assertEqual(AuditRedactor.apply_rules(once, rules)[0], once)

    def test_text_beside_a_marker_is_still_redacted(self):
        rules = AuditRedactor.rules_from_config({"ip": {"action": "mask"}, "rules": [{"name": "c", "literal": "prod-eu-1"}]})
        text = "[REDACTED_SECRET] at 10.1.2.3 on prod-eu-1 [ip:a6788cec5b31]"
        out, counts = AuditRedactor.apply_rules(text, rules)
        self.assertEqual(out, "[REDACTED_SECRET] at [REDACTED_IP] on [REDACTED_C] [ip:a6788cec5b31]")
        self.assertEqual(counts["c"], 1)


class TestRedactText(unittest.TestCase):

    def assertRedacted(self, text, secret):
        result = AuditRedactor.redact_text(text)
        self.assertNotIn(secret, result, f"{secret!r} survived redaction of {text!r}")
        return result

    def test_empty_input_is_returned_as_is(self):
        self.assertEqual(AuditRedactor.redact_text(""), "")

    def test_private_key_block(self):
        text = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEAx3f9\nabcdef\n"
            "-----END RSA PRIVATE KEY-----"
        )
        self.assertEqual(AuditRedactor.redact_text(text), "[REDACTED_PRIVATE_KEY]")

    def test_gcp_api_key(self):
        key = "AIza" + "a" * 35
        self.assertEqual(
            self.assertRedacted(f"key={key} rest", key), "key=[REDACTED_SECRET] rest"
        )

    def test_gcp_oauth_token(self):
        token = "ya29." + "A" * 40
        self.assertRedacted(f"token {token}", token)

    def test_bearer_token_keeps_the_scheme(self):
        result = self.assertRedacted("Authorization: Bearer abcdefghij0123456789", "abcdefghij")
        self.assertIn("Bearer [REDACTED_SECRET]", result)

    def test_basic_auth_keeps_the_scheme(self):
        # The header a `curl -u` in a tool argument leaves behind. Deliberately
        # not a `user:pass` base64 payload — it decodes to
        # "not-a-real-credential" — so secret scanners do not flag the fixture.
        # The redactor keys off the `Basic` prefix and the base64 alphabet,
        # never the payload's contents.
        result = self.assertRedacted(
            "Authorization: Basic bm90LWEtcmVhbC1jcmVkZW50aWFs",
            "bm90LWEtcmVhbC1jcmVkZW50aWFs",
        )
        self.assertIn("Basic [REDACTED_SECRET]", result)

    def test_slack_bot_token(self):
        token = "xoxb-1234567890-" + "D" * 24
        self.assertRedacted(f"slack_bot_token was {token}", token)

    def test_github_fine_grained_pat(self):
        token = "github_pat_" + "E" * 40
        self.assertRedacted(f"cloned with {token}", token)

    def test_jwt_is_redacted(self):
        # The shape of a projected ServiceAccount token, which is the one most
        # likely to land in a tool result inside this pod.
        jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJzeXN0ZW0iLCJhdWQiOlsiazhzIl19.c2lnbmF0dXJlXw"
        self.assertRedacted(f"token: {jwt}", jwt)

    def test_prefixed_key_names_are_matched(self):
        # `\bapi_key` matches neither of these: `_` is a word character, so the
        # boundary the old pattern wanted is never there.
        for text, secret in (
            ("SESSION_KV_API_KEY=abc123def456", "abc123def456"),
            ("ANTHROPIC_API_KEY: sk-live-value", "sk-live-value"),
        ):
            with self.subTest(text=text):
                result = self.assertRedacted(text, secret)
                # The key survives in full, prefix included, or the record no
                # longer says which credential was present.
                self.assertIn(text.split("=")[0].split(":")[0], result)

    def test_secret_data_block_is_blanked_whatever_the_keys_are_called(self):
        manifest = (
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: platform-agent-secrets\n"
            "data:\n"
            "  SESSION_KV_API_KEY: YWJjMTIz\n"
            "  SESSION_KV_SALT: c2FsdHk=\n"
            "  ANTHROPIC_API_KEY: c2stbGl2ZQ==\n"
            "type: Opaque\n"
        )
        result = AuditRedactor.redact_text(manifest)
        for value in ("YWJjMTIz", "c2FsdHk=", "c2stbGl2ZQ=="):
            self.assertNotIn(value, result)
        # The keys stay: the record has to say what was there.
        self.assertIn("SESSION_KV_SALT: [REDACTED_SECRET]", result)
        # And the block ends where the indentation does.
        self.assertIn("type: Opaque", result)
        self.assertIn("name: platform-agent-secrets", result)

    def test_github_token(self):
        token = "ghp_" + "B" * 36
        self.assertRedacted(f"remote uses {token} today", token)

    def test_openai_token(self):
        token = "sk-" + "C" * 32
        self.assertRedacted(f"OPENAI={token}", token)

    def test_key_value_pair(self):
        result = self.assertRedacted('{"password": "hunter2"}', "hunter2")
        # The key survives: knowing a password was present is the useful part.
        self.assertIn("password", result)

    def test_key_value_pair_with_equals_and_no_quotes(self):
        self.assertRedacted("client_secret=s3cr3t-value", "s3cr3t-value")

    def test_aws_and_secret_key_names_are_credential_names(self):
        for text, secret in (
            ("aws_secret_access_key = wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "wJalrXUt"),
            ("DJANGO_SECRET_KEY=abc123xyz789", "abc123xyz789"),
            ("accessKey: minio-root-pw", "minio-root-pw"),
        ):
            with self.subTest(text=text):
                self.assertRedacted(text, secret)

    def test_a_boolean_under_a_credential_name_is_left_alone(self):
        # A switch, not a credential: masking it puts a marker where a manifest
        # needs a boolean, and an agent editing that manifest copies it back.
        for text in (
            "  automountServiceAccountToken: false\n",
            '{"automountServiceAccountToken": true}',
            "use_token=False",
            "password: null",
            "api_key: none",
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), text)

    def test_a_credential_name_that_ends_its_line_does_not_take_the_next_key(self):
        # Every pod spec carries both: a projected token volume and a Secret
        # volume. The key opens a nested mapping; the next line is not its value.
        manifest = (
            "      - serviceAccountToken:\n"
            "          expirationSeconds: 3607\n"
            "    secret:\n"
            "      defaultMode: 420\n"
        )
        self.assertEqual(AuditRedactor.redact_text(manifest), manifest)

    def test_an_external_secret_key_name_is_not_a_credential(self):
        manifest = "spec:\n  data:\n    - secretKey: db-password\n"
        self.assertEqual(AuditRedactor.redact_text(manifest), manifest)

    def test_a_quoted_value_with_escapes_or_spaces_is_masked_whole(self):
        for text, expected in (
            ('{"client_secret": "a\\/b"}', '{"client_secret": "[REDACTED_SECRET]"}'),
            ('{"password": "endswith\\\\"}', '{"password": "[REDACTED_SECRET]"}'),
            ('export DB_PASSWORD="Xk9\\"q2!Lm"', 'export DB_PASSWORD="[REDACTED_SECRET]"'),
            ("password: 'has spaces inside'", "password: '[REDACTED_SECRET]'"),
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), expected)

    def test_a_list_under_a_credential_name_keeps_its_json_shape(self):
        text = '{"tokens": ["a", "b"], "api_key": "zzz"}'
        result = AuditRedactor.redact_text(text)
        self.assertEqual(result, '{"tokens": ["a", "b"], "api_key": "[REDACTED_SECRET]"}')
        json.loads(result)

    def test_an_already_masked_value_is_not_masked_again(self):
        # The data-block rule masks first and the key/value rule used to mask
        # the marker again, leaving `[REDACTED_SECRET]]`.
        result = AuditRedactor.redact_text("data:\n  password: aHVudGVyMg==\n")
        self.assertEqual(result, "data:\n  password: [REDACTED_SECRET]\n")
        self.assertEqual(
            AuditRedactor.redact_text("token: [REDACTED_SECRET]"), "token: [REDACTED_SECRET]"
        )

    def test_env_value_is_masked_when_its_name_is_credential_shaped(self):
        manifest = (
            "    env:\n"
            "    - name: DB_PASSWORD\n"
            "      value: hunter2-example-pw\n"
            "    - name: LOG_LEVEL\n"
            "      value: debug\n"
            "    - value: 'ghs-example-value'\n"
            "      name: GITHUB_TOKEN\n"
            "    - name: TOKEN_TTL\n"
            "      value: \"3600\"\n"
        )
        result = AuditRedactor.redact_text(manifest)
        for secret in ("hunter2-example-pw", "ghs-example-value"):
            self.assertNotIn(secret, result)
        # The name stays, the quoting stays, and an ordinary entry is untouched.
        self.assertIn("- name: DB_PASSWORD\n      value: [REDACTED_SECRET]\n", result)
        self.assertIn("value: '[REDACTED_SECRET]'\n      name: GITHUB_TOKEN", result)
        self.assertIn("value: debug", result)
        self.assertIn('value: "3600"', result)

    def test_env_values_that_hold_no_credential_are_left_alone(self):
        manifest = (
            "    - name: USE_TOKEN\n"
            '      value: "true"\n'
            "    - name: PG_PASSWORD\n"
            "      value: $(POSTGRES_PASSWORD)\n"
            "    - name: LLM_API_KEY\n"
            "      value: none\n"
        )
        self.assertEqual(AuditRedactor.redact_text(manifest), manifest)

    def test_a_block_scalar_under_a_credential_name_is_masked(self):
        manifest = (
            "config:\n"
            "  password: |\n"
            "    hunter2-on-next-line\n"
            "    second-line\n"
            "  mode: fast\n"
        )
        self.assertEqual(
            AuditRedactor.redact_text(manifest),
            "config:\n  password: |\n    [REDACTED_SECRET]\n  mode: fast\n",
        )

    def test_a_block_scalar_in_a_secret_data_block_is_masked(self):
        manifest = (
            "kind: Secret\n"
            "data:\n"
            "  tls.key: |\n"
            "    abc123line\n"
            "    def456line\n"
            "  other: eHl6\n"
            "type: Opaque\n"
        )
        self.assertEqual(
            AuditRedactor.redact_text(manifest),
            "kind: Secret\n"
            "data:\n"
            "  tls.key: |\n"
            "    [REDACTED_SECRET]\n"
            "  other: [REDACTED_SECRET]\n"
            "type: Opaque\n",
        )

    def test_a_block_scalar_with_an_empty_line_is_masked_to_its_end(self):
        # go-yaml prints an empty line inside a block scalar unindented.
        for manifest, expected in (
            (
                "- name: SERVICE_TOKEN\n  value: |\n    line1\n\n    line2-secret\n",
                "- name: SERVICE_TOKEN\n  value: |\n    [REDACTED_SECRET]\n",
            ),
            (
                "config:\n  password: |\n    l1\n\n    l2-secret\n  mode: fast\n",
                "config:\n  password: |\n    [REDACTED_SECRET]\n  mode: fast\n",
            ),
        ):
            with self.subTest(manifest=manifest):
                self.assertEqual(AuditRedactor.redact_text(manifest), expected)

    def test_text_cut_off_inside_an_escaped_string_stays_linear(self):
        # Output clipped mid-annotation: every `\"` used to start a scan to
        # the end of the text. Linear in the text, timed against its quarter
        # in CPU time (#10564).
        text, quarter = wrapped('"', '\\"', 80000)
        self.assertTrue(scales_linearly(AuditRedactor.redact_text, text, quarter=quarter), "not linear")

    def test_a_long_hyphenated_run_stays_linear(self):
        # The key/value name prefix used to rescan from every word boundary,
        # and the e-mail local part from every character: 20 KB took about
        # 0.7 s, enough for a slow runner to overrun a bound in seconds
        # (#10564), so it's timed against its quarter in CPU time.
        text, quarter = wrapped("", "a-", 10000, "password=x")
        self.assertTrue(scales_linearly(AuditRedactor.redact_text, text, quarter=quarter), "not linear")

    def test_a_long_run_of_local_part_characters_stays_linear(self):
        # A base64 blob or a long identifier: 80 KB of e-mail local-part
        # characters with no `@` after them. Only the e-mail pattern is slow on
        # it (about 6 s rescanning from every character); every other pattern
        # finishes in milliseconds. Timed against its quarter in CPU time (#10564).
        self.assertTrue(scales_linearly(AuditRedactor.redact_text, "a" * 80000), "not linear")

    def test_env_block_scalar_value_is_masked_and_stays_a_block(self):
        manifest = (
            "        - name: SERVICE_TOKEN\n"
            "          value: |\n"
            "            multi-line-token-value-abc\n"
            "            second-line\n"
            "        - name: LOG_LEVEL\n"
            "          value: info\n"
        )
        self.assertEqual(
            AuditRedactor.redact_text(manifest),
            "        - name: SERVICE_TOKEN\n"
            "          value: |\n"
            "            [REDACTED_SECRET]\n"
            "        - name: LOG_LEVEL\n"
            "          value: info\n",
        )

    def test_env_value_is_masked_with_crlf_line_endings(self):
        self.assertEqual(
            AuditRedactor.redact_text("    - name: DB_PASSWORD\r\n      value: hunter2\r\n"),
            "    - name: DB_PASSWORD\r\n      value: [REDACTED_SECRET]\r\n",
        )

    def test_a_long_run_of_spaces_in_an_env_value_stays_linear(self):
        # The value capture used to rescan the run once per character: 64 KB
        # took about nine seconds. Timed against its quarter in CPU time (#10564).
        for text, quarter in (
            wrapped("- name: A\n  value: x", " ", 65536, "y\n"),
            wrapped("- value: x", " ", 65536, "y\n  name: A\n"),
        ):
            with self.subTest(text=text[:12]):
                self.assertTrue(scales_linearly(AuditRedactor.redact_text, text, quarter=quarter), "not linear")

    def test_env_value_from_a_secret_ref_is_left_alone(self):
        manifest = (
            "    - name: DB_PASSWORD\n"
            "      valueFrom:\n"
            "        secretKeyRef:\n"
            "          name: db\n"
            "          key: password\n"
        )
        self.assertEqual(AuditRedactor.redact_text(manifest), manifest)

    def test_env_value_is_masked_in_json_either_order(self):
        for text, secret in (
            ('{"name": "DB_PASSWORD", "value": "hunter2-example-pw"}', "hunter2-example-pw"),
            ('{\n  "name": "API_KEY",\n  "value": "a\\"b-c"\n}', 'a\\"b-c'),
            ('{"value":"s3cr3t-value","name":"CLIENT_SECRET"}', "s3cr3t-value"),
        ):
            with self.subTest(text=text):
                result = self.assertRedacted(text, secret)
                self.assertIn('"[REDACTED_SECRET]"', result)
        ordinary = '{"name": "LOG_LEVEL", "value": "debug"}'
        self.assertEqual(AuditRedactor.redact_text(ordinary), ordinary)

    def test_url_password_is_masked_and_the_user_and_host_kept(self):
        for text, expected in (
            (
                "DATABASE_URL=postgres://checkout:hunter2-example-pw@db.shop.internal:5432/orders",
                "DATABASE_URL=postgres://checkout:[REDACTED_SECRET]@db.shop.internal:5432/orders",
            ),
            ("redis://:Hunter2ExamplePw@cache:6379/0", "redis://:[REDACTED_SECRET]@cache:6379/0"),
            ("amqp://u:p%40ss:w0rd@mq/vhost", "amqp://u:[REDACTED_SECRET]@mq/vhost"),
            # A raw `@` in the password: parsers split on the last one.
            ("postgres://app:p@ssw0rd@db:5432/x", "postgres://app:[REDACTED_SECRET]@db:5432/x"),
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), expected)

    def test_a_url_password_printed_inside_json_is_masked(self):
        # JSON escapes, whole, may sit in the user and the password: Go writes
        # `&`, `<` and `>` as \u0026, \u003c and \u003e, and every encoder a
        # quote or a backslash as \" or \\. A scheme right after an escape
        # starts there, so the escape's letters don't count toward its cap.
        for text, expected in (
            (
                r'{"DATABASE_URL": "postgres://admin:synth\u0026Example\"Pw@db:5432/orders"}',
                r'{"DATABASE_URL": "postgres://admin:[REDACTED_SECRET]@db:5432/orders"}',
            ),
            (
                r'"url": "amqp://svc\u003cx\u003e:Synth\\Example@mq/vhost"',
                r'"url": "amqp://svc\u003cx\u003e:[REDACTED_SECRET]@mq/vhost"',
            ),
            # A dotted host: decoded, the line after the `\"` would read as an
            # email address, so the password is masked before decoding.
            (
                r'{"DATABASE_URL": "postgres://admin:synth\u0026Example\"Pw@db.shop.svc.cluster.local:5432/o"}',
                r'{"DATABASE_URL": "postgres://admin:[REDACTED_SECRET]@db.shop.svc.cluster.local:5432/o"}',
            ),
            (
                r'"a": "x\u0026' + "s" * 30 + r'://u:SynthExamplePw@h"',
                r'"a": "x\u0026' + "s" * 30 + r'://u:[REDACTED_SECRET]@h"',
            ),
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), expected)

    def test_an_escaped_url_match_stops_at_a_line_and_a_closing_quote(self):
        # Escaped JSON: a `host:port` URL with no path must not run across an
        # escaped line break, or across a closing quote and a key's colon, to
        # a later `@`. That would mask the key the credential rule needs and
        # leave what follows the `@` in the clear.
        line_break = r'{"data": {"app.env": "UPSTREAM=http://payments:8443\nDB_PASSWORD=p@ssword_synth_tail\n"}}'
        out = AuditRedactor.redact_text(line_break)
        self.assertNotIn("ssword_synth_tail", out)
        self.assertIn("http://payments:8443", out)
        contact = r'{"data": {"app.env": "UPSTREAM=http://payments:8443\nCONTACT=alice@example.com\n"}}'
        self.assertNotIn("@example.com", AuditRedactor.redact_text(contact))
        compact = r'"{\"https://gcr.io\":\"alice@example.com\"}"'
        out = AuditRedactor.redact_text(compact)
        self.assertNotIn("@example.com", out)
        self.assertIsInstance(json.loads(json.loads(out)), dict, "the inner JSON stays valid")

    def test_urls_without_a_password_are_untouched(self):
        for text in (
            "http://example.com:8080/path?a=b",
            "https://user@host/x",
            "see https://example.com:443/@team/page",
            # Placeholders are not credentials, and the marker would hide that.
            "mysql://root:<password>@localhost:3306/app",
            "mongodb+srv://app:${MONGO_PASSWORD}@cluster0/x",
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), text)

    def test_a_url_does_not_swallow_the_fields_after_it(self):
        # Compact JSON and CSV carry no whitespace to end the userinfo: the
        # match must still stop at the field boundary rather than run to the
        # next `@`, which would eat the fields between and break the JSON.
        for text, expected in (
            (
                '{"upstream":"http://payments:8443","user":"alice@example.com"}',
                '{"upstream":"http://payments:8443","user":"[REDACTED_EMAIL]"}',
            ),
            (
                '{"url":"http://nginx:80","image":"nginx@sha256:3f1e"}',
                '{"url":"http://nginx:80","image":"nginx@sha256:3f1e"}',
            ),
            (
                "endpoint=http://svc:8080;contact=ops@example.com",
                "endpoint=http://svc:8080;contact=[REDACTED_EMAIL]",
            ),
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), expected)

    def test_json_secret_data_is_blanked(self):
        secret = (
            '{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "db"},'
            ' "data": {"db-pass": "aHVudGVy", "config.json": "{\\"pw\\": \\"x\\"}"},'
            ' "stringData": {"url": "plain-text-value"}}'
        )
        result = AuditRedactor.redact_text(secret)
        for value in ("aHVudGVy", '\\"pw\\"', "plain-text-value"):
            self.assertNotIn(value, result)
        # The keys and the envelope stay.
        self.assertIn('"db-pass": "[REDACTED_SECRET]"', result)
        self.assertIn('"metadata": {"name": "db"}', result)

    def test_json_inside_a_json_string_is_redacted_and_stays_valid(self):
        # `kubectl get -o json` repeats a kubectl-applied object, escaped, in
        # its last-applied-configuration annotation.
        applied = json.dumps({"kind": "Secret", "data": {"password": "aHVudGVy"}})
        secret = json.dumps(
            {
                "kind": "Secret",
                "data": {"password": "aHVudGVy"},
                "metadata": {
                    "annotations": {"kubectl.kubernetes.io/last-applied-configuration": applied}
                },
            },
            indent=2,
        )
        result = AuditRedactor.redact_text(secret)
        self.assertNotIn("aHVudGVy", result)
        parsed = json.loads(result)
        inner = json.loads(
            parsed["metadata"]["annotations"]["kubectl.kubernetes.io/last-applied-configuration"]
        )
        self.assertEqual(inner["data"], {"password": "[REDACTED_SECRET]"})
        env = json.dumps(
            {"env": [{"name": "DB_PASSWORD", "value": "hunter2-example-pw"}]}
        )
        deployment = json.dumps({"metadata": {"annotations": {"applied": env}}})
        result = AuditRedactor.redact_text(deployment)
        self.assertNotIn("hunter2-example-pw", result)
        json.loads(result)

    def test_yaml_inside_a_json_string_keeps_its_booleans_and_line_breaks(self):
        config_map = json.dumps(
            {"data": {"pod.yaml": "spec:\n  automountServiceAccountToken: false\n  password: pw\n"}}
        )
        self.assertEqual(
            json.loads(AuditRedactor.redact_text(config_map))["data"]["pod.yaml"],
            "spec:\n  automountServiceAccountToken: false\n  password: [REDACTED_SECRET]\n",
        )

    def test_json_data_that_is_not_a_secret_is_untouched(self):
        # `data` is also the envelope of ordinary JSON: a Prometheus result.
        for text in (
            '{"status": "success", "data": {"resultType": "vector", "result": []}}',
            '{"kind": "ConfigMap", "data": {"LOG_LEVEL": "debug"}}',
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), text)

    def test_anthropic_and_hyphenated_openai_keys(self):
        for token in (
            "sk-ant-api03-" + "A1b2C3d4" * 5,
            "sk-proj-" + "E5f6_G7h-" * 5,
            "sk-svcacct-" + "J8k9L0m1" * 5,
        ):
            with self.subTest(token=token):
                self.assertRedacted(f"key={token} ", token)

    def test_hyphenated_names_that_contain_a_key_prefix_are_untouched(self):
        for text in (
            "pod task-proj-abcdefghijklmnopqrstu is Running",
            "disk-proj-abcdefghijklmnopqrstuvwx attached",
            # Kubernetes names are lower-case by rule; real keys are not.
            "kubectl logs deploy/sk-proj-ingestion-pipeline-worker-7d9f8b6c5d -n data",
            "configmap/sk-admin-console-feature-flags-production-eu",
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), text)

    def test_aws_access_key_ids(self):
        # AWS's documented example id, and the same body under the STS prefix.
        # The second is assembled here: as a literal it matches GitHub secret
        # scanning's temporary-key pattern, which allowlists only the first.
        for key_id in ("AKIAIOSFODNN7EXAMPLE", "ASIA" + "IOSFODNN7EXAMPLE"):
            with self.subTest(key_id=key_id):
                self.assertRedacted(f"id {key_id} used", key_id)
        # A longer upper-case run is not a key id, and neither is one with a
        # digit outside the base32 alphabet.
        for text in ("AKIAIOSFODNN7EXAMPLEXX", "location: ASIASOUTHEAST1ZONEAB"):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), text)

    def test_email_address(self):
        self.assertEqual(
            AuditRedactor.redact_text("ping alice@example.com now"),
            "ping [REDACTED_EMAIL] now",
        )

    def test_an_address_glued_to_the_end_of_another_is_redacted_too(self):
        # The second address starts where EMAIL_RUN_START_PATTERN's lookbehind
        # forbids a start, so the complete shape is tried at the end of each
        # match, and it carries the service-account exemption and its edges.
        for text, expected in (
            (
                "alice@example.com-bob@example.org",
                "[REDACTED_EMAIL][REDACTED_EMAIL]",
            ),
            ("a@b.cc1c@d.cc1e@f.cc", "[REDACTED_EMAIL][REDACTED_EMAIL][REDACTED_EMAIL]"),
            ("x@y.com,z@w.org", "[REDACTED_EMAIL],[REDACTED_EMAIL]"),
            (
                "bob@example.com-sa@p.iam.gserviceaccount.com",
                "[REDACTED_EMAIL]-sa@p.iam.gserviceaccount.com",
            ),
            (
                "bob@example.com-victim@corp.gserviceaccount.com.attacker.io",
                "[REDACTED_EMAIL][REDACTED_EMAIL]",
            ),
            ("bob@example.com-a@notgserviceaccount.com", "[REDACTED_EMAIL][REDACTED_EMAIL]"),
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), expected)

    def test_ordinary_text_is_untouched(self):
        for text in (
            "kubectl get pods -n kube-system",
            "Deployment nginx has 3/3 replicas ready",
            "the tokenizer emitted 42 tokens",
            "authored by the release job",
            "image: ghcr.io/gke-labs/kube-agents/platform-agent:v0.4.1",
            # A service-account address is not personal data, and it is the one
            # thing an operator greps an IAM audit record for.
            "binding kube-agents-platform@my-proj.iam.gserviceaccount.com to roles/container.admin",
            "annotate sa default gcp-sa@my-proj.iam.gserviceaccount.com",
            # Ending a sentence must not cost the exemption.
            "granted to gcp-sa@my-proj.iam.gserviceaccount.com.",
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text), text)

    def test_the_service_account_exemption_is_anchored_at_both_edges(self):
        # A domain that merely contains the label sequence is not a service
        # account: neither a prefix nor a suffix may extend it.
        for text, address in (
            ("mail victim@corp.gserviceaccount.com.attacker.io now", "victim@corp"),
            ("mail a@notgserviceaccount.com now", "a@notgserviceaccount.com"),
            ("mail b@foo.gserviceaccount.company.com now", "b@foo"),
        ):
            with self.subTest(text=text):
                self.assertRedacted(text, address)


class TestWrappedToken(unittest.TestCase):
    """#8296: a token wrapped past a line break goes whole, under #8092's rule."""

    # A synthetic Slack-shaped value split after one of its hyphens. Not a real token.
    HEAD = "xoxb-SYNTHETIC-WRAPPED-"
    REST = "00-NOT-A-TOKEN"
    MARK = "[REDACTED_SECRET]"

    def test_a_rest_alone_on_its_line_goes_with_the_head(self):
        text = f"notifier settings:\nslack-bot-token = {self.HEAD}\n{self.REST}\nchannel = #alerts\n"
        out = AuditRedactor.redact_text(text)
        self.assertNotIn(self.REST, out)
        self.assertIn(f"{self.MARK}\nchannel = #alerts\n", out)

    def test_indent_crlf_trailing_blanks_and_closing_brackets(self):
        for text, expected in (
            (f"v {self.HEAD}\r\n    {self.REST}", f"v {self.MARK}"),
            (f"v {self.HEAD}\n{self.REST} \t\nnext", f"v {self.MARK} \t\nnext"),
            (f"({self.HEAD}\n{self.REST})\n", f"({self.MARK})\n"),
            (f"[{self.HEAD}\n{self.REST}], x\n", f"[{self.MARK}], x\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, AuditRedactor.redact_text(text))

    def test_the_next_line_is_kept_when_it_is_not_the_rest(self):
        for line in (
            "next line of the log",
            "token) = other",
            "token)]: other",
            "kubectl get pods",
            "example.com/path",
            f"{self.REST}`",
            f"{self.REST}, then",
        ):
            with self.subTest(line=line):
                self.assertEqual(
                    f"v {self.MARK}\n{line}\n", AuditRedactor.redact_text(f"v {self.HEAD}\n{line}\n")
                )

    def test_a_key_on_the_next_line_keeps_its_own_rule(self):
        out = AuditRedactor.redact_text(f"v {self.HEAD}\npassword: hunter2-synthetic\n")
        self.assertEqual(f"v {self.MARK}\npassword: {self.MARK}\n", out)

    def test_every_shape_whose_alphabet_holds_a_joiner_takes_part(self):
        # Synthetic values, each wrapped before its shape's minimum length.
        for head, rest in (
            ("AIzaSyNOTAKEY0123456789-", "abcdefghijklmnop"),
            ("ya29.SYNTHETIC-", "NOTATOKEN0123456789"),
            ("github_pat_SYNTHETIC_", "NOTATOKEN0123456789"),
            ("xoxb-SYN-", "NOTATOKEN0"),
            ("eyJhbGciOiJIUzI1.eyJzdWIiOiIx.SflKxw-", "NOTATOKEN0"),
            ("sk-proj-SYNTHETICxNOTxA-", "KEYxABCDEFGHIJKLMNOP"),
            ("sk-ant-SYNTHETIC_", "NOTxAxKEYxABCDEFGHIJKLMNOP"),
        ):
            with self.subTest(head=head):
                self.assertEqual(f"v {self.MARK}\n", AuditRedactor.redact_text(f"v {head}\n{rest}\n"))

    def test_a_token_glued_after_a_prefix_that_fails_its_shape_goes(self):
        # The prefix starts the head and fails; the token inside the head is
        # still read as wrapped, from where it starts.
        for head, rest, kept in (
            ("eyJAAAA.eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxw-", "RJSMeKKF2Q", "eyJAAAA."),
            ("AIza-xoxb-SYN-", "NOTATOKEN0", "AIza-"),
            ("keyJson.xoxb-SYN-", "NOTATOKEN0", "keyJson."),
            ("AIza-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxw-", "RJSMeKKF2Q", "AIza-"),
            ("sk-proj-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxw-", "RJSMeKKF2Q", "sk-proj-"),
            ("xoxb-ya29.SYN-", "NOTATOKEN0123456789", "xoxb-"),
        ):
            with self.subTest(head=head):
                self.assertEqual(f"v {kept}{self.MARK}\n", AuditRedactor.redact_text(f"v {head}\n{rest}\n"))

    def test_a_whole_token_before_a_glued_wrapped_one_goes_too(self):
        key = "AIza" + "SyNOTAKEY" * 3 + "01234567"
        for glued, rest in (("xoxb-SYN-", "NOTATOKEN0"), ("AIzaSyNOTAKEY0123456789-", "abcdefghijklmnop")):
            with self.subTest(glued=glued):
                self.assertEqual(
                    f"v {self.MARK}-{self.MARK}\n", AuditRedactor.redact_text(f"v {key}-{glued}\n{rest}\n")
                )

    def test_a_token_whole_on_its_line_keeps_the_next_line(self):
        key = "AIza" + "SyNOTAKEY" * 3 + "0123456-"
        self.assertEqual(35, len(key) - len("AIza"))
        self.assertEqual(f"{self.MARK}\nREST1234\n", AuditRedactor.redact_text(f"{key}\nREST1234\n"))

    def test_a_prefix_with_a_word_after_it_is_not_a_token(self):
        for text in ("Use ya29.\nThanks\n", "the xoxb-\nprefix\n", "eyJ-\nnot\n"):
            with self.subTest(text=text):
                self.assertEqual(text, AuditRedactor.redact_text(text))

    def test_brackets_then_blanks_then_another_bracket_still_end_the_rest(self):
        self.assertEqual(f"f({self.MARK}) )\n", AuditRedactor.redact_text(f"f({self.HEAD}\n{self.REST}) )\n"))

    def test_many_heads_with_no_wrap_are_read_in_linear_time(self):
        # Heads with no line break after them: a pattern that required the
        # break after the head backtracked through the rest of the text from
        # each one.
        # And heads glued into one run that wraps at its end.
        for text, quarter in (
            wrapped("", "sk-proj-AAAA ", 400_000),
            wrapped("", "xoxb-AAAAAAAAAAAA-\nB ", 200_000),
            wrapped("", "eyJA.", 800_000, "-\nNOTATOKEN0\n"),
            wrapped("", "AIza-", 800_000, "\nNOTATOKEN0\n"),
        ):
            with self.subTest(text=text[:24]):
                self.assertTrue(
                    scales_linearly(AuditRedactor._redact_wrapped_tokens, text, quarter=quarter), "not linear"
                )

    def test_a_token_wrapped_across_more_lines_goes_whole(self):
        # Each line but the last ends in a joiner and is one run alone on its
        # line; there is no cap on the number of lines.
        for text, expected in (
            (f"v {self.HEAD}\nTHREE-\n{self.REST}\nchannel = #alerts\n", f"v {self.MARK}\nchannel = #alerts\n"),
            (f"v {self.HEAD}\nA-\nB_\nC.\nD-\nEND0\nnext\n", f"v {self.MARK}\nnext\n"),
            (f"v {self.HEAD}\r\n  MID-  \r\n    {self.REST}\r\n", f"v {self.MARK}\r\n"),
            (f"v {self.HEAD}\nMID-\n{self.REST})\n", f"v {self.MARK})\n"),
            (f"v {self.HEAD}\nMID-\n{self.REST}", f"v {self.MARK}"),
            # A tab, alone or after spaces, before a later line break.
            (f"v {self.HEAD}\nMID-\t\n{self.REST}\nnext\n", f"v {self.MARK}\nnext\n"),
            (f"v {self.HEAD}\nMID- \t\nTWO_\t\n{self.REST}\nnext\n", f"v {self.MARK}\nnext\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, AuditRedactor.redact_text(text))

    def test_blanks_after_a_wrapped_tokens_first_line_are_its_lines_end(self):
        # Spaces or tabs between the first line's joiner and its break are
        # read as the later lines' are (#9003), as the broker reads them.
        for blanks in (" ", "\t", " \t "):
            with self.subTest(blanks=repr(blanks)):
                text = f"v {self.HEAD}{blanks}\nMID-\n{self.REST}\nnext\n"
                self.assertEqual(f"v {self.MARK}\nnext\n", AuditRedactor.redact_text(text))
        # Blanks don't make a wrap of what isn't one: a head ending in a letter
        # or digit, or a next line that holds more than one run.
        for text, kept in (
            (f"v {self.HEAD}TAIL0 \nNEXT0\n", "\nNEXT0\n"),
            (f"v {self.HEAD} \nnext line of the log\n", "\nnext line of the log\n"),
        ):
            with self.subTest(text=text):
                out = AuditRedactor.redact_text(text)
                self.assertTrue(out.endswith(kept), out)

    def test_a_wrapped_token_stops_at_a_line_that_is_not_one_run_alone(self):
        for text, expected in (
            (f"v {self.HEAD}\nMID-\nnext line of the log\n", f"v {self.MARK}\nnext line of the log\n"),
            (f"v {self.HEAD}\nMID-\n{self.REST}`\n", f"v {self.MARK}\n{self.REST}`\n"),
            (f"v ({self.HEAD}\nMID-)\nNEXT0\n", f"v ({self.MARK})\nNEXT0\n"),
            # The key keeps its own line, and its own rule masks its value.
            (f"v {self.HEAD}\nMID-\nclient_secret = other\n", f"v {self.MARK}\nclient_secret = {self.MARK}\n"),
            (f"v {self.HEAD}\nMID-\nRUN) = other\n", f"v {self.MARK}\nRUN) = other\n"),
            (f"v {self.HEAD}\nMID0\nNEXT0\n", f"v {self.MARK}\nNEXT0\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, AuditRedactor.redact_text(text))

    def test_lone_words_ending_in_a_joiner_after_a_wrapped_token_go_with_it(self):
        # The documented cost of no cap; it fails closed.
        text = f"v {self.HEAD}\n{self.REST}-\npre-\nThanks\nnext line\n"
        self.assertEqual(f"v {self.MARK}\nnext line\n", AuditRedactor.redact_text(text))

    def test_a_token_wrapped_across_many_lines_is_read_in_linear_time(self):
        block = f"v {self.HEAD}\n" + "AAAA-\n" * 1_000 + "END0\n"
        for text, quarter in (
            wrapped(f"v {self.HEAD}\n", "AAAA-\n", 400_000, "END0\n"),
            (block * 400, block * 100),
        ):
            with self.subTest(size=len(text)):
                self.assertTrue(
                    scales_linearly(AuditRedactor._redact_wrapped_tokens, text, quarter=quarter), "not linear"
                )
                self.assertNotIn("AAAA", AuditRedactor._redact_wrapped_tokens(text))

    def test_a_head_ending_in_a_letter_or_digit_keeps_the_next_line(self):
        text = f"xoxb-SYNTHETIC-WHOLE-VALUE0\n{self.HEAD}\n{self.REST}\n"
        self.assertEqual(f"{self.MARK}\n{self.MARK}\n", AuditRedactor.redact_text(text))



def finishes_within(seconds, call, *args):
    """Whether `call(*args)` returns within `seconds`, run in a child process killed at the deadline.

    A child rather than a thread: one slow regex call holds the GIL, so a
    thread's deadline can't fire until the call returns. A quadratic
    regression then fails the test by name instead of running until the job's
    own timeout. Where `fork` isn't available the call runs inline, unbounded.
    """
    try:
        context = multiprocessing.get_context("fork")
    except ValueError:
        call(*args)
        return True
    child = context.Process(target=call, args=args, daemon=True)
    child.start()
    child.join(seconds)
    if child.is_alive():
        child.kill()
        child.join()
        return False
    return child.exitcode == 0


def scales_linearly(call, text, *args, quarter=None, deadline=60.0, max_ratio=8.0, repetitions=3, clock=time.thread_time):
    """Whether `call(*args, text)` takes time linear in `text`: the full text against a
    quarter of it, in the same process, each timed best of `repetitions`.

    A copy of agents/platform/scripts/test_credential_shapes.py's, as
    `finishes_within` above is a copy of its: these two trees' tests don't
    import each other. A ratio, not a bound in seconds, so a slower runner
    slows both runs alike (#9809). The two sizes are timed in turn. Linear
    is about 4 and quadratic about 16;
    `max_ratio` sits between them. A call that doesn't finish within
    `deadline` fails first, in a child process, so a quadratic regression
    fails by name rather than running on.

    It times with `time.thread_time`, the calling thread's CPU time, not the
    wall clock: a thread preempted by a busy neighbour on a shared runner
    accrues none while it waits, so a burst of load that lands on one timing
    and not the other doesn't skew the ratio (#10582). The work it guards, a
    regex's backtracking in CPython's engine, runs in this thread and counts
    in full, so a super-linear pattern still reads about 16.

    The quarter must be the same text, shorter. By default `text` must be
    four copies of its quarter, a run of one repeated unit. A text that wraps
    a run in a fixed head or tail passes `quarter` itself (`wrapped`).
    """
    if quarter is None:
        quarter = text[: len(text) // 4]
        if quarter * 4 != text:
            raise ValueError("scales_linearly needs a text that is four copies of its quarter, or a quarter")
    if not finishes_within(deadline, call, *args, text):
        return False

    def timed(sample, calls):
        started = clock()
        for _ in range(calls):
            call(*args, sample)
        return clock() - started

    # Each timing runs the call often enough that the quarter's takes at
    # least MIN_TIMED_SECONDS, the same count for both sizes: a call of a
    # millisecond or less would let clock resolution and cache noise decide
    # the ratio. The count is capped so the full text's timings together take
    # about half the deadline in CPU time (more in wall time on a loaded
    # runner, which the clock doesn't count): a call worse than quadratic, or one that slows only above some
    # size, would otherwise run here for many times the deadline with no limit,
    # and the job's own timeout would fire instead of the test failing by name.
    once = timed(quarter, 1)
    full_once = timed(text, 1)
    calls = max(1, math.ceil(MIN_TIMED_SECONDS / max(once, MIN_MEASURABLE_SECONDS)))
    calls = max(1, min(calls, math.floor(deadline / 2 / repetitions / max(full_once, MIN_MEASURABLE_SECONDS))))
    full, part = [], []
    for _ in range(repetitions):
        full.append(timed(text, calls))
        part.append(timed(quarter, calls))
    return min(full) / min(part) < max_ratio


# How long one timing of scales_linearly's quarter runs at least, and the
# shortest single timing it divides by (a faster call reads as this long).
MIN_TIMED_SECONDS = 0.05
MIN_MEASURABLE_SECONDS = 1e-6


def wrapped(head, unit, count, tail=""):
    """A run of `count` units between a fixed head and tail, and its quarter for `scales_linearly`."""
    if count % 4:
        raise ValueError("wrapped needs a count that divides by four")
    return head + unit * count + tail, head + unit * (count // 4) + tail


class TestLinearJwt(unittest.TestCase):
    """#8322: JWTs are masked in time linear in the text, as `JWT_PATTERN.sub` masks them."""

    MARK = "[REDACTED_SECRET]"
    LAYOUTS = (
        "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "eyJ-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "xeyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "eyJAAAA.eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "\\neyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "eyJhbGciOiJIUzI1.eyJzdWIi.SflKxwRJSMeKKF2Q",
        "eyJ-" * 50 + ".eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
    )
    # Near the broker's 4 MiB output cap, which a tool result reaches here too.
    RUNS = ("eyJ-" * (1024 * 1024), "eyJAAAAAAAAAA." * (300 * 1024), "eyJAAAAAAAAAAAA.eyJ-" * (200 * 1024))

    def test_masks_what_the_plain_pattern_masks(self):
        for text in self.LAYOUTS:
            with self.subTest(text=text[:40]):
                self.assertEqual(AuditRedactor.JWT_PATTERN.sub(self.MARK, text), AuditRedactor._mask_jwts(text))

    def test_many_starts_are_read_in_linear_time(self):
        for text in self.RUNS:
            with self.subTest(text=text[:16]):
                # The plain pattern ran for minutes on these.
                self.assertTrue(scales_linearly(AuditRedactor._mask_jwts, text), "not linear")


class TestJwtOverlap(unittest.TestCase):
    """A JWT that starts inside an earlier match's last part and runs on past it is masked through to its end."""

    REAL = "eyJ" + "R" * 20 + "." + "P" * 20 + "." + "S" * 20
    SHORT = "eyJ" + "A" * 12 + "." + "B" * 12 + ".CC-"

    def test_the_later_parts_go_with_the_mask(self):
        for text in (f"x {self.SHORT}{self.REAL} end", f"x {self.SHORT}{self.SHORT}{self.REAL} end"):
            with self.subTest(text=text[:20]):
                self.assertEqual("x [REDACTED_SECRET] end", AuditRedactor.redact_text(text))

    def test_a_jwt_starting_in_a_joined_jwts_middle_part_goes_too(self):
        third = "-eyJ" + "X" * 12 + "." + "Y" * 12 + "." + "Z" * 12
        text = f"x {self.SHORT}eyJ" + "R" * 12 + "." + "P" * 12 + third + " end"
        self.assertEqual("x [REDACTED_SECRET] end", AuditRedactor.redact_text(text))

    def test_a_jwt_starting_in_the_matchs_middle_part_goes_too(self):
        text = "x eyJ" + "A" * 12 + "." + "B" * 12 + "eyJ" + "R" * 12 + "." + "P" * 12 + "." + "S" * 12 + " end"
        self.assertEqual("x [REDACTED_SECRET] end", AuditRedactor.redact_text(text))

    def test_a_wrapped_jwt_starting_in_an_earlier_matchs_part_goes_whole(self):
        for text in (
            "x eyJ" + "A" * 12 + "." + "B" * 12 + "eyJ" + "R" * 12 + "." + "P" * 12 + "." + "S" * 10 + "-\n" + "T" * 10 + "\nnext\n",
            "x eyJ" + "A" * 10 + "." + "B" * 10 + "." + "C" * 6 + "eyJ" + "D" * 10 + "." + "E" * 10 + "." + "F" * 4 + "_\n  " + "G" * 10 + "\nnext\n",
        ):
            with self.subTest(text=text[:30]):
                self.assertEqual("x [REDACTED_SECRET]\nnext\n", AuditRedactor.redact_text(text))

    def test_two_jwts_joined_by_a_dot_go_as_one(self):
        jwt = "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q"
        self.assertEqual("x [REDACTED_SECRET] end", AuditRedactor.redact_text(f"x {jwt}.{jwt} end"))

    def test_a_key_glued_to_the_end_of_an_overlap_keeps_its_value_masked(self):
        # The glued-key pass reads the whole run the JWT mask takes, so a key
        # glued to its end stays and its value is masked.
        for text in (f"x {self.SHORT}{self.REAL}password=hunter2SYNTHvalue", f'x {self.SHORT}{self.REAL}_secret":"hunter2SYNTHvalue"'):
            with self.subTest(text=text[-30:]):
                out = AuditRedactor.redact_text(text)
                self.assertNotIn("hunter2SYNTHvalue", out)
                self.assertNotIn("R" * 20, out)

    def test_an_eyj_in_the_last_part_that_starts_no_longer_jwt_changes_nothing(self):
        for text in (f"x {self.SHORT}eyJtail end", "x eyJ" + "A" * 12 + "." + "B" * 12 + ".CCeyJ" + "D" * 12 + " end"):
            with self.subTest(text=text[:30]):
                self.assertEqual("x [REDACTED_SECRET] end", AuditRedactor.redact_text(text))

    def test_overlaps_are_read_in_linear_time(self):
        for text, quarter in (
            wrapped("", self.SHORT, 200_000, "end"),
            wrapped("", "eyJ" + "A" * 12 + "." + "B" * 12 + ".eyJ", 200_000),
            # One last part full of `eyJ`s that start nothing: each start is
            # skipped past, not stepped over one character at a time.
            wrapped("eyJ" + "A" * 12 + "." + "B" * 12 + ".", "eyJ", 200_000, ".x"),
        ):
            with self.subTest(text=text[:20]):
                self.assertTrue(scales_linearly(AuditRedactor._mask_jwts, text, quarter=quarter), "not linear")


class TestScalesLinearly(unittest.TestCase):
    """`scales_linearly` tells a quadratic call from a linear one by the ratio
    alone, well inside its deadline."""

    @staticmethod
    def _clock_for_durations(durations):
        elapsed = 0.0
        readings = []
        for duration in durations:
            readings.append(elapsed)
            elapsed += duration
            readings.append(elapsed)
        return iter(readings).__next__

    def test_a_linear_call_passes_and_a_quadratic_one_fails(self):
        now = 0.0

        def clock():
            return now

        def linear(text):
            nonlocal now
            now += len(text)

        def quadratic(text):
            nonlocal now
            now += len(text) ** 2

        self.assertTrue(scales_linearly(linear, SCALES_LINEARLY_SAMPLE, clock=clock))
        self.assertFalse(scales_linearly(quadratic, SCALES_LINEARLY_SAMPLE, clock=clock))

    def test_a_real_regex_rescan_fails_and_a_real_linear_scan_passes(self):
        # On the default clock, the real thing: `a*b` over a run of `a`s
        # rescans the rest of the run from every start, quadratic in CPython's
        # engine, and must read as not linear; one scan for `ab` must not.
        rescan, scan = re.compile(r"a*b"), re.compile(r"ab")
        run = "a" * 16000
        self.assertFalse(scales_linearly(rescan.findall, run), "a quadratic regex read as linear")
        self.assertTrue(scales_linearly(scan.findall, run), "a linear regex read as not linear")

    def test_it_times_cpu_not_the_wall_clock(self):
        # A wall-clock default lets a burst of load on a shared runner flip the
        # verdict (#10582); the thread's CPU time doesn't count time preempted.
        self.assertIs(inspect.signature(scales_linearly).parameters["clock"].default, time.thread_time)


    def test_a_slow_full_text_caps_the_repeat_count(self):
        if "fork" not in multiprocessing.get_all_start_methods():
            self.skipTest("fork start method required: without it the deadline check calls once more in this process")
        # The quarter alone would ask for many calls per timing; the full
        # text's own time caps that, so a call far worse than quadratic still
        # ends in the parent within the deadline's budget, failing by ratio.
        now = 0.0
        calls = 0

        def clock():
            return now

        def worse_than_quadratic(text):
            nonlocal now, calls
            calls += 1
            now += 5.0 if len(text) == len(SCALES_LINEARLY_SAMPLE) else 0.001

        self.assertFalse(scales_linearly(worse_than_quadratic, SCALES_LINEARLY_SAMPLE, clock=clock, deadline=30.0))
        # Two calibration calls, then three repetitions of one call on each
        # size: the quarter's 0.001 s would have asked for 50 a timing.
        self.assertEqual(calls, 2 + 3 * 2)

    def test_a_fast_quarter_is_repeated_until_it_takes_the_minimum(self):
        if "fork" not in multiprocessing.get_all_start_methods():
            self.skipTest("fork start method required: without it the deadline check calls once more in this process")
        # A call of a few milliseconds would let clock resolution decide the ratio,
        # so each timing repeats it until the quarter takes MIN_TIMED_SECONDS.
        now = 0.0
        calls = 0

        def clock():
            return now

        def linear(text):
            nonlocal now, calls
            calls += 1
            now += 0.012 if len(text) == len(SCALES_LINEARLY_SAMPLE) else 0.003

        self.assertTrue(scales_linearly(linear, SCALES_LINEARLY_SAMPLE, clock=clock, deadline=30.0))
        # 3 ms doesn't divide MIN_TIMED_SECONDS, so rounding down would fall short of it.
        per_timing = math.ceil(MIN_TIMED_SECONDS / 0.003)
        self.assertGreater(per_timing, MIN_TIMED_SECONDS / 0.003)
        # Two calibration calls, then three repetitions of per_timing calls on each size.
        self.assertEqual(calls, 2 + 3 * 2 * per_timing)

    def test_a_single_slow_reading_does_not_flip_the_verdict(self):
        def noop(_text):
            pass

        self.assertTrue(
            scales_linearly(
                noop,
                SCALES_LINEARLY_SAMPLE,
                clock=self._clock_for_durations(SCALES_LINEARLY_LINEAR_SPIKE_DURATIONS),
            )
        )
        self.assertFalse(
            scales_linearly(
                noop,
                SCALES_LINEARLY_SAMPLE,
                clock=self._clock_for_durations(SCALES_LINEARLY_QUADRATIC_SPIKE_DURATIONS),
            )
        )

    def test_exceeding_the_deadline_returns_false(self):
        if "fork" not in multiprocessing.get_all_start_methods():
            self.skipTest("fork start method required to enforce deadline")
        clock_called = False

        def unexpected_clock():
            nonlocal clock_called
            clock_called = True
            return 0.0

        def slow(_text):
            time.sleep(SCALES_LINEARLY_SLEEP_SECONDS)

        self.assertFalse(
            scales_linearly(
                slow,
                SCALES_LINEARLY_SAMPLE,
                deadline=SCALES_LINEARLY_DEADLINE_SECONDS,
                clock=unexpected_clock,
            )
        )
        self.assertFalse(clock_called)


class TestLinearSecretKv(unittest.TestCase):
    """#8467: credential-named key/value pairs are masked as `_reference`
    masks them, in time near one scan of the text however many word
    boundaries it holds. `_reference` is `SECRET_KV_PATTERN.sub(_mask_kv_value)`
    written as the obvious loop, plus #9277: an unquoted value with a
    credential key glued onto its end ends at that key."""

    FIXTURE = Path(__file__).resolve().parents[5] / "tests" / "conformance" / "fixtures" / "credential-shapes.json"
    ATOMS = (
        "password", "PASSWORD", "passwd", "secret", "token", "Tokens", "api_key", "api-key", "apikey",
        "access_token", "accessKey", "access-key", "secret_key", "client_secret", "clientSecret",
        "db.", "my-", "x_", "a", "ab", "9", "_", ".", "-", " ", "\t", "\n", "\r\n", "=", ":", " = ", ": ",
        '"', "'", "\\", "\\n", '\\"', ",", "{", "}", "[", "]", "value", "hunter2", "s3cr3t-Value_9",
        "[REDACTED_SECRET]", "${PASS}", "é", "日本",
    )
    SIZE = 4 * 1024 * 1024

    @staticmethod
    def _plain(text):
        return AuditRedactor.SECRET_KV_PATTERN.sub(AuditRedactor._mask_kv_value, text)

    @staticmethod
    def _reference(text):
        """The plain search, match after match, with the #9277 split: a bare
        value that `_glued_next_key` splits is masked up to the glued key, and
        the next match is the glued key's own, read without the leading
        boundary. With no split it is exactly `_plain`."""
        out, pos, glued = [], 0, -1
        while True:
            match = None
            if glued >= 0 and AuditRedactor.SECRET_KV_SEPARATOR_PATTERN.match(text, glued):
                match = AuditRedactor.SECRET_KV_GLUED_PATTERN.match(text, glued)
            if match is None:
                match = AuditRedactor.SECRET_KV_PATTERN.search(text, pos)
            glued = -1
            if match is None:
                break
            out.append(text[pos:match.start()])
            split = AuditRedactor._glued_next_key(text, match) if match.group("bare") is not None else None
            if split is None:
                out.append(AuditRedactor._mask_kv_value(match))
                pos = match.end()
            else:
                value = text[match.start("bare"):split]
                out.append(text[match.start():match.start("bare")])
                masked = AuditRedactor._is_credential_value(value) or AuditRedactor._is_credential_value(match.group("bare"))
                out.append("[REDACTED_SECRET]" if masked else value)
                pos = glued = split
        out.append(text[pos:])
        return "".join(out)

    def _assert_same(self, text):
        self.assertEqual(self._reference(text), AuditRedactor._redact_kv_pairs(text), repr(text[:120]))

    def test_the_reference_is_the_plain_pattern_where_no_value_is_split(self):
        for text in ("token: abc", "password = hunter2 tail", 'secret: "v\\"x" y', "a.token=v b.passwd: w"):
            with self.subTest(text=text):
                self.assertEqual(self._plain(text), self._reference(text))

    def test_masks_what_the_reference_masks(self):
        for case in json.loads(self.FIXTURE.read_text(encoding="utf-8"))["cases"]:
            with self.subTest(case=case["id"]):
                self._assert_same(case["text"])
        # Name prefixes either side of the pattern's 64-character cap.
        for length in range(55, 76):
            for prefix in ("a" * length, ("a." * length)[:length], "-" * length, "_" * length):
                for sep in ("=", ": ", '"=', "'=", " ="):
                    self._assert_same("x " + prefix + "password" + sep + "hunter2 tail")
                    self._assert_same(prefix + "token" + sep + '"v\\"x" y')

    def test_a_random_corpus_masks_what_the_reference_masks(self):
        rnd = random.Random(8467)
        for _ in range(20000):
            self._assert_same("".join(rnd.choice(self.ATOMS) for _ in range(rnd.randint(1, 30))))

    def test_worst_case_input_costs_about_what_prose_does(self):
        # Text dense with word boundaries and no credential word is what the
        # plain pattern was slow on: about 2.7 s per MiB, against about 0.1 s
        # for prose. Read near one scan, it costs about what prose of the same
        # size does. Compared rather than bounded in seconds, so a slow runner
        # slows both sides; the best of two readings each, in the thread's CPU
        # time, so time preempted by a busy neighbour isn't counted (#10582).
        def best(text):
            readings = []
            for _ in range(2):
                started = time.thread_time()
                AuditRedactor._redact_kv_pairs(text)
                readings.append(time.thread_time() - started)
            return min(readings)

        def fill(unit):
            return (unit * (self.SIZE // len(unit) + 1))[: self.SIZE]

        prose = best(fill("The deployment rolled out without errors and every replica is ready. "))
        for unit in ("ab.cd-ef_", "eyJ-", "a" * 64 + "token "):
            with self.subTest(unit=unit[:12]):
                self.assertLess(best(fill(unit)), 5 * prose + 0.05, "worst-case input read far slower than prose")
        # Text packed with real pairs costs one match each, and a pair whose
        # name prefix runs past the cap is no match but must not have its value
        # read again from each word inside it (that was quadratic): a rescan
        # shows as the full text costing about sixteen times its quarter
        # instead of about four. A ratio, not seconds: a busy runner took more
        # than the 8 s a bound in seconds gave this scan (#9879).
        for unit in ("a.token=v ", "a" * 65 + "token="):
            with self.subTest(unit=unit[:12]):
                copies = 4 * -(-self.SIZE // (4 * len(unit)))
                self.assertTrue(scales_linearly(AuditRedactor._redact_kv_pairs, unit * copies), "not linear")


class TestValueGluedToTheNextKey(unittest.TestCase):
    """#9277: a bare value with a credential key glued onto its end, and the
    key's separator after it, ends at that key, so both values are masked."""

    V1, V2 = "hunter2SYNTHvalueOne", "AIzaSecretSYNTHvalue2x"

    def test_the_glued_pattern_is_the_kv_pattern_without_its_leading_boundary(self):
        # Pinned so the two can't drift: the glued form is SECRET_KV_PATTERN's
        # own source with only the leading `\b` dropped.
        plain, glued = AuditRedactor.SECRET_KV_PATTERN.pattern, AuditRedactor.SECRET_KV_GLUED_PATTERN.pattern
        self.assertTrue(plain.startswith("(?i)\\b("), plain[:12])
        self.assertEqual(plain.replace("(?i)\\b(", "(?i)(", 1), glued)
        self.assertEqual(AuditRedactor.SECRET_KV_PATTERN.flags, AuditRedactor.SECRET_KV_GLUED_PATTERN.flags)

    def test_both_values_are_masked(self):
        for text, expected in (
            (f"api_key: {self.V1}token = {self.V2}", "api_key: [REDACTED_SECRET]token = [REDACTED_SECRET]"),
            (f"password={self.V1}token={self.V2}", "password=[REDACTED_SECRET]token=[REDACTED_SECRET]"),
            # The split is at the credential word: a prefix before it stays in
            # the first value's mask.
            (f"password: {self.V1}db_password: {self.V2}", "password: [REDACTED_SECRET]password: [REDACTED_SECRET]"),
        ):
            with self.subTest(text=text):
                out = AuditRedactor.redact_text(text)
                self.assertEqual(expected, out)
                self.assertEqual(out, AuditRedactor.redact_text(out), "a second pass changed the output")

    def test_the_split_is_at_the_rightmost_glued_key(self):
        # Rightmost: the last pair is read on its own, and what is before it
        # stays in one mask. A split at the first key would leave a glued
        # value that takes in the second, so it would not be made at all.
        text = f"password={self.V1}token={self.V2}token=lastSYNTHvalue3"
        self.assertEqual("password=[REDACTED_SECRET]token=[REDACTED_SECRET]", AuditRedactor.redact_text(text))

    def test_no_split_at_the_values_first_character(self):
        # A value that starts with a credential word has no first part to end.
        self.assertEqual("password=[REDACTED_SECRET]", AuditRedactor.redact_text(f"password=token={self.V2}"))

    def test_a_quoted_value_is_left_to_its_quote(self):
        text = f'password: "{self.V1}token={self.V2}"'
        self.assertEqual('password: "[REDACTED_SECRET]"', AuditRedactor.redact_text(text))

    def test_a_query_string_value_is_still_masked_whole(self):
        # A split leaves nothing of either value in the clear.
        for text in (f"password={self.V1}&token={self.V2}", f"url_token={self.V1}&api_key={self.V2}&x=1"):
            with self.subTest(text=text):
                out = AuditRedactor.redact_text(text)
                self.assertNotIn(self.V1, out)
                self.assertNotIn(self.V2, out)

    def test_a_quoted_value_after_a_glued_key_is_left_to_the_rules_after(self):
        # No split before a quote: the first value is masked whole, as on main,
        # and the quoted text after it is the following rules' to read.
        self.assertEqual(
            f"password=[REDACTED_SECRET]'{self.V2}'", AuditRedactor.redact_text(f"password={self.V1}token='{self.V2}'")
        )

    def test_a_glued_key_that_is_no_pair_of_its_own_leaves_the_value_whole(self):
        # A glued key whose separator has nothing a value can start with is
        # not split off: the value is masked whole, as on main.
        for text, expected in (
            (f"password: {self.V1}token= ", "password: [REDACTED_SECRET] "),
            (f"password: {self.V1}SECRET=", "password: [REDACTED_SECRET]"),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, AuditRedactor.redact_text(text))

    def test_no_split_where_the_glued_keys_value_would_take_in_a_later_key(self):
        # A glued key whose quoted value runs on to a later key's quote would
        # hide that key's value: the value is masked whole instead, as on main,
        # and the later pair keeps its own mask.
        v3 = "laterSYNTHvalue3"
        # The first value sits under a credential key in the first text; under
        # `"c"` it is no credential to any rule, on main too, so only the later
        # pair counts there.
        for text, first_under_a_key in (
            (f"secret-key: {self.V1}apikey='{self.V2} | x Token='{v3}' end", True),
            (f'{{"a": "b", "c": "{self.V1}apikey=\'{self.V2}\', d access_key": {v3}"}}', False),
        ):
            with self.subTest(text=text[:30]):
                out = AuditRedactor.redact_text(text)
                self.assertNotIn(v3, out)
                if first_under_a_key:
                    self.assertNotIn(self.V1, out)

    def test_no_split_where_the_glued_keys_unquoted_value_takes_in_a_later_key(self):
        # A separator with a quote before it (`token"=`) starts an unquoted
        # glued value that runs on to a later key: no split, as on main.
        text = 'password=abctoken"=xyzsecret="foo bar" next'
        out = AuditRedactor.redact_text(text)
        self.assertNotIn("foo bar", out)
        self.assertNotIn("abc", out)

    def test_no_split_where_the_glued_value_is_one_the_rule_leaves(self):
        # The glued value would stay in the clear after a split (an env
        # reference, `true`, `none`), where the whole value was masked.
        for text in (
            f"password={self.V1}token=$(AbC9xYzQ7Lm2)",
            f"DB_PASSWORD={self.V1}Token=true",
            f"password={self.V1}secret=none",
        ):
            with self.subTest(text=text):
                out = AuditRedactor.redact_text(text)
                self.assertTrue(out.endswith("=[REDACTED_SECRET]"), out)
                self.assertNotIn(self.V1, out)

    def test_the_first_part_is_masked_whenever_the_whole_value_was(self):
        # Alone, `none` is no credential; the whole value was one, so it stays masked.
        text = f"password: nonetoken: {self.V2}"
        self.assertEqual("password: [REDACTED_SECRET]token: [REDACTED_SECRET]", AuditRedactor.redact_text(text))

    def test_a_value_with_no_glued_key_is_masked_as_before(self):
        for text in (f"token: {self.V1}", f"password={self.V1}==", f"secret: {self.V1} token = other"):
            with self.subTest(text=text):
                self.assertNotIn(self.V1, AuditRedactor.redact_text(text))
        self.assertEqual("secret: [REDACTED_SECRET] token = [REDACTED_SECRET]", AuditRedactor.redact_text(f"secret: {self.V1} token = other"))

    def test_many_glued_keys_in_one_value_are_read_in_linear_time(self):
        # One bare value holding a long run of glued credential words, each
        # with a separator after it, and the same run with no separators.
        for text, quarter in (
            wrapped("password=", "atoken=", 40000, "z"),
            wrapped("password=", "atoken", 40000, " = z"),
            wrapped("password=", "atoken", 40000),
        ):
            with self.subTest(size=len(text), tail=text[-4:]):
                self.assertTrue(scales_linearly(AuditRedactor.redact_text, text, quarter=quarter), "not linear")


class TestGluedKey(unittest.TestCase):
    """#8714: a credential key glued to a ya29. token's end. The token's mask
    takes the key's letters, so the key/value rule ran out of keys and left
    the value; it now runs first on such a line, and only there."""

    FIXTURE = TestLinearSecretKv.FIXTURE
    VALUE = "SYNTHETICvaluexyz123"
    TOKEN = "ya29.SYNTHETICabcdefghij1234"

    @staticmethod
    def _without_the_pass(text):
        """What redact gives with the pass taken out: main's order."""
        with unittest.mock.patch.object(AuditRedactor, "_redact_glued_kv_pairs", classmethod(lambda cls, t: t)):
            return AuditRedactor.redact(text)

    def test_the_value_after_a_glued_key_is_masked(self):
        for glued in (
            f"{self.TOKEN}token={self.VALUE}",
            f"{self.TOKEN}secret: {self.VALUE}",
            f"x {self.TOKEN}password={self.VALUE}",
            f"x{self.TOKEN}token={self.VALUE}",
            f"{self.TOKEN}token = {self.VALUE}",
            # A real token's length: the key/value rule's walk back from the
            # key stops after 64 characters, short of the token's start.
            "ya29." + "A" * 200 + f"token={self.VALUE}",
            "ya29.a0AfB_" + "x" * 150 + "-" + "y" * 70 + f"access_token: {self.VALUE}",
            # Quoted keys, as the key/value rule's separator allows.
            f'{{"{self.TOKEN}token": "{self.VALUE}"}}',
            f"{self.TOKEN}token'={self.VALUE}",
            # An upper-case key, and two glued tokens on one line, each long
            # enough that the key/value rule's walk back can't find its key.
            "ya29." + "A" * 200 + f"TOKEN={self.VALUE}",
            "ya29." + "A" * 200 + f"token=v1 ya29." + "B" * 200 + f"secret: {self.VALUE}",
        ):
            with self.subTest(glued=glued):
                out = AuditRedactor.redact(glued)
                self.assertNotIn(self.VALUE, out)
                self.assertNotIn("ya29.", out)
                self.assertIn(self.VALUE, self._without_the_pass(glued), "the case must leak without the pass")

    def test_every_other_line_is_masked_as_before(self):
        plain = f"token={self.VALUE}"
        for text in (
            plain,
            f"{self.TOKEN} token={self.VALUE}",
            self.TOKEN,
            f"tok {plain}",
            f"{self.TOKEN}token={self.VALUE}\n{plain}\n",
            # Run first here, the key/value rule would take only "Bearer" and
            # leave the bearer rule nothing to find: the token would stay.
            "token: Bearer abcdefghijklmnop1234",
            f"{self.TOKEN}token={self.VALUE}\ntoken: Bearer abcdefghijklmnop1234\n",
        ):
            with self.subTest(text=text):
                out = AuditRedactor.redact(text)
                if "\n" in text:
                    second = text.splitlines()[1]
                    self.assertEqual(self._without_the_pass(second), out.splitlines()[1])
                else:
                    self.assertEqual(self._without_the_pass(text), out)

    def test_a_glued_line_masks_its_other_credentials_as_they_mask_alone(self):
        glued = f"{self.TOKEN}token={self.VALUE}"
        for other in (
            "token: Bearer abcdefghijklmnop1234",
            "Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==",
            "password: ghp_" + "a" * 36,
            "x-api-key: sk-ant-" + "d" * 40,
        ):
            with self.subTest(other=other):
                self.assertEqual(
                    AuditRedactor.redact(glued) + " " + AuditRedactor.redact(other),
                    AuditRedactor.redact(f"{glued} {other}"),
                )

    def test_only_a_glued_line_gets_the_early_pass(self):
        # Every other line keeps the usual order of the passes; no output this
        # file checks depends on it today, so the calls are what's pinned.
        glued = f"{self.TOKEN}token={self.VALUE}\n"
        text = f"token={self.VALUE}\n{glued}token: Bearer abcdefghijklmnop1234\n"
        seen = []
        real = AuditRedactor._redact_kv_pairs.__func__
        with unittest.mock.patch.object(
            AuditRedactor, "_redact_kv_pairs", classmethod(lambda cls, t: seen.append(t) or real(cls, t))
        ):
            AuditRedactor._redact_glued_kv_pairs(text)
        self.assertEqual(["[REDACTED_SECRET]token=" + self.VALUE + "\n"], seen)

    # The shared fixture's one case that glues a key to a token on purpose
    # (#9136); every other case must come out as it did without the pass.
    GLUED_FIXTURE_CASES = {"key-glued-to-a-jwts-last-part"}

    def test_the_shared_fixture_is_masked_as_before(self):
        cases = json.loads(self.FIXTURE.read_text(encoding="utf-8"))["cases"]
        for case in cases:
            if case["id"] in self.GLUED_FIXTURE_CASES:
                continue
            with self.subTest(case=case["id"]):
                self.assertFalse(AuditRedactor._has_glued_key(case["text"]))
                self.assertEqual(self._without_the_pass(case["text"]), AuditRedactor.redact(case["text"]))
        self.assertEqual(self.GLUED_FIXTURE_CASES, {c["id"] for c in cases if AuditRedactor._has_glued_key(c["text"])})

    def test_the_fixtures_glued_jwt_case_keeps_its_key_and_masks_its_value(self):
        case = next(c for c in json.loads(self.FIXTURE.read_text(encoding="utf-8"))["cases"] if c["id"] == "key-glued-to-a-jwts-last-part")
        self.assertEqual("auth dump: [REDACTED_SECRET]password=[REDACTED_SECRET]\n", AuditRedactor.redact(case["text"]))
        self.assertIn("hunter2SYNTH", self._without_the_pass(case["text"]), "the case must leak without the pass")

    def test_the_glued_key_scan_is_linear_on_a_long_run(self):
        # A regex with the sign after the token takes about a minute on these;
        # the scan reads each run once.
        for text, quarter in (
            wrapped("", "ya29.", 40000),
            wrapped("", "ya29." + "a" * 24, 8000),
            wrapped("", "ya29.", 40000, "=v"),
            # JWT starts, which join the scan (#9136): a run of `eyJ` with no
            # `.`, and dotted near-misses, each with a sign at the end.
            wrapped("", "eyJ-", 40000, "=v"),
            wrapped("", "eyJAAAA.", 40000, "=v"),
        ):
            with self.subTest(size=len(text), tail=text[-2:]):
                self.assertTrue(scales_linearly(AuditRedactor._has_glued_key, text, quarter=quarter), "not linear")
        self.assertTrue(AuditRedactor._has_glued_key("ya29." * 40000 + "=v"))
        # And the whole redaction of long glued lines.
        for text, quarter in (wrapped("", "ya29." + "a" * 200 + "token=v\n", 1000), wrapped("", "ya29.", 40000, "token=v")):
            with self.subTest(redact=len(text)):
                self.assertTrue(scales_linearly(AuditRedactor.redact, text, quarter=quarter), "not linear")


class TestGluedKeyOtherTokens(unittest.TestCase):
    """#8828: the same glued key after the other open-ended token shapes, and
    after a JWT (#9136).
    Their bodies take a key's letters as ya29.'s does, and a body that stops
    at `_` or `-` takes the first part of a compound key."""

    VALUE = TestGluedKey.VALUE
    GLUED = (
        "ghp_" + "A" * 36 + "token=" + VALUE,
        "gho_" + "A" * 36 + "secret: " + VALUE,
        "github_pat_11" + "A" * 70 + "secret: " + VALUE,
        "github_pat_11" + "A" * 22 + "_" + "b" * 59 + "password=" + VALUE,
        "xoxb-1234-5678-" + "a" * 24 + "password=" + VALUE,
        "xoxp-1234-5678-" + "a" * 24 + "-api-key=" + VALUE,
        "sk-" + "A" * 48 + "token=" + VALUE,
        "sk-" + "A" * 30 + "api_key=" + VALUE,
        "sk-proj-" + "A" * 60 + "api_key=" + VALUE,
        "sk-ant-api03-" + "A" * 60 + "client_secret: " + VALUE,
        '{"ghp_' + "A" * 36 + 'token": "' + VALUE + '"}',
        "x ghp_" + "A" * 36 + "token = " + VALUE,
        # A JWT's last part takes a glued key's letters the same way (#9136).
        "eyJ" + "A" * 20 + "." + "B" * 20 + "." + "C" * 20 + "password=" + VALUE,
        "eyJ" + "A" * 20 + "." + "B" * 20 + "." + "C" * 20 + "_api_key: " + VALUE,
        "x eyJ" + "A" * 20 + "." + "B" * 20 + "." + "C" * 20 + "client_secret = " + VALUE,
    )

    def test_the_value_after_a_glued_key_is_masked(self):
        for glued in self.GLUED:
            with self.subTest(glued=glued[:20]):
                out = AuditRedactor.redact(glued)
                self.assertNotIn(self.VALUE, out)
                self.assertNotIn("A" * 20, out)
                self.assertIn(self.VALUE, TestGluedKey._without_the_pass(glued), "the case must leak without the pass")

    def test_a_credential_value_that_starts_with_a_masked_head_is_masked_whole(self):
        # A glued token inside a credential key's quoted value: its head is
        # masked first, and the value, now starting with a marker, must still
        # be masked whole (#9136), on a line the glued pass takes for another
        # token and on one it takes for the value's own token.
        jwt = "eyJ" + "A" * 20 + "." + "B" * 20 + "." + "C" * 20
        ghp = "ghp_" + "Z" * 36
        for text in (
            ghp + ' token=x1SYNTH api_key="' + jwt + " password: " + self.VALUE + '"',
            '{"client_secret": "' + jwt + " password=" + self.VALUE + '", "gh": "' + ghp + ' token=x"}',
            "secret='" + jwt + " password=" + self.VALUE + "'",
            'secret="' + jwt + " password=" + self.VALUE + '"',
            'api_key="ya29.' + "Q" * 30 + "token: " + self.VALUE + '"',
        ):
            with self.subTest(text=text[:40]):
                out = AuditRedactor.redact(text)
                self.assertNotIn(self.VALUE, out)
                self.assertNotIn("A" * 20, out)
                self.assertEqual(out, AuditRedactor.redact(out), "a second pass changed the output")

    def test_a_value_of_only_markers_is_left_as_it_is(self):
        for text in ("token: [REDACTED_SECRET]", 'api_key="[REDACTED_SECRET]"', 'secret="[REDACTED_SECRET] [REDACTED_EMAIL]"'):
            with self.subTest(text=text):
                self.assertEqual(text, AuditRedactor.redact(text))

    def test_each_glued_token_on_a_line_is_masked_up_to_its_key(self):
        line = (
            "xoxb-1234-5678-" + "a" * 24 + "token=" + self.VALUE + " ya29." + "C" * 40 + "secret: " + self.VALUE
            + " sk-" + "B" * 30 + "api_key=" + self.VALUE
        )
        self.assertEqual(
            "[REDACTED_SECRET]token=[REDACTED_SECRET] [REDACTED_SECRET]secret: [REDACTED_SECRET]"
            " [REDACTED_SECRET]api_key=[REDACTED_SECRET]",
            AuditRedactor.redact(line),
        )

    def test_one_token_inside_another_is_masked_once(self):
        # A ya29. body takes an `sk-` run too: both match up to the same key.
        line = "ya29." + "a" * 20 + "sk-" + "A" * 30 + "token=" + self.VALUE
        self.assertEqual("[REDACTED_SECRET]token=[REDACTED_SECRET]", AuditRedactor.redact(line))

    def test_a_token_starting_inside_another_and_running_past_it_is_masked(self):
        # The ghp_ body stops at `_` after taking `github`; the github_pat_
        # token runs on. Without the pass, ghp_'s mask leaves `_pat_<body>`,
        # which no pattern then matches.
        line = "ghp_" + "A" * 20 + "github_pat_11" + "B" * 30 + "_x_token=" + self.VALUE
        self.assertIn("B" * 30, TestGluedKey._without_the_pass(line))
        self.assertEqual("[REDACTED_SECRET]token=[REDACTED_SECRET]", AuditRedactor.redact(line))

    def test_a_glued_key_after_a_bearer_token_keeps_its_key(self):
        # The bearer rule's value takes `=` but no other sign: run before the
        # head mask, it would take the key too, and the value would stay.
        for sign, end in ((": ", ""), (" = ", ""), ('": "', '"'), ("=", "")):
            with self.subTest(sign=sign):
                line = ('"' if end else "") + "Bearer ghp_" + "A" * 36 + "token" + sign + self.VALUE + end
                self.assertNotIn(self.VALUE, AuditRedactor.redact(line))

    def test_a_bearer_value_cut_by_a_glued_head_mask_is_masked_whole(self):
        # The head mask leaves the bearer rule fewer than 12 characters; the
        # value's start goes with the mask.
        for token in ("sk-" + "A" * 22, "ghp_" + "A" * 36, "ya29." + "A" * 22):
            with self.subTest(token=token[:4]):
                line = "Authorization: Bearer Zk9-" + token + "_token=x"
                out = AuditRedactor.redact(line)
                self.assertNotIn("Zk9", out)
                self.assertTrue(out.startswith("Authorization: Bearer [REDACTED_SECRET]"), out)

    def test_text_after_a_token_inside_a_bearer_value_is_masked_with_it(self):
        # A token inside a bearer value, then a joiner, more text and a glued
        # key: the text between the token and the key goes with the head mask,
        # so the bearer value keeps none of it.
        for token in ("ghp_" + "A" * 36, "sk-" + "A" * 22, "xoxb-1234-" + "a" * 12, "github_pat_11" + "B" * 22):
            for joiner in ("-", "_"):
                with self.subTest(token=token[:4], joiner=joiner):
                    line = "Authorization: Bearer " + token + joiner + "TAILPARTofBEARERcred0123456789_token=" + self.VALUE
                    out = AuditRedactor.redact(line)
                    self.assertNotIn("TAILPART", out)
                    self.assertNotIn(self.VALUE, out)
                    self.assertTrue(out.startswith("Authorization: Bearer [REDACTED_SECRET]"), out)

    def test_a_gap_of_only_joiners_stays_as_before(self):
        # Only `-` and `_` between the token and the key stay. (A `github_pat_`
        # body takes a lone `_`; `ghp_<body>_token=v` covers that joiner.)
        for gap in ("-", "-_"):
            with self.subTest(gap=gap):
                out = AuditRedactor.redact("github_pat_11" + "B" * 22 + gap + "token=" + self.VALUE)
                self.assertEqual(out, "[REDACTED_SECRET]" + gap + "token=[REDACTED_SECRET]")

    def test_a_hyphenated_key_glued_to_a_token_keeps_its_value_masked(self):
        # The key's tail alphabet holds `-`, so `api-key` is read whole.
        out = AuditRedactor.redact("ghp_" + "A" * 36 + "api-key=" + self.VALUE)
        self.assertNotIn(self.VALUE, out)

    def test_a_span_inside_an_earlier_one_keeps_the_earlier_end(self):
        # The `ghp_` token starts inside the `sk-` span, which runs to the key;
        # the merged span keeps the later end, so no joiner is left before it.
        line = "sk-" + "E" * 22 + "Xkeyghp_" + "A" * 36 + "_secret:" + self.VALUE
        self.assertEqual(AuditRedactor.redact(line), "[REDACTED_SECRET]secret:[REDACTED_SECRET]")

    def test_a_basic_value_cut_by_a_glued_head_mask_is_masked_whole(self):
        for token in ("sk-" + "A" * 22, "ghp_" + "A" * 36):
            with self.subTest(token=token[:4]):
                out = AuditRedactor.redact("Authorization: Basic Zk9-" + token + "_token=x")
                self.assertNotIn("Zk9", out)
                self.assertTrue(out.startswith("Authorization: Basic [REDACTED_SECRET]"), out)

    def test_a_token_without_a_glued_credential_key_is_masked_as_before(self):
        for text in (
            "sk-" + "A" * 30 + "foo=bar",
            # The body stops at `_`, and `_token` is a key the rule finds already.
            "ghp_" + "A" * 36 + "_token=" + self.VALUE,
            "ghp_" + "A" * 36 + " token=" + self.VALUE,
            "ghp_" + "A" * 36,
            "xoxb-1234-5678-" + "a" * 24 + "_" + "x" * 70 + "=v",
        ):
            with self.subTest(text=text[:20]):
                self.assertEqual(TestGluedKey._without_the_pass(text), AuditRedactor.redact(text))

    def test_the_scan_is_linear_on_long_runs_of_every_shape(self):
        for text, quarter in (
            wrapped("", "sk-" + "A" * 20 + "_", 20000),
            wrapped("", "ghp_" + "A" * 20 + "_", 20000, "=v"),
            wrapped("", "xoxb-" + "a" * 20 + "_", 20000, "=v"),
            wrapped("", "github_pat_" + "A" * 20 + "-", 15000, "=v"),
            wrapped("", "ghp_" + "A" * 36 + "token=v ", 5000),
        ):
            with self.subTest(text=text[:12], size=len(text)):
                self.assertTrue(scales_linearly(AuditRedactor.redact, text, quarter=quarter), "not linear")


class TestMaskPrivateKeys(unittest.TestCase):
    """`PRIVATE_KEY_PATTERN.sub` read to the end of the text from each BEGIN
    line that no END line follows, so a text that repeats a key header cost
    quadratic time (#6072). `mask_private_keys` reads the text once and must
    mask exactly what the pattern's `sub` masked."""

    # The texts of the pattern and of its two halves before #6072. The class
    # must keep them, and a pattern compiled from the whole text here is the
    # reference for equal output, so that the reference is not the code
    # under test.
    OLD_BEGIN_TEXT = r"-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+|PGP\s+)?PRIVATE\s+KEY(?:\s+BLOCK)?-----"
    OLD_END_TEXT = r"-----END\s+(?:RSA\s+|EC\s+|OPENSSH\s+|PGP\s+)?PRIVATE\s+KEY(?:\s+BLOCK)?-----"
    OLD_PATTERN_TEXT = OLD_BEGIN_TEXT + r"[\s\S]*?" + OLD_END_TEXT
    MARKER = "[REDACTED_PRIVATE_KEY]"
    # BEGIN and END lines: each kind of the pattern on each side, other cases,
    # blanks of other kinds and more than one blank between the words, and
    # lines that only look like a key line.
    LINE_UNITS = [
        "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----", "-----BEGIN RSA PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----",
        "-----BEGIN EC PRIVATE KEY-----", "-----END EC PRIVATE KEY-----", "-----BEGIN OPENSSH PRIVATE KEY-----", "-----END OPENSSH PRIVATE KEY-----",
        "-----BEGIN PGP PRIVATE KEY BLOCK-----", "-----END PGP PRIVATE KEY BLOCK-----", "-----begin openssh private key-----", "-----End\tPrivate\nKey-----",
        "-----BEGIN\xa0PRIVATE\x0bKEY-----", "-----END  PRIVATE\xa0KEY-----", "-----BEGIN  PRIVATE\tKEY-----", "-----END\nPRIVATE  KEY-----",
        "-----BEGIN PRIVATE KEY", "END PRIVATE KEY-----", "-----BEGIN CERTIFICATE-----", "-----END CERTIFICATE-----", "-----BEGIN DSA PRIVATE KEY-----", "-----END DSA PRIVATE KEY-----",
    ]
    PIECE_UNITS = ["-----", "----", "-", "BEGIN PRIVATE KEY-----", "-----END", " ", "\n", "\r\n", "MIIE", "x"]

    @classmethod
    def setUpClass(cls):
        import re

        cls.old_pattern = re.compile(cls.OLD_PATTERN_TEXT, re.IGNORECASE)

    def _old(self, text):
        return self.old_pattern.sub(self.MARKER, text)

    def _strings(self, short, count, seed):
        """Every string of up to `short` units; every string of four of the
        first sixteen lines with gaps between them (five kinds of first gap,
        two of each later one); then `count` random ones, half of them of
        lines and pieces with fill between, half of smaller pieces."""
        import itertools
        import random

        units = self.LINE_UNITS + self.PIECE_UNITS
        for length in range(short + 1):
            for combo in itertools.product(units, repeat=length):
                yield "".join(combo)
        lines = self.LINE_UNITS[:16]
        for combo in itertools.product(lines, ["", "\n", " x ", "-----", "\nMIIE\n"], lines, ["", "\n"], lines[:8], ["\n", "x"], lines[:8]):
            yield "".join(combo)
        rng = random.Random(seed)
        pieces = ["-----", "----", "------", "-", "BEGIN", "END", "begin", "End", " ", "  ", "\n", "\t", "\xa0", "RSA", "EC", "OPENSSH", "PGP", "DSA", "PRIVATE", "private", "KEY", "BLOCK", "PUBLIC", "MIIE", "x", "+/=", "\r\n"]
        for index in range(count):
            if index % 2:
                yield "".join(rng.choice(units) + rng.choice(["", "", " ", "\n", "x", "-----"]) for _ in range(rng.randint(1, 12)))
            else:
                yield "".join(rng.choice(pieces) for _ in range(rng.randint(3, 40)))

    def test_the_pattern_and_its_halves_keep_their_text_and_flags(self):
        import re

        pattern = AuditRedactor.PRIVATE_KEY_PATTERN
        # Other code searches with the pattern and needs a compiled one.
        self.assertIsInstance(pattern, re.Pattern)
        self.assertEqual(pattern.pattern, self.OLD_PATTERN_TEXT)
        self.assertEqual(AuditRedactor.PRIVATE_KEY_BEGIN_PATTERN.pattern, self.OLD_BEGIN_TEXT)
        self.assertEqual(AuditRedactor.PRIVATE_KEY_END_PATTERN.pattern, self.OLD_END_TEXT)
        # The mask uses the halves: a flag on one of them changes what is masked.
        for compiled in (pattern, AuditRedactor.PRIVATE_KEY_BEGIN_PATTERN, AuditRedactor.PRIVATE_KEY_END_PATTERN):
            self.assertEqual(compiled.flags, self.old_pattern.flags)
        self.assertEqual(redactor_module.REDACTED_PRIVATE_KEY_MARKER, self.MARKER)

    def test_the_one_pass_mask_masks_what_the_pattern_masked(self):
        masked = 0
        for text in self._strings(short=3, count=20000, seed=6072):
            want = self._old(text)
            self.assertEqual(AuditRedactor.mask_private_keys(text), want, repr(text))
            masked += want != text
        # The strings must reach the mask: many of them hold a key block.
        self.assertGreater(masked, 20000)

    def test_the_mask_keeps_the_cases_that_shaped_it(self):
        begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
        marker = self.MARKER
        for text, want in (
            (begin + "\nMIIE\n" + end, marker),
            ("a " + begin + end + " b", "a " + marker + " b"),
            # No END line behind the first BEGIN line: nothing is masked, also behind a later BEGIN line.
            (begin + "\nMIIE\n", begin + "\nMIIE\n"),
            (begin + "\n" + begin + "\n" + begin, begin + "\n" + begin + "\n" + begin),
            # The block runs from the first BEGIN line to the first END line behind it.
            (begin + " x " + begin + " y " + end + " z " + end, marker + " z " + end),
            (end + " x " + begin + " y " + end, end + " x " + marker),
            # Two blocks, then a BEGIN line with no END line.
            (begin + "1" + end + " and " + begin + "2" + end + " and " + begin, marker + " and " + marker + " and " + begin),
            # The END line does not share its dashes with the BEGIN line.
            ("-----BEGIN PRIVATE KEY-----END PRIVATE KEY-----", "-----BEGIN PRIVATE KEY-----END PRIVATE KEY-----"),
            ("-----BEGIN PRIVATE KEY----------END PRIVATE KEY-----", marker),
            # The kinds of the two lines may differ; the case and the blanks may be any.
            ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END EC PRIVATE KEY-----", marker),
            ("-----begin  pgp\tprivate\nkey block-----x-----END PRIVATE KEY-----", marker),
            ("k: -----BEGIN\xa0PRIVATE KEY-----\nMIIE\n-----END\x0bPRIVATE KEY----- ok", "k: " + marker + " ok"),
            ("-----BEGIN DSA PRIVATE KEY-----\nMIIE\n-----END DSA PRIVATE KEY-----", "-----BEGIN DSA PRIVATE KEY-----\nMIIE\n-----END DSA PRIVATE KEY-----"),
            # The END line is found however far behind the BEGIN line it stands.
            ("key: " + begin + "\n" + "MIIEow" * 20000 + "\n" + end + " done", "key: " + marker + " done"),
            ("", ""),
            ("no key here", "no key here"),
        ):
            with self.subTest(text=text[:60]):
                self.assertEqual(self._old(text), want)
                self.assertEqual(AuditRedactor.mask_private_keys(text), want)

    def test_each_entry_point_masks_a_key_block(self):
        block = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----"
        open_header = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow"
        self.assertEqual(AuditRedactor.redact_text("key: " + block + " then " + open_header), "key: " + self.MARKER + " then " + open_header)
        self.assertEqual(AuditRedactor.redact_text_counted("a " + block + " b " + block), ("a " + self.MARKER + " b " + self.MARKER, {"credential": 2}))
        self.assertEqual(AuditRedactor.redact({"note": ["x " + block]}), {"note": ["x " + self.MARKER]})
        # A JSON string that holds the block with escaped line ends.
        self.assertEqual(AuditRedactor.redact_text(json.dumps({"pem": block})), json.dumps({"pem": self.MARKER}))

    def test_key_headers_with_no_end_line_redact_in_linear_time(self):
        # 300 KB of key headers with no END line, as a bare run and inside
        # log lines. The pattern's `sub` needs 9 s and 4 s of CPU time on
        # them; the one-pass mask leaves the redactor at 0.03 s, the time of
        # a text of this size with no header. The bound is on CPU time. The
        # coverage job in CI runs about 5 times slower than a developer's
        # machine, which leaves the 1 s bound a margin of about 5.
        for text in (
            "-----BEGIN PRIVATE KEY-----\n" * 11000,
            "2026-11-17 error: -----BEGIN RSA PRIVATE KEY----- in file\n" * 5200,
        ):
            with self.subTest(text=text[:40]):
                start = time.process_time()
                out = AuditRedactor.redact_text(text)
                self.assertLess(time.process_time() - start, 1.0)
                self.assertEqual(out, text)

    def test_key_headers_with_no_end_line_mask_in_linear_time(self):
        # The mask alone, on 840 KB and 870 KB of the same two shapes: 0.001 s
        # of CPU time. A form that looks for the END line again from each
        # BEGIN line gives the same output with a smaller quadratic cost
        # than `sub`; it needs 4 s or more here, and only about 1.4 s on the
        # shorter texts of the test above.
        for text in (
            "-----BEGIN PRIVATE KEY-----\n" * 30000,
            "2026-11-17 error: -----BEGIN RSA PRIVATE KEY----- in file\n" * 15000,
        ):
            with self.subTest(text=text[:40]):
                start = time.process_time()
                out = AuditRedactor.mask_private_keys(text)
                self.assertLess(time.process_time() - start, 1.0)
                self.assertEqual(out, text)


class TestRedactStructures(unittest.TestCase):

    def test_sensitive_key_redacts_the_whole_value(self):
        self.assertEqual(
            AuditRedactor.redact({"apiKey": "not-even-a-known-shape"}),
            {"apiKey": "[REDACTED_SECRET]"},
        )

    def test_camel_case_and_snake_case_keys_both_match(self):
        for key in ("clientSecret", "client_secret", "CLIENT_SECRET", "client-secret"):
            with self.subTest(key=key):
                self.assertEqual(AuditRedactor.redact({key: "v"}), {key: "[REDACTED_SECRET]"})

    def test_keys_that_merely_contain_a_sensitive_word_are_not_matched(self):
        # Whole-word matching: `tokenizer` is not `token`, `author` is not `auth`.
        self.assertEqual(
            AuditRedactor.redact({"tokenizer": "tiktoken", "author": "release-bot"}),
            {"tokenizer": "tiktoken", "author": "release-bot"},
        )

    def test_email_keys_are_redacted_by_key_not_by_shape(self):
        # The value is not address-shaped, so only the key can catch it.
        self.assertEqual(
            AuditRedactor.redact({"userEmail": "alice"}), {"userEmail": "[REDACTED_EMAIL]"}
        )

    def test_nested_containers_are_walked(self):
        payload = {
            "tool": "kubectl",
            "args": ["--token", "Bearer abcdefghij0123456789"],
            "env": {"nested": {"password": "hunter2"}},
            "meta": ("contact alice@example.com",),
        }
        result = AuditRedactor.redact(payload)
        self.assertEqual(result["tool"], "kubectl")
        self.assertIn("Bearer [REDACTED_SECRET]", result["args"][1])
        self.assertEqual(result["env"]["nested"]["password"], "[REDACTED_SECRET]")
        self.assertEqual(result["meta"], ("contact [REDACTED_EMAIL]",))

    def test_a_parsed_secret_has_its_data_blanked(self):
        secret = {
            "kind": "Secret",
            "metadata": {"name": "db"},
            "data": {"db-pass": "aHVudGVy"},
            "stringData": {"url": "plain-text-value"},
        }
        self.assertEqual(
            AuditRedactor.redact(secret),
            {
                "kind": "Secret",
                "metadata": {"name": "db"},
                "data": {"db-pass": "[REDACTED_SECRET]"},
                "stringData": {"url": "[REDACTED_SECRET]"},
            },
        )
        # The same fields on any other kind are only redacted by shape.
        config_map = {"kind": "ConfigMap", "data": {"LOG_LEVEL": "debug"}}
        self.assertEqual(AuditRedactor.redact(config_map), config_map)

    def test_a_parsed_env_entry_and_credential_names_are_masked_by_key(self):
        payload = {
            "env": [
                {"name": "DB_PASSWORD", "value": "hunter2"},
                {"name": "LOG_LEVEL", "value": "debug"},
            ],
            "accessKey": "minio-root-pw",
            "token": "true",
        }
        redacted, counts = AuditRedactor.redact_counted(payload)
        self.assertEqual(
            redacted,
            {
                "env": [
                    {"name": "DB_PASSWORD", "value": "[REDACTED_SECRET]"},
                    {"name": "LOG_LEVEL", "value": "debug"},
                ],
                "accessKey": "[REDACTED_SECRET]",
                # A switch, as in the text rules.
                "token": "true",
            },
        )
        self.assertEqual(counts, {"credential": 2})
        self.assertEqual(AuditRedactor.redact(payload), redacted)

    def test_a_value_that_only_starts_with_a_marker_is_still_masked(self):
        self.assertEqual(
            AuditRedactor.redact({"password": "[REDACTED_SECRET] ghp_" + "a" * 36}),
            {"password": "[REDACTED_SECRET]"},
        )
        self.assertEqual(
            AuditRedactor.redact_counted({"token": "[REDACTED_SECRET]"}),
            ({"token": "[REDACTED_SECRET]"}, {}),
        )

    def test_keys_that_name_or_point_at_a_credential_are_not_masked(self):
        payload = {
            "secretName": "db-creds",
            "tokenPath": "/var/run/secrets/token",
            "authMode": "iam",
            "passwordFile": "/etc/pw",
            "api_key": "abcd1234efgh",
        }
        self.assertEqual(
            AuditRedactor.redact(payload),
            {**payload, "api_key": "[REDACTED_SECRET]"},
        )

    def test_sensitive_key_holding_a_container_still_recurses(self):
        result = AuditRedactor.redact({"credentials": {"user": "alice@example.com"}})
        self.assertEqual(result["credentials"]["user"], "[REDACTED_EMAIL]")

    def test_bytes_stay_bytes(self):
        self.assertEqual(
            AuditRedactor.redact(b"mail alice@example.com"), b"mail [REDACTED_EMAIL]"
        )

    def test_non_text_scalars_pass_through_unchanged(self):
        payload = {"count": 3, "ok": True, "ratio": 1.5, "missing": None}
        self.assertEqual(AuditRedactor.redact(payload), payload)

    def test_non_string_keys_do_not_raise(self):
        self.assertEqual(AuditRedactor.redact({1: "a", None: "b"}), {1: "a", None: "b"})


class TestHmacHash(unittest.TestCase):

    def setUp(self):
        self._previous = os.environ.get(SALT_ENV_VAR)
        os.environ[SALT_ENV_VAR] = "test-salt"
        redactor_module._fallback_salt = None

    def tearDown(self):
        if self._previous is None:
            os.environ.pop(SALT_ENV_VAR, None)
        else:
            os.environ[SALT_ENV_VAR] = self._previous
        redactor_module._fallback_salt = None

    def test_hash_is_stable_and_hex(self):
        first = AuditRedactor.hmac_hash("alice@example.com")
        self.assertEqual(first, AuditRedactor.hmac_hash("alice@example.com"))
        self.assertEqual(len(first), 64)
        int(first, 16)

    def test_different_inputs_give_different_hashes(self):
        self.assertNotEqual(
            AuditRedactor.hmac_hash("alice@example.com"),
            AuditRedactor.hmac_hash("bob@example.com"),
        )

    def test_the_salt_changes_the_hash(self):
        with_test_salt = AuditRedactor.hmac_hash("alice@example.com")
        os.environ[SALT_ENV_VAR] = "another-salt"
        self.assertNotEqual(with_test_salt, AuditRedactor.hmac_hash("alice@example.com"))

    def test_the_plaintext_never_appears_in_the_digest(self):
        self.assertNotIn("alice", AuditRedactor.hmac_hash("alice@example.com"))

    def test_empty_value_is_empty(self):
        self.assertEqual(AuditRedactor.hmac_hash(""), "")
        self.assertEqual(AuditRedactor.hmac_hash(None), "")

    def test_missing_salt_degrades_instead_of_raising(self):
        os.environ.pop(SALT_ENV_VAR, None)
        with self.assertLogs(redactor_module.logger, level=logging.WARNING) as captured:
            first = AuditRedactor.hmac_hash("alice@example.com")
        self.assertEqual(len(first), 64)
        self.assertIn(SALT_ENV_VAR, captured.output[0])

        # Stable within the process, and the warning is not repeated per call.
        with self.assertRaises(AssertionError):
            with self.assertLogs(redactor_module.logger, level=logging.WARNING):
                second = AuditRedactor.hmac_hash("alice@example.com")
        self.assertEqual(first, second)


class TestPseudonymiseIdentity(unittest.TestCase):

    def setUp(self):
        self._previous = os.environ.get(SALT_ENV_VAR)
        os.environ[SALT_ENV_VAR] = "test-salt"

    def tearDown(self):
        if self._previous is None:
            os.environ.pop(SALT_ENV_VAR, None)
        else:
            os.environ[SALT_ENV_VAR] = self._previous

    def test_an_address_is_hashed(self):
        result = AuditRedactor.pseudonymise_identity("alice@example.com")
        self.assertEqual(result, AuditRedactor.hmac_hash("alice@example.com"))
        self.assertNotIn("@", result)

    def test_an_opaque_slack_id_is_left_readable(self):
        # Already a pseudonym; hashing it would only cost operators the ability
        # to correlate a session with the Slack member directory.
        self.assertEqual(AuditRedactor.pseudonymise_identity("U012ABCDEF"), "U012ABCDEF")

    def test_empty_and_none_are_empty(self):
        self.assertEqual(AuditRedactor.pseudonymise_identity(""), "")
        self.assertEqual(AuditRedactor.pseudonymise_identity(None), "")

    def test_non_string_input_does_not_raise(self):
        self.assertEqual(AuditRedactor.pseudonymise_identity(42), "42")


class TestRedactionRules(unittest.TestCase):
    """The operator-configured layer that runs after the credential patterns."""

    def setUp(self):
        self._previous = os.environ.get(SALT_ENV_VAR)
        os.environ[SALT_ENV_VAR] = "test-salt"
        redactor_module._fallback_salt = None

    def tearDown(self):
        if self._previous is None:
            os.environ.pop(SALT_ENV_VAR, None)
        else:
            os.environ[SALT_ENV_VAR] = self._previous
        redactor_module._fallback_salt = None

    def test_no_rules_leaves_the_output_exactly_as_before(self):
        text = "pod at 10.0.0.5 in prod-eu-1 with ya29." + "A" * 40
        self.assertEqual(AuditRedactor.redact_text(text), AuditRedactor.redact_text(text, None))
        self.assertEqual(AuditRedactor.redact_text(text), AuditRedactor.redact_text(text, []))
        self.assertIn("10.0.0.5 in prod-eu-1", AuditRedactor.redact_text(text))

    def test_ip_literals_are_masked(self):
        rules = AuditRedactor.ip_rules("mask")
        self.assertEqual(
            AuditRedactor.redact_text("from 10.0.0.5 to fe80::1 done", rules),
            "from [REDACTED_IP] to [REDACTED_IP] done",
        )

    def test_ip_literals_are_pseudonymised_stably(self):
        rules = AuditRedactor.ip_rules("pseudonym")
        first = AuditRedactor.redact_text("10.0.0.5", rules)
        self.assertRegex(first, r"^\[ip:[0-9a-f]{12}\]$")
        self.assertEqual(first, AuditRedactor.redact_text("10.0.0.5", rules))
        self.assertNotEqual(first, AuditRedactor.redact_text("10.0.0.6", rules))
        # The token is the salted HMAC prefix, so it moves with the salt and
        # nothing in it is the address.
        os.environ[SALT_ENV_VAR] = "another-salt"
        self.assertNotEqual(first, AuditRedactor.redact_text("10.0.0.5", rules))

    def test_equivalent_ipv6_spellings_share_a_pseudonym(self):
        rules = AuditRedactor.ip_rules("pseudonym")
        self.assertEqual(
            AuditRedactor.redact_text("::1", rules),
            AuditRedactor.redact_text("0:0:0:0:0:0:0:1", rules),
        )

    def test_allowlisted_cidrs_are_left_alone(self):
        rules = AuditRedactor.ip_rules("mask", ["127.0.0.0/8", "10.96.0.0/12", "fd00::/8"])
        text = "127.0.0.1 10.96.0.10 fd00::1 stay; 10.0.0.5 fe80::1 go"
        self.assertEqual(
            AuditRedactor.redact_text(text, rules),
            "127.0.0.1 10.96.0.10 fd00::1 stay; [REDACTED_IP] [REDACTED_IP] go",
        )

    def test_ip_action_off_disables_the_ip_rules(self):
        self.assertEqual(AuditRedactor.ip_rules("off"), [])

    def test_things_that_look_like_addresses_but_are_not(self):
        rules = AuditRedactor.ip_rules("mask")
        for text in (
            "at 12:30:45 on 2026-09-09T16:27:58Z",
            "mac aa:bb:cc:dd:ee:ff",
            "image litellm:v1.98.0 and version 1.2.3",
            "octet 999.1.1.1 is not an address",
            "a longer dotted run 1.2.3.4.5",
        ):
            with self.subTest(text=text):
                self.assertEqual(AuditRedactor.redact_text(text, rules), text)

    def test_an_address_with_a_port_or_a_prefix_length_keeps_its_suffix(self):
        rules = AuditRedactor.ip_rules("mask")
        self.assertEqual(
            AuditRedactor.redact_text("10.0.0.5:8080 and 10.0.0.0/8", rules),
            "[REDACTED_IP]:8080 and [REDACTED_IP]/8",
        )

    def test_a_literal_rule_matches_the_exact_string_only(self):
        rules = AuditRedactor.rules_from_config(
            {"rules": [{"name": "cluster-name", "literal": "prod.eu-1", "action": "pseudonym"}]}
        )
        result = AuditRedactor.redact_text("prod.eu-1 is not prodXeu-1", rules)
        self.assertRegex(result, r"^\[cluster-name:[0-9a-f]{12}\] is not prodXeu-1$")

    def test_a_pattern_rule_masks_under_its_own_name(self):
        rules = AuditRedactor.rules_from_config(
            {"ip": {"action": "off"}, "rules": [{"name": "project", "pattern": r"my-proj-\d+"}]}
        )
        self.assertEqual(
            AuditRedactor.redact_text("in my-proj-42 now", rules), "in [REDACTED_PROJECT] now"
        )

    def test_rules_run_after_the_credential_patterns(self):
        # A rule cannot un-redact a credential by matching it first.
        rules = AuditRedactor.rules_from_config(
            {"ip": {"action": "off"}, "rules": [{"name": "t", "pattern": "ya29", "action": "mask"}]}
        )
        token = "ya29." + "A" * 40
        self.assertEqual(AuditRedactor.redact_text(token, rules), "[REDACTED_SECRET]")

    def test_the_config_loader_defaults_to_ip_pseudonyms(self):
        rules = AuditRedactor.rules_from_config({})
        self.assertEqual([r.name for r in rules], ["ip", "ip"])
        self.assertTrue(all(r.action == "pseudonym" for r in rules))
        self.assertEqual(
            [(r.name, r.action) for r in AuditRedactor.rules_from_config(None)],
            [(r.name, r.action) for r in rules],
        )

    def test_the_config_loader_refuses_what_it_does_not_understand(self):
        for config in (
            {"ip": {"action": "reverse"}},
            {"ip": {"allowCidrs": ["not-a-cidr"]}},
            {"ip": {"cidrs": []}},
            {"rules": [{"name": "x", "pattern": "a", "action": "hash"}]},
            {"rules": [{"name": "x", "pattern": "a", "literal": "a"}]},
            {"rules": [{"name": "x"}]},
            {"rules": [{"name": "x", "pattern": "("}]},
            {"rules": [{"name": "bad name", "pattern": "a"}]},
            {"rules": [{"pattern": "a"}]},
            {"rules": [{"name": "x", "regex": "a"}]},
            {"rules": ["x"]},
            {"extra": {}},
            # Empty, or matching the empty string: either would put a marker
            # between every character of every request.
            {"rules": [{"name": "x", "literal": ""}]},
            {"rules": [{"name": "x", "pattern": ""}]},
            {"rules": [{"name": "x", "pattern": "a*"}]},
            {"rules": [{"name": "x", "pattern": "(?:)"}]},
            # What YAML makes of a blank value, a bare `yes` and `1.10`; each
            # would otherwise become a rule for a word the operator never wrote.
            {"rules": [{"name": "x", "literal": None}]},
            {"rules": [{"name": "x", "pattern": None}]},
            {"rules": [{"name": "x", "literal": True}]},
            {"rules": [{"name": "x", "literal": 1.1}]},
            {"rules": [{"name": 7, "literal": "a"}]},
            {"rules": [{"name": "x", "literal": "a", "action": False}]},
            {"ip": {"action": False}},
        ):
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    AuditRedactor.rules_from_config(config)

    def test_a_mask_marker_folds_the_name_to_one_spelling(self):
        import re

        for name in ("cluster-name", "cluster.name", "cluster_name", "cluster--name"):
            with self.subTest(name=name):
                rule = RedactionRule(name, re.compile("x"), "mask")
                self.assertEqual(rule.mask, "[REDACTED_CLUSTER_NAME]")

    def test_a_generator_of_rules_is_not_spent_after_the_first_string(self):
        rules = (rule for rule in AuditRedactor.ip_rules("mask"))
        self.assertEqual(
            AuditRedactor.redact({"a": "10.0.0.5", "b": ["10.0.0.6", {"c": "10.0.0.7"}]}, rules),
            {"a": "[REDACTED_IP]", "b": ["[REDACTED_IP]", {"c": "[REDACTED_IP]"}]},
        )

    def test_a_rule_with_an_unknown_action_is_refused_at_construction(self):
        import re

        with self.assertRaises(ValueError):
            RedactionRule("x", re.compile("a"), "hash")

    def test_counts_name_every_layer_that_fired(self):
        rules = AuditRedactor.rules_from_config(
            {"rules": [{"name": "cluster-name", "literal": "prod-eu-1"}]}
        )
        text = "ya29." + "A" * 40 + " alice@example.com 10.0.0.5 10.0.0.6 prod-eu-1"
        redacted, counts = AuditRedactor.redact_text_counted(text, rules)
        self.assertEqual(counts, {"credential": 1, "email": 1, "ip": 2, "cluster-name": 1})
        for literal in ("ya29", "alice", "10.0.0", "prod-eu-1"):
            self.assertNotIn(literal, redacted)
        # Nothing to do, nothing counted -- and an already-masked marker is not
        # counted as work this call did.
        self.assertEqual(AuditRedactor.redact_text_counted("[REDACTED_SECRET] ok", rules)[1], {})

    def test_a_url_password_is_masked_before_the_host_is_pseudonymised(self):
        rules = AuditRedactor.ip_rules("mask")
        redacted, counts = AuditRedactor.redact_text_counted(
            "postgres://checkout:hunter2-example-pw@10.20.3.14:5432/orders", rules
        )
        self.assertEqual(
            redacted, "postgres://checkout:[REDACTED_SECRET]@[REDACTED_IP]:5432/orders"
        )
        self.assertEqual(counts, {"credential": 1, "ip": 1})

    def test_structures_carry_the_rules_down(self):
        rules = AuditRedactor.ip_rules("mask")
        self.assertEqual(
            AuditRedactor.redact({"args": ["10.0.0.5"], "note": ("10.0.0.6",)}, rules),
            {"args": ["[REDACTED_IP]"], "note": ("[REDACTED_IP]",)},
        )


class TestPackageSurface(unittest.TestCase):
    """`common` is a plain import target, not a Hermes plugin."""

    def test_exports(self):
        package = importlib.import_module("common")
        self.assertIs(package.AuditRedactor, AuditRedactor)
        self.assertEqual(package.SALT_ENV_VAR, SALT_ENV_VAR)

    def test_it_has_no_plugin_manifest(self):
        # plugin.yaml is what makes a directory under plugins/ a Hermes plugin.
        # This one is a shared library that happens to live beside them, so the
        # loader must keep walking past it.
        here = Path(__file__).resolve().parent
        self.assertFalse((here / "plugin.yaml").exists())
        self.assertFalse((here / "plugin.py").exists())

    def test_it_declares_no_plugin_entry_point(self):
        package = importlib.import_module("common")
        for attribute in ("register", "plugin", "Plugin", "setup"):
            self.assertFalse(hasattr(package, attribute), attribute)


if __name__ == "__main__":
    unittest.main()
