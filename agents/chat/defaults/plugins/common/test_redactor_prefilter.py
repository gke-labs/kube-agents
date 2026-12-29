"""Soundness tests for AuditRedactor ASCII literal pre-checks and five-stem scan."""

import json
import random
import re
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import common.redactor as redactor_module  # noqa: E402
import common.test_redactor as _test_redactor  # noqa: E402
from common.redactor import AuditRedactor  # noqa: E402


class TestAsciiLiteralPrefilterSoundness(unittest.TestCase):
    """The literal pre-checks and ASCII five-stem scan never drop a match."""

    EXPECTED_CREDENTIAL_WORDS = frozenset({
        "password",
        "passwd",
        "secret",
        "token",
        "apikey",
        "api_key",
        "api-key",
        "accesstoken",
        "access_token",
        "access-token",
        "accesskey",
        "access_key",
        "access-key",
        "secret_key",
        "secret-key",
        "clientsecret",
        "client_secret",
        "client-secret",
    })
    FIXTURE = Path(__file__).resolve().parents[5] / "tests" / "conformance" / "fixtures" / "credential-shapes.json"

    @staticmethod
    def _reference_redact_text(text):
        """Reproduce the pre-change redact_text baseline without the new pre-checks.

        Retains the pre-existing `\\`, `name`/`value`, `data:`/`stringData:`,
        and `_mask_jwts` fast paths so differential tests match pre-change
        behavior verbatim.
        """
        if "\\" in text:
            def redact_string(match):
                literal = AuditRedactor.URL_PASSWORD_PATTERN.sub(
                    AuditRedactor._mask_url_password, match.group(0)
                )
                if not any(esc in literal for esc in AuditRedactor.JSON_NESTED_ESCAPES):
                    return literal
                try:
                    decoded = json.loads(literal)
                except ValueError:
                    return literal
                if not isinstance(decoded, str):
                    return literal
                redacted = TestAsciiLiteralPrefilterSoundness._reference_redact_text(decoded)
                return literal if redacted == decoded else json.dumps(redacted, ensure_ascii=False)

            text = AuditRedactor.JSON_STRING_PATTERN.sub(redact_string, text)
        text = re.compile(
            AuditRedactor.PRIVATE_KEY_PATTERN.pattern, AuditRedactor.PRIVATE_KEY_PATTERN.flags
        ).sub(redactor_module.REDACTED_PRIVATE_KEY_MARKER, text)
        pieces = []
        last = pos = 0
        while True:
            head = AuditRedactor.WRAPPED_TOKEN_HEAD_PATTERN.search(text, pos)
            if head is None:
                break
            span = AuditRedactor._wrapped_token_span(text, head)
            if span is None:
                pos = max(head.end(), head.start() + 1)
                continue
            pieces.extend((text[last : span[0]], redactor_module.REDACTED_SECRET_MARKER))
            last = pos = span[1]
        if pieces:
            pieces.append(text[last:])
            text = "".join(pieces)
        text = TestAsciiLiteralPrefilterSoundness._reference_data_blocks(text)
        if AuditRedactor.JSON_CREDENTIAL_KIND_PATTERN.search(text):
            def blank(match):
                body = AuditRedactor.JSON_STRING_MEMBER_PATTERN.sub(
                    lambda member: f'{member.group(1)}"{redactor_module.REDACTED_SECRET_MARKER}"',
                    match.group(2),
                )
                return f"{match.group(1)}{body}{match.group(3)}"

            text = AuditRedactor.JSON_DATA_OBJECT_PATTERN.sub(blank, text)
        if "name" in text and "value" in text:
            text = AuditRedactor.ENV_BLOCK_PATTERN.sub(AuditRedactor._mask_env_block, text)
            for pattern in AuditRedactor.ENV_PAIR_YAML_PATTERNS:
                text = pattern.sub(AuditRedactor._mask_env_value_yaml, text)
            for pattern in AuditRedactor.ENV_PAIR_JSON_PATTERNS:
                text = pattern.sub(AuditRedactor._mask_env_value_json, text)
        text = AuditRedactor.CREDENTIAL_BLOCK_SCALAR_PATTERN.sub(
            AuditRedactor._mask_credential_block, text
        )
        text = AuditRedactor.URL_PASSWORD_PATTERN.sub(AuditRedactor._mask_url_password, text)
        marker = redactor_module.REDACTED_SECRET_MARKER
        text = AuditRedactor.GCP_API_KEY_PATTERN.sub(marker, text)
        with (
            unittest.mock.patch.object(AuditRedactor, "GLUED_PATTERN_PREFIXES", {}),
            unittest.mock.patch.object(
                AuditRedactor, "_has_prefixed_sk_prefix", staticmethod(lambda _t: True)
            ),
            unittest.mock.patch.object(
                AuditRedactor,
                "_has_glued_key",
                classmethod(
                    lambda cls, t: any(
                        cls.GLUED_KEY_SIGN_PATTERN.match(
                            t, cls.GLUED_KEY_TAIL_PATTERN.match(t, found.end()).end()
                        )
                        for found in cls._glued_token_matches(t)
                    )
                ),
            ),
            unittest.mock.patch.object(
                AuditRedactor,
                "_redact_kv_pairs",
                classmethod(lambda _cls, t: _test_redactor.TestLinearSecretKv._reference(t)),
            ),
        ):
            text = AuditRedactor._redact_glued_kv_pairs(text)
        text = AuditRedactor.GCP_OAUTH_TOKEN_PATTERN.sub(marker, text)
        text = AuditRedactor.BEARER_TOKEN_PATTERN.sub(rf"\1 {marker}", text)
        text = AuditRedactor.GITHUB_TOKEN_PATTERN.sub(marker, text)
        text = AuditRedactor.GITHUB_PAT_PATTERN.sub(marker, text)
        text = AuditRedactor.SLACK_TOKEN_PATTERN.sub(marker, text)
        text = AuditRedactor._mask_jwts(text)
        text = AuditRedactor.PREFIXED_SK_TOKEN_PATTERN.sub(marker, text)
        text = AuditRedactor.OPENAI_TOKEN_PATTERN.sub(marker, text)
        text = AuditRedactor.AWS_ACCESS_KEY_ID_PATTERN.sub(marker, text)
        text = _test_redactor.TestLinearSecretKv._reference(text)
        text = AuditRedactor.EMAIL_PATTERN.sub(redactor_module.EMAIL_MARKER, text)
        return text

    @staticmethod
    def _reference_data_blocks(text):
        if "data:" not in text and "stringData:" not in text:
            return text
        with unittest.mock.patch.object(AuditRedactor, "_has_data_block_opener", classmethod(lambda _cls, _t: True)):
            return AuditRedactor._redact_secret_blocks(text)

    def test_stem_table_and_glued_prefix_map_stay_in_step(self):
        stem_table = redactor_module.CREDENTIAL_NAME_STEM_PREFIXES
        self.assertEqual(redactor_module.CREDENTIAL_NAME_STEMS, tuple(stem for stem, _ in stem_table))
        expanded = set()
        for stem, prefixes in stem_table:
            for offset in range(1, len(stem)):
                self.assertFalse(stem.startswith(stem[offset:]), f"{stem!r} overlaps itself at {offset}")
            for prefix in prefixes:
                expanded.add(prefix + stem)
        # Prefix-free so `_find_kv_name_starts` emits each matching index once.
        for first in expanded:
            for second in expanded:
                if first != second:
                    self.assertFalse(second.startswith(first), f"{first!r} prefixes {second!r}")
        compiled = re.compile(redactor_module.CREDENTIAL_NAME_WORDS)
        for word in expanded:
            self.assertIsNotNone(compiled.fullmatch(word), word)
        for word in self.EXPECTED_CREDENTIAL_WORDS:
            self.assertIsNotNone(compiled.fullmatch(word), word)
            self.assertTrue(any(word.startswith(entry) for entry in expanded), word)
        # Guard against adding a new branch to CREDENTIAL_NAME_WORDS without updating the table.
        self.assertEqual(
            redactor_module.CREDENTIAL_NAME_WORDS,
            r"(?:password|passwd|secret|token|api[_-]?key|apikey"
            r"|access[_-]?token|access[_-]?key|secret[_-]key|client[_-]?secret)",
        )
        covered = set(AuditRedactor.GLUED_PATTERN_PREFIXES) | {AuditRedactor.PREFIXED_SK_TOKEN_PATTERN}
        self.assertEqual(covered, set(AuditRedactor.GLUED_TOKEN_PATTERNS))

    def test_find_kv_name_starts_matches_regex_on_ascii_corpus(self):
        def check(sample):
            want = [m.start() for m in AuditRedactor.SECRET_KV_NAME_START_PATTERN.finditer(sample)]
            got = AuditRedactor._find_kv_name_starts(sample.lower())
            self.assertEqual(got, want, repr(sample))

        for sample in (
            "",
            "key",
            "ikey",
            "api_key",
            "ApI-KeY",
            "client_secret_key",
            "access_token_access_key",
            "tokentoken",
            "secretName",
            "passpasswdpassword",
            "clientsecret-client-secret-client_secret",
            "accesstoken-access-token-access_token",
            "accesskey-access-key-access_key",
            "apikey-api-key-api_key",
            "secret_key-secret-key",
        ):
            check(sample)

        atoms = (
            "password", "PASSWORD", "passwd", "secret", "token", "key", "api", "access", "client",
            "_", "-", ".", " ", "=", ":", "a", "x", "0", "api_key", "Client_Secret", "AccessToken",
        )
        rng = random.Random(10101)
        for _ in range(5000):
            check("".join(rng.choice(atoms) for _ in range(rng.randint(1, 20))))

        self.assertEqual(AuditRedactor._redact_kv_pairs("no-separator token"), "no-separator token")
        self.assertEqual(AuditRedactor._redact_kv_pairs("key: plain"), "key: plain")

    def test_unicode_case_folding_inputs_stay_redacted(self):
        # All four non-ASCII code points Python's `re.IGNORECASE` folds to ASCII
        # (`İ`, `ı`, `ſ`, `K`), including length-expanding `İ` before an ASCII key.
        cases = (
            ("\u017fecret=hunter2", "hunter2"),
            ("pa\u017f\u017fword: hunter2", "hunter2"),
            ("api_\u212aey=hunter2", "hunter2"),
            ("ap\u0130_key=hunter2", "hunter2"),
            ("ap\u0131_key=hunter2", "hunter2"),
            ("cl\u0130ent_\u017fecret=hunter2", "hunter2"),
            ("acce\u017fs_token=hunter2", "hunter2"),
            ("acce\u017fs_\u212aey=hunter2", "hunter2"),
            ("\u0130\u0130 secret=hunter2", "hunter2"),
            ("Authorization: ba\u017fic " + "E" * 20, "E" * 20),
            ("Authorization: bas\u0130c " + "E" * 20, "E" * 20),
            ("Authorization: bas\u0131c " + "E" * 20, "E" * 20),
            ("-----BEGIN PR\u0130VATE \u212aEY-----\nbody-bytes\n-----END PRIVATE KEY-----", "body-bytes"),
            ("\u017fecret: >-\n  folded-line\n", "folded-line"),
            ("- name: DB_PA\u017fSWORD\n  value: hunter2\n", "hunter2"),
            ('{"name": "DB_AP\u0130_KEY", "value": "hunter2"}', "hunter2"),
            # ASCII JSON that turns non-ASCII once decoded and re-encoded with ensure_ascii=False.
            ('{"a": "token=abc\\n\\u017fecret=xyz"}', "xyz"),
            ('{"a": "token=abc\\n\\u0130"} secret=outerval', "outerval"),
        )
        for sample, needle in cases:
            with self.subTest(sample=sample):
                got = AuditRedactor.redact_text(sample)
                self.assertEqual(got, self._reference_redact_text(sample))
                self.assertNotIn(needle, got)

    def test_every_guarded_pattern_and_near_miss_matches_reference(self):
        aiza = "AIza" + "B" * 35
        ya29 = "ya29." + "C" * 30
        gh_pat = "github_pat_" + "G" * 25
        jwt = "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12
        aws_long = "AK" + "IA" + "A234567A234567AB"
        aws_sess = "AS" + "IA" + "A234567A234567AB"
        samples = [c["text"] for c in json.loads(self.FIXTURE.read_text(encoding="utf-8"))["cases"]]
        samples.extend([
            "-----BEGIN RSA PRIVATE KEY-----\nbody\n-----END RSA PRIVATE KEY-----\n",
            "-----begin private key-----\nbody\n-----end private key-----",
            aiza,
            ya29,
            gh_pat,
            jwt,
            aws_long,
            aws_sess,
            "Authorization: Bearer " + "D" * 20,
            "Authorization: Basic " + "E" * 20,
            *(prefix + "F" * 25 for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_")),
            *(f"xox{kind}-" + "H" * 15 for kind in "baprs"),
            *(f"sk-{family}-" + "Ab" * 20 for family in ("ant", "proj", "svcacct", "admin")),
            "sk-" + "J" * 25,
            "postgres://user:pass123@db.example.com:5432/app",
            "http://:pass123@example.com",
            '{"a": "https://u:p\\"x@h"}',
            '{"a": "https://u:p\\u0026x@h"}',
            '{"k": "a\\\\b"}',
            "plain\\backslash-no-quote",
            "alice@example.com",
            "sa@proj.iam.gserviceaccount.com",
            "user@nodot",
            "dot.before@nodot",
            "a@b http://no-at",
            "persistent-disk-0",
            "sk-proj-lowercase-only-" + "a" * 30,
            "ghp_" + "A" * 25 + " no-sign",
            "eyJ" + "a" * 12 + ".\n  " + "b" * 12 + "." + "c" * 12,
            "ya29." + "a" * 12 + "-\n  " + "b" * 12,
            "sk-ant-" + "Ab" * 10 + "-\n  " + "Cd" * 10,
            "AIza" + "A" * 20 + "-\n  " + "B" * 14,
            "github_pat_" + "A" * 10 + "_\n  " + "B" * 12,
            "xoxb-" + "A" * 5 + "-\n  " + "B" * 10,
            "no-newline " + "ya29." + "a" * 10 + "-",
            jwt + "token=hunter2",
            "sk-ant-" + "Ab" * 20 + "token=hunter2",
            ya29 + "secret=hunter2",
            "ghp_" + "a" * 25 + "api_key=hunter2",
            "xoxb-" + "a" * 15 + "password=hunter2",
            "sk-" + "a" * 25 + "passwd=hunter2",
            gh_pat + "client_secret=hunter2",
            *(f"{word.title()}=hunter2" for word in sorted(self.EXPECTED_CREDENTIAL_WORDS)),
            "password: |\n  line1\n",
            "password: >\n  line1\n",
            "  data:\n    foo: bar\n",
            "  stringData:\n    foo: bar\n",
            "metadata:\n  name: x\n  data :\n    foo: bar\n",
            "metadata:\n  name: x\n",
            "data: inline",
            "data: inline\nmetadata:\n  name: x\n",
            '{"kind": "Secret", "data": {"k": "v"}}',
            '{"kind": "ConfigMap", "data": {"k": "v"}}',
            "- name: DB_PASSWORD\n  value: hunter2\n",
            "- value: hunter2\n  name: API_KEY\n",
            "- name: API_KEY\n  value: |\n    line1\n",
            '{"name": "DB_PASSWORD", "value": "hunter2"}',
            '{"value": "hunter2", "name": "DB_PASSWORD"}',
            "secretName: my-app-tls",
        ])
        for sample in samples:
            with self.subTest(sample=sample[:80]):
                self.assertEqual(AuditRedactor.redact_text(sample), self._reference_redact_text(sample))
                self.assertEqual(AuditRedactor._redact_secret_blocks(sample), self._reference_data_blocks(sample))

        self.assertFalse(AuditRedactor._has_glued_key("ghp_" + "A" * 25 + " no-sign"))
        self.assertFalse(AuditRedactor._has_data_block_opener("data: " * 5000))

    def test_unknown_glued_pattern_is_not_skipped(self):
        extra = re.compile(r"ZZZ[0-9]+")
        with unittest.mock.patch.object(
            AuditRedactor, "GLUED_TOKEN_PATTERNS", AuditRedactor.GLUED_TOKEN_PATTERNS + (extra,)
        ):
            self.assertTrue(AuditRedactor._has_glued_key("ZZZ123=value"))

    def test_env_value_space_run_stays_linear_past_prefilter(self):
        # Keeps ENV_PAIR_YAML_PATTERNS linearity guarded even with the
        # credential-stem pre-check active (mirrors test_redactor.py's space-run
        # test with a credential stem in the env name).
        for text, quarter in (
            _test_redactor.wrapped("- name: DB_TOKEN\n  value: x", " ", 65536, "y\n"),
            _test_redactor.wrapped("- value: x", " ", 65536, "y\n  name: DB_TOKEN\n"),
        ):
            with self.subTest(text=text[:12]):
                with unittest.mock.patch.object(
                    AuditRedactor, "_redact_env_pairs", wraps=AuditRedactor._redact_env_pairs
                ) as spy:
                    AuditRedactor.redact_text(quarter)
                    self.assertGreaterEqual(spy.call_count, 1)
                self.assertTrue(
                    _test_redactor.scales_linearly(AuditRedactor.redact_text, text, quarter=quarter),
                    "not linear",
                )

    def test_email_local_part_run_stays_linear_past_prefilter(self):
        # Keeps EMAIL_RUN_START_PATTERN linearity guarded past the `@`/`.`
        # pre-check by trailing an email address after the long local-part run.
        text, quarter = _test_redactor.wrapped("", "a", 80000, " @x.co")
        real_pattern = AuditRedactor.EMAIL_RUN_START_PATTERN
        calls = 0

        class _PatternSpy:
            def search(self, *args, **kwargs):
                nonlocal calls
                calls += 1
                return real_pattern.search(*args, **kwargs)

        with unittest.mock.patch.object(AuditRedactor, "EMAIL_RUN_START_PATTERN", _PatternSpy()):
            AuditRedactor.redact_text(quarter)
        self.assertGreaterEqual(calls, 1)
        self.assertTrue(
            _test_redactor.scales_linearly(AuditRedactor.redact_text, text, quarter=quarter),
            "not linear",
        )

    def test_kv_worst_case_inputs_stay_linear_past_prefilter(self):
        # Keeps _find_kv_name_starts / SECRET_KV_SEPARATOR_PATTERN worst-case
        # scaling guarded past the `:`/`=` pre-check by appending `: `.
        size = _test_redactor.TestLinearSecretKv.SIZE
        for unit in ("ab.cd-ef_", "eyJ-", "a" * 64 + "token "):
            copies = 4 * -(-size // (4 * len(unit)))
            text, quarter = _test_redactor.wrapped("", unit, copies, ": ")
            with self.subTest(unit=unit[:12]):
                with unittest.mock.patch.object(
                    AuditRedactor, "_find_kv_name_starts", wraps=AuditRedactor._find_kv_name_starts
                ) as spy:
                    AuditRedactor._redact_kv_pairs(quarter)
                    self.assertGreaterEqual(spy.call_count, 1)
                self.assertTrue(
                    _test_redactor.scales_linearly(
                        AuditRedactor._redact_kv_pairs, text, quarter=quarter
                    ),
                    "not linear",
                )


if __name__ == "__main__":
    unittest.main()
