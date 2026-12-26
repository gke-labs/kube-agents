"""The shared token-shape list refuses and redacts every shape its two callers rely on.

Run: python3 -m unittest test_credential_shapes   (from agents/platform/scripts)
"""

from __future__ import annotations

import inspect
import json
import math
import multiprocessing
import re
import time
import tracemalloc
import unittest

import credential_shapes as cs

TOKENS = {
    "a GitHub token": "ghp_" + "a" * 36,
    "a fine-grained GitHub token": "github_pat_11ABCDEFG0123456789abcdefGHIJ",
    "a Google API key": "AIza" + "A" * 35,
    "a Google OAuth token": "ya29.a0AfB_" + "x" * 40,
    "an AWS access key id": "AKIA" + "A" * 16,
    "a provider API key": "sk-" + "a" * 24,
    "a Slack token": "xoxb-1234567890-abcdefghijkl",
    "an authorization header value": "Bearer abc123def456ghi789jkl0",
    "a signed JWT": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop",
    "a password in a URL": "https://user:s3cretpass@example.com/repo.git",
    "private key material": "-----BEGIN RSA PRIVATE KEY-----",
}
PREFIXED_PROVIDER_KEY = "sk-ant-api03-" + "Ab1" * 12
# The secret part of the URL token: its scheme, user and host are not.
URL_PASSWORD = "s3cretpass"
# Each shape's literal lead in TOKENS: what the cut-tail pass keeps when fewer
# than CUT_BODY_MIN_CHARS characters of the body follow it.
CUT_LEADS = {
    "a GitHub token": "ghp_",
    "a fine-grained GitHub token": "github_pat_",
    "a Google API key": "AIza",
    "a Google OAuth token": "ya29.",
    "an AWS access key id": "AKIA",
    "a provider API key": "sk-",
    "a prefixed provider key": "sk-",
    "a Slack token": "xoxb-",
    "an authorization header value": "Bearer ",
    "a signed JWT": "eyJ",
}
BENIGN = (
    "auth failed with 401 and the relay retried",
    "I followed the basic troubleshooting steps and the agent hung",
    "Bearer authentication against the relay returns 401",
    "basic configuration of the installation steps",
    "Basic auth is on for the dashboard",
    "the bearer of bad news",
    "sk-short",
    "ghp_tooShort",
    "https://example.com/path:8080/x",
    "AKIAI is not a key",
)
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


class CredentialShapesTest(unittest.TestCase):
    def test_every_shape_is_found_and_named(self) -> None:
        for name, token in TOKENS.items():
            with self.subTest(name=name):
                self.assertEqual(name, cs.find_credential_shape(f"log line: {token} then 401"))

    def test_the_prefixed_provider_key_is_found(self) -> None:
        self.assertEqual("a provider API key", cs.find_credential_shape(f"auth failed for {PREFIXED_PROVIDER_KEY}"))

    def test_benign_text_is_not_a_shape(self) -> None:
        for text in BENIGN:
            with self.subTest(text=text):
                self.assertIsNone(cs.find_credential_shape(text))

    def test_the_redactor_still_masks_a_letters_only_header_value(self) -> None:
        # Over-masking a word in a log line is cheap; refusing a report for it
        # is not, so the two forms differ on purpose.
        self.assertIn(cs.REDACTED, cs.redact("Authorization: Bearer abcdefghijklmnopqrstuvwxyz"))
        self.assertIsNone(cs.find_credential_shape("Bearer abcdefghijklmnopqrstuvwxyz"))

    def test_redact_blanks_every_shape_and_keeps_the_rest(self) -> None:
        line = "relay said " + " and ".join(TOKENS.values()) + " at 12:00"
        out = cs.redact(line)
        for token in TOKENS.values():
            self.assertNotIn(token, out)
        self.assertTrue(out.startswith("relay said ") and out.endswith(" at 12:00"))
        self.assertIn(cs.REDACTED, out)


    def test_redact_counted_counts_each_replacement(self) -> None:
        line = f"a {TOKENS['a GitHub token']} b {TOKENS['a Slack token']} c"
        self.assertEqual((f"a {cs.REDACTED} b {cs.REDACTED} c", 2), cs.redact_counted(line))
        self.assertEqual(("nothing to see", 0), cs.redact_counted("nothing to see"))

    def test_a_token_cut_at_any_length_leaves_no_fragment(self) -> None:
        # What a byte cap leaves of a token at the end of a text: the whole
        # pass, then the cut-tail pass. A lead with CUT_BODY_MIN_CHARS or more
        # of its body after it goes; with fewer it is kept, so no run of
        # CUT_BODY_MIN_CHARS characters of the body survives at any length.
        for name, token in {**TOKENS, "a prefixed provider key": PREFIXED_PROVIDER_KEY}.items():
            if name == "private key material":
                continue  # an armour line, not key material
            lead = CUT_LEADS.get(name, "")
            body = URL_PASSWORD if name == "a password in a URL" else token[len(lead):]
            for kept in range(1, len(token) + 1):
                cut = "value: " + token[:kept]
                with self.subTest(name=name, kept=kept):
                    out, _ = cs.redact_tool_output_counted(cut)
                    out, _ = cs.redact_cut_tail(out)
                    tail = out[len("value: "):]
                    tail = tail[len(lead):] if tail.startswith(lead) else tail
                    survivors = [body[i:i + cs.CUT_BODY_MIN_CHARS] for i in range(len(body) - cs.CUT_BODY_MIN_CHARS + 1)
                                 if body[i:i + cs.CUT_BODY_MIN_CHARS] in tail]
                    self.assertEqual([], survivors, out)
                    self.assertTrue(out.startswith("value: "), out)

    def test_the_cut_tail_pass_keeps_a_lead_without_a_body(self) -> None:
        # A word that ends in a shape's lead, or carries one with no leading
        # boundary where its whole shape has one, is not a token cut short.
        for text in (
            "workflow uses github_actions",
            "triggered by github_",
            "the laughs_",
            "see ghs_",
            "region ASIA",
            "region=ASIA",
            "region_ASIAEAST",
            "flag sk-a",
            "id xoxb-1",
            "set mode Bearer",
        ):
            with self.subTest(text=text):
                self.assertEqual((text, 0), cs.redact_cut_tail(text))
        # A lead with enough of a body after it goes; a header's name stays.
        for text, expected in (
            ("x ghs_abcd", "x " + cs.REDACTED),
            ("key ASIAABCD", "key " + cs.REDACTED),
            ("Authorization: Bearer abcd", "Authorization: " + cs.REDACTED),
            ("authorization: map[bearer abcd", "authorization: map[" + cs.REDACTED),
            ("token bearer abc1", "token " + cs.REDACTED),
            ("db postgres://admin:hunt\\u00", "db " + cs.REDACTED),
        ):
            with self.subTest(text=text):
                self.assertEqual((expected, 1), cs.redact_cut_tail(text))

    def test_the_cut_tail_pass_leaves_a_text_that_ends_between_words(self) -> None:
        for text in ("pods listed\n", "ready 3/3 ", "sha256:3f1c9a6e\n", 'resourceVersion: "184467"\n'):
            with self.subTest(text=text):
                self.assertEqual((text, 0), cs.redact_cut_tail(text))


    def test_tool_output_matches_a_token_after_a_json_escape(self) -> None:
        # kubectl -o json writes a multi-line value with `\n` escapes, which
        # leave a word character in front of the token.
        for escape in ("\\n", "\\t", '\\"', "\\\\", "\\u0041"):
            for name, token in TOKENS.items():
                if name == "private key material":
                    continue
                text = f'{{"data": {{"notes": "rotated{escape}{token}{escape}done"}}}}'
                with self.subTest(escape=escape, name=name):
                    out, count = cs.redact_tool_output_counted(text)
                    self.assertNotIn(token, out)
                    self.assertGreaterEqual(count, 1)
                    # The escape itself is kept whole: no match opens on its
                    # letter, the URL shape's scheme included.
                    self.assertIn(f"rotated{escape}{cs.REDACTED}", out)

    def test_tool_output_matches_what_the_log_form_matches_after_any_backslash(self) -> None:
        # A token right after a backslash that is no JSON escape (`\x`, `\A`
        # in a Windows path or shell output) is matched by the plain boundary,
        # and the tool-output form keeps it as an alternative.
        for text, token in (
            ("C:\\" + TOKENS["a Slack token"] + " end", TOKENS["a Slack token"]),
            ("C:\\" + TOKENS["an AWS access key id"] + " end", TOKENS["an AWS access key id"]),
            ("dir\\" + TOKENS["a Google OAuth token"], TOKENS["a Google OAuth token"]),
            ("x\\" + PREFIXED_PROVIDER_KEY, PREFIXED_PROVIDER_KEY),
        ):
            with self.subTest(text=text[:12]):
                self.assertNotIn(token, cs.redact(text))
                self.assertNotIn(token, cs.redact_tool_output_counted(text)[0])

    def test_the_log_form_keeps_its_grammar(self) -> None:
        # The JSON-escape boundary is the tool-output form's alone.
        json_escaped = '{"v": "x\\n' + TOKENS["a Google OAuth token"] + '"}'
        self.assertIn(TOKENS["a Google OAuth token"], cs.redact(json_escaped))
        self.assertNotIn(TOKENS["a Google OAuth token"], cs.redact_tool_output_counted(json_escaped)[0])
        for name, pattern in cs.CREDENTIAL_SHAPES:
            with self.subTest(name=name):
                self.assertNotIn("\\\\[ntrbf", pattern.pattern)

    def test_a_password_url_after_a_json_escape_is_redacted(self) -> None:
        out, _ = cs.redact_tool_output_counted("x\\npostgres://app:Synth3ticPassw0rd@db")
        self.assertNotIn("Synth3ticPassw0rd", out)
        self.assertTrue(out.endswith(cs.REDACTED + "db"), out)

    def test_tool_output_redacts_a_whole_private_key_block(self) -> None:
        body = "synthetic_key_body.not-a-key"
        block = "-----BEGIN RSA PRIVATE KEY-----\n" + body + "\n-----END RSA PRIVATE KEY-----"
        self.assertEqual((f"key:\n{cs.REDACTED}\nafter", 1), cs.redact_tool_output_counted(f"key:\n{block}\nafter"))
        # One a cap cut runs to the end, its body with it.
        self.assertEqual((f"key: {cs.REDACTED}", 1), cs.redact_tool_output_counted("key: " + block[:45]))
        # The log form keeps its armour-line grammar.
        self.assertIn(body, cs.redact(block))

    def test_redacted_json_still_parses(self) -> None:
        # kubectl -o json is Go's encoder: `&`, `<`, `>` come out as \\u0026,
        # \\u003c, \\u003e. Whatever a value holds, a redaction leaves JSON
        # that parses, with no token left in it.
        def go_json(document):
            return json.dumps(document, indent=2).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")

        pem = "-----BEGIN PRIVATE KEY-----\nsynthetic_key_body.not-a-key\n-----END PRIVATE KEY-----"
        values = {**TOKENS, "private key material": pem, "a prefixed provider key": PREFIXED_PROVIDER_KEY,
                  "an unclosed private key": pem[:45]}
        for name, token in values.items():
            for before in ("", "line\n", "tab\t", 'q"', "back\\", "\u00e9"):
                text = go_json({"kind": "ConfigMap", "data": {"notes": f"{before}{token}\nnext", "k": "a&b"}})
                with self.subTest(name=name, before=before):
                    out, count = cs.redact_tool_output_counted(text)
                    self.assertGreaterEqual(count, 1)
                    document = json.loads(out)
                    self.assertNotIn(token, document["data"]["notes"])
                    self.assertTrue(document["data"]["notes"].startswith(before), document["data"]["notes"])
                    self.assertEqual("a&b", document["data"]["k"])

    def test_a_url_password_holding_json_escapes_is_redacted_in_tool_output(self) -> None:
        # Go writes `&` in a password as \\u0026; any encoder writes `"` and `\\`
        # as \\" and \\\\. The log form reads them too (#7129).
        for password in ("hunt&er2xx", 'hunt"er2xx', "hunt\\er2xx", "p<w>rd12"):
            for user in ("admin", "ad&min", "ad\\min"):
                url = f"postgres://{user}:{password}@db/x"
                text = json.dumps({"url": url}).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
                with self.subTest(password=password, user=user):
                    out, count = cs.redact_tool_output_counted(text)
                    self.assertEqual(1, count, out)
                    self.assertEqual({"url": f"{cs.REDACTED}db/x"}, json.loads(out))
                    self.assertEqual({"url": f"{cs.REDACTED}db/x"}, json.loads(cs.redact(text)))
                    self.assertEqual(cs.URL_PASSWORD_SHAPE_NAME, cs.find_credential_shape(text))

    def test_an_escaped_slash_counts_in_the_user_and_the_password(self) -> None:
        # Some encoders write `/` as `\\/`; the raw `/` would end the userinfo.
        for text in ('{"u":"https://a\\/b:pa\\/ss@h"}', '{"u":"https://ab:pa\\/ss@h"}'):
            with self.subTest(text=text):
                self.assertEqual(f'{{"u":"{cs.REDACTED}h"}}', cs.redact(text))

    def test_the_log_form_url_password_stops_where_the_chart_redactor_does(self) -> None:
        # #7101's grammar: a control escape stops a match as its whitespace
        # does, and `\\"` may sit in the password but not the user, so neither
        # runs across a line or a closing quote to a later `@`.
        for text in (
            '{"a":"https://host:8443\\nnext@y"}',
            '{"a":"https://u\\":\\"pw@h"}',
            '{"a":"https://u:p\\tw@h"}',
        ):
            with self.subTest(text=text):
                self.assertEqual(text, cs.redact(text))
        # A lone backslash that starts no JSON escape stops it too.
        self.assertEqual("https://u:p\\qw@h", cs.redact("https://u:p\\qw@h"))

    def test_a_url_after_a_json_escape_leaves_the_escape_whole(self) -> None:
        text = '{"v": "x\\nhttps://u:pw12345@h", "w": "\\u0041ftp://u:pw12345@h"}'
        out, count = cs.redact_tool_output_counted(text)
        self.assertEqual((f'{{"v": "x\\n{cs.REDACTED}h", "w": "\\u0041{cs.REDACTED}h"}}', 2), (out, count))
        self.assertEqual({"v": f"x\n{cs.REDACTED}h", "w": f"A{cs.REDACTED}h"}, json.loads(out))

    def test_tool_output_keeps_prose_around_bearer_and_basic(self) -> None:
        for text in (
            "the basic troubleshootingsteps",
            "I followed the basic troubleshooting steps and the agent hung",
            "Bearer authentication against the relay returns 401",
            "basic configuration of the installationsteps",
            "the bearer of badnewsforeveryone",
            "Basic auth is on for the dashboard",
            "it failed the basic troubleshooting.",
            "Basic authentication. Bearer authorization.",
        ):
            with self.subTest(text=text):
                self.assertEqual((text, 0), cs.redact_tool_output_counted(text))
                # The log form keeps its any-twelve-letters grammar.
                if "steps" in text:
                    self.assertIn(cs.REDACTED, cs.redact(text))

    def test_tool_output_redacts_a_header_value_in_its_context(self) -> None:
        for text, expected in (
            ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "Authorization: " + cs.REDACTED),
            ("AUTHORIZATION=basic abcdefghijklmnop", "AUTHORIZATION=" + cs.REDACTED),
            ("curl -H 'authorization: bearer abcdefghijklmnop'", "curl -H 'authorization: " + cs.REDACTED + "'"),
            ("curl -H 'Bearer abcdefghijklmnop' url", "curl -H '" + cs.REDACTED + "' url"),
            ('{\"Authorization\": \"Bearer abcdefghijklmnop\"}', '{\"Authorization\": \"' + cs.REDACTED + '\"}'),
            ("token was Bearer abc123def456ghi789", "token was " + cs.REDACTED),
            ("sent Basic dXNlcjpwYXNzd29yZA==", "sent " + cs.REDACTED),
            ("token bearer abc123def456ghi789", "token " + cs.REDACTED),
            ("sent basic dXNlcjpwYXNzd29yZA==", "sent " + cs.REDACTED),
            ("authorization: map[bearer abcdefghijklmnop]", "authorization: map[" + cs.REDACTED + "]"),
            ("Header: map[Authorization:[Bearer abcdefghijklmnop]]", "Header: map[Authorization:[" + cs.REDACTED + "]]"),
            ('{"Authorization": ["Bearer abcdefghijklmnop"]}', '{"Authorization": ["' + cs.REDACTED + '"]}'),
        ):
            with self.subTest(text=text):
                self.assertEqual((expected, 1), cs.redact_tool_output_counted(text))

    def test_a_private_key_runs_armour_to_armour_across_json_strings(self) -> None:
        lines = ["-----BEGIN PRIVATE KEY-----", "MIIEsyntheticFixtureBodyOne", "MIIEsyntheticFixtureBodyTwo",
                 "-----END PRIVATE KEY-----"]
        for label, text in (
            ("split across array elements", json.dumps({"key": lines, "after": "kept"})),
            ("one string with escapes", json.dumps({"key": "\n".join(lines) + "\n", "after": "kept"})),
            ("unclosed, value ends", json.dumps({"key": "\n".join(lines[:2]), "after": "kept"})),
        ):
            with self.subTest(label=label):
                out, count = cs.redact_tool_output_counted(text)
                self.assertEqual(1, count, out)
                for body in ("MIIEsyntheticFixtureBodyOne", "MIIEsyntheticFixtureBodyTwo"):
                    self.assertNotIn(body, out)
                self.assertEqual("kept", json.loads(out)["after"])
        # Cut by the output cap inside the string: no END line and no closing quote.
        cut = '{"key": "' + "\\n".join(lines[:3])[:70]
        out, count = cs.redact_tool_output_counted(cut)
        self.assertEqual(('{"key": "' + cs.REDACTED, 1), (out, count))

    def test_many_unclosed_begin_lines_are_redacted_in_linear_time(self) -> None:
        # A BEGIN with no END near it is looked up, not scanned for: 4 MiB of
        # unclosed armour lines near the output cap takes one pass.
        # Each on a line of its own, and each in a JSON string of its own (a
        # block that stops at its closing quote, so every BEGIN is a lookup).
        for line in ("-----BEGIN PRIVATE KEY-----\n", '"-----BEGIN PRIVATE KEY-----", '):
            # A multiple of four lines, so the text is four copies of its quarter.
            text = line * (4 * 1024 * 1024 // len(line) // 4 * 4)
            with self.subTest(line=line):
                # Linear in the text, timed against its quarter in CPU time
                # (#10564): the scan-per-BEGIN form ran past a minute.
                self.assertTrue(
                    scales_linearly(lambda t: cs.PRIVATE_KEY_BLOCK.subn(cs.REDACTED, t), text), "not linear"
                )
                out, count = cs.PRIVATE_KEY_BLOCK.subn(cs.REDACTED, text)
                self.assertGreaterEqual(count, 1)
                self.assertIsNone(cs.PRIVATE_KEY_BEGIN.search(out), "a whole armour line was left")
                # Memory: the output and its pieces, not a list per END line or run.
                tracemalloc.start()
                try:
                    cs.PRIVATE_KEY_BLOCK.subn(cs.REDACTED, text)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 4 * len(text))

    def test_a_begin_line_with_no_end_near_it_takes_the_span_and_no_more(self) -> None:
        # Fail closed: the 16 KiB after the BEGIN line go, an END 100 KB away
        # does not pull the output between it in, and the rest is kept.
        begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
        unrelated = "".join(f"pod/web-{n:05d} Running\n" for n in range(5000))
        text = "log:\n" + begin + "\nMIIEsyntheticFixtureBodyOne\n" + unrelated + end + "\ndone\n"
        out, count = cs.redact_tool_output_counted(text)
        self.assertEqual(1, count)
        self.assertNotIn("MIIEsyntheticFixtureBodyOne", out)
        kept_from = len("log:\n") + cs.PRIVATE_KEY_MAX_SPAN_CHARS
        self.assertEqual("log:\n" + cs.REDACTED + text[kept_from:], out)

    def test_a_stray_begin_line_does_not_shorten_the_real_key_after_it(self) -> None:
        # A stray header, ~12 KiB of filler, then a whole key whose body runs
        # past 16 KiB from the stray header: the stray block is extended by the
        # real key's, so nothing of the body survives.
        body_lines = [f"MIIEsyntheticStrayKeyBody{n:04d}" for n in range(300)]
        text = ("x -----BEGIN PRIVATE KEY-----\n" + "filler line\n" * 1000
                + "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(body_lines)
                + "\n-----END RSA PRIVATE KEY-----\nafter\n")
        self.assertGreater(text.index("-----END RSA"), cs.PRIVATE_KEY_MAX_SPAN_CHARS)
        out, count = cs.redact_tool_output_counted(text)
        self.assertEqual(("x " + cs.REDACTED + "\nafter\n", 1), (out, count))
        body = "".join(body_lines)
        survivors = [body[i:i + 8] for i in range(len(body) - 7) if body[i:i + 8] in out]
        self.assertEqual([], survivors)

    def test_a_line_that_is_not_key_material_inside_a_key_is_redacted(self) -> None:
        begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
        for text in (
            f"{begin}\nMIIEsyntheticFixtureBodyOne\nnot base64 (see {{runbook}})!\nMIIEtwo\n{end}\nafter",
            json.dumps({"key": [begin, "MIIEsyntheticFixtureBodyOne", "note: {x}!", end], "after": "kept"}),
        ):
            with self.subTest(text=text[:40]):
                out, count = cs.redact_tool_output_counted(text)
                self.assertEqual(1, count, out)
                for body in ("MIIEsyntheticFixtureBodyOne", "runbook", "note: {x}!"):
                    self.assertNotIn(body, out)
                self.assertTrue(out.endswith("after") or json.loads(out)["after"] == "kept", out)

    def test_a_key_the_cap_cut_goes_from_its_begin_line_to_the_cut(self) -> None:
        # However far the cut is from the BEGIN line, past the span included.
        text = "data: -----BEGIN PRIVATE KEY-----\n" + "MIIEsyntheticFixtureBody\n" * 1000
        self.assertEqual(("data: " + cs.REDACTED, 1), cs.redact_cut_private_key(text))
        closed = "a -----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----\nb"
        self.assertEqual((closed, 0), cs.redact_cut_private_key(closed))
        self.assertEqual(("pods listed\n", 0), cs.redact_cut_private_key("pods listed\n"))

    def test_the_log_form_is_unchanged_by_the_tool_output_form(self) -> None:
        self.assertEqual(len(cs.CREDENTIAL_SHAPES), len(cs.TOOL_OUTPUT_SHAPES))
        self.assertEqual("x\\nya29." + "a" * 30, cs.redact("x\\nya29." + "a" * 30))



# A synthetic Slack-shaped value split after one of its hyphens, as a tool
# wraps a long line. Not a real token.
WRAPPED_HEAD = "xoxb-SYNTHETIC-WRAPPED-"
WRAPPED_REST = "00-NOT-A-TOKEN"
# Synthetic values, each wrapped before its shape's minimum length.
SHORT_WRAPPED_TOKENS = (
    ("AIzaSyNOTAKEY0123456789-", "abcdefghijklmnop"),
    ("ya29.SYNTHETIC-", "NOTATOKEN0123456789"),
    ("github_pat_SYNTHETIC_", "NOTATOKEN0123456789"),
    ("xoxb-SYN-", "NOTATOKEN0"),
    ("eyJhbGciOiJIUzI1.eyJzdWIiOiIx.SflKxw-", "NOTATOKEN0"),
    ("sk-proj-SYNTHETICxNOTxA-", "KEYxABCDEFGHIJKLMNOP"),
    ("sk-ant-SYNTHETIC_", "NOTxAxKEYxABCDEFGHIJKLMNOP"),
)
# Wrapped tokens glued by a joiner to an earlier prefix that starts a head
# and fails its own shape, and what's left of each.
GLUED_WRAPPED_TOKENS = (
    ("eyJAAAA.eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxw-", "RJSMeKKF2Q", "eyJAAAA."),
    ("AIza-xoxb-SYN-", "NOTATOKEN0", "AIza-"),
    # A prefix whose own alphabet stops inside the token (no `.` after AIza,
    # sk- or xox).
    ("AIza-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxw-", "RJSMeKKF2Q", "AIza-"),
    ("sk-proj-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxw-", "RJSMeKKF2Q", "sk-proj-"),
    ("xoxb-ya29.SYN-", "NOTATOKEN0123456789", "xoxb-"),
)


class WrappedTokenTest(unittest.TestCase):
    """#8296: a token a tool wrapped past a line break goes whole, under #8092's rule."""

    def assert_whole(self, text: str, expected: str) -> None:
        out, count = cs.redact_tool_output_counted(text)
        self.assertEqual(expected, out)
        self.assertGreaterEqual(count, 1)
        self.assertNotIn(WRAPPED_REST, out)

    def test_a_rest_alone_on_its_line_goes_with_the_head(self) -> None:
        self.assert_whole(
            f"slack-bot-token = {WRAPPED_HEAD}\n{WRAPPED_REST}\nchannel = #alerts\n",
            f"slack-bot-token = {cs.REDACTED}\nchannel = #alerts\n",
        )

    def test_the_rest_may_be_indented_and_end_the_text(self) -> None:
        self.assert_whole(f"v: {WRAPPED_HEAD}\r\n    {WRAPPED_REST}", f"v: {cs.REDACTED}")

    def test_trailing_spaces_before_the_line_end_are_still_its_end(self) -> None:
        self.assert_whole(f"v: {WRAPPED_HEAD}\n{WRAPPED_REST} \t\nnext", f"v: {cs.REDACTED} \t\nnext")

    def test_the_rest_may_be_followed_by_closing_brackets(self) -> None:
        for close in (")", "]", "}", ">", ")]", "] ", "),"):
            with self.subTest(close=close):
                self.assert_whole(f"({WRAPPED_HEAD}\n{WRAPPED_REST}{close}\n", f"({cs.REDACTED}{close}\n")

    def test_the_next_line_is_kept_when_it_is_not_the_rest(self) -> None:
        # The head goes by the single-line shape; the line after it is the
        # output's own: a key and its separator, a bracket then a separator,
        # a quoted value, a sentence, a URL, a command.
        for line in (
            "client_secret = other",
            "password]: other",
            "token) = other",
            "token)]: other",
            'name": "x"',
            "next line of the log",
            "example.com/path",
            "kubectl get pods",
            f"{WRAPPED_REST}\"",
            f"{WRAPPED_REST}`",
            f"{WRAPPED_REST}, then",
        ):
            with self.subTest(line=line):
                out, _ = cs.redact_tool_output_counted(f"v: {WRAPPED_HEAD}\n{line}\n")
                self.assertEqual(f"v: {cs.REDACTED}\n{line}\n", out)

    def test_a_head_ending_in_a_letter_or_digit_keeps_the_next_line(self) -> None:
        token = "xoxb-SYNTHETIC-WHOLE-VALUE0"
        self.assertEqual(
            (f"{cs.REDACTED}\nready\n", 1), cs.redact_tool_output_counted(f"{token}\nready\n")
        )

    def test_a_refused_run_may_start_the_next_wrapped_token(self) -> None:
        # The first token ends in a digit, so it isn't wrapped; the run after
        # it is the next token, which is.
        text = f"xoxb-SYNTHETIC-WHOLE-VALUE0\n{WRAPPED_HEAD}\n{WRAPPED_REST}\n"
        self.assertEqual((f"{cs.REDACTED}\n{cs.REDACTED}\n", 2), cs.redact_tool_output_counted(text))

    def test_every_shape_whose_alphabet_holds_a_joiner_takes_part(self) -> None:
        for head, rest in SHORT_WRAPPED_TOKENS:
            with self.subTest(head=head):
                self.assertEqual((f"v: {cs.REDACTED}\n", 1), cs.redact_tool_output_counted(f"v: {head}\n{rest}\n"))

    def test_a_token_glued_after_a_prefix_that_fails_its_shape_goes(self) -> None:
        # The prefix starts the head and fails; the token inside the head is
        # still read as wrapped, from where it starts.
        for head, rest, kept in GLUED_WRAPPED_TOKENS:
            with self.subTest(head=head):
                self.assertEqual(
                    (f"v: {kept}{cs.REDACTED}\n", 1), cs.redact_tool_output_counted(f"v: {head}\n{rest}\n")
                )

    def test_a_whole_token_before_a_glued_wrapped_one_goes_too(self) -> None:
        # Another shape after the whole key, and the same shape again: the
        # search goes on past a match that ends before the break.
        key = "AIza" + "SyNOTAKEY" * 3 + "01234567"
        for glued, rest in (("xoxb-SYN-", "NOTATOKEN0"), ("AIzaSyNOTAKEY0123456789-", "abcdefghijklmnop")):
            with self.subTest(glued=glued):
                out, count = cs.redact_tool_output_counted(f"v: {key}-{glued}\n{rest}\n")
                self.assertEqual((f"v: {cs.REDACTED}-{cs.REDACTED}\n", 2), (out, count))

    def test_a_token_whole_on_its_line_keeps_the_next_line(self) -> None:
        key = "AIza" + "SyNOTAKEY" * 3 + "0123456-"
        self.assertEqual((f"{cs.REDACTED}\nREST1234\n", 1), cs.redact_tool_output_counted(f"{key}\nREST1234\n"))

    def test_a_prefix_with_a_word_after_it_is_not_a_token(self) -> None:
        for text in ("Use ya29.\nThanks\n", "the xoxb-\nprefix\n", "eyJ-\nnot\n"):
            with self.subTest(text=text):
                self.assertEqual((text, 0), cs.redact_tool_output_counted(text))

    def test_brackets_then_blanks_then_another_bracket_still_end_the_rest(self) -> None:
        # As the answer scrubber reads it: brackets, then blanks, then
        # anything but `:` or `=`.
        self.assertEqual(
            (f"f({cs.REDACTED}) )\n", 1), cs.redact_tool_output_counted(f"f({WRAPPED_HEAD}\n{WRAPPED_REST}) )\n")
        )

    def test_many_heads_with_no_wrap_are_read_in_linear_time(self) -> None:
        # Heads with no line break after them, one after another: a pattern
        # that required the break after the head backtracked through the rest
        # of the text from each one (several seconds at a tenth of this size).
        # And heads glued into one run that wraps at its end: every start in
        # the run is searched, from where the last match ended.
        for text, quarter in (
            wrapped("", "xoxb-", 800_000),
            wrapped("", "xoxb-AAAAAAAAAAAA-\nB ", 200_000),
            wrapped("", "eyJA.", 800_000, "-\nNOTATOKEN0\n"),
            wrapped("", "AIza-", 800_000, "\nNOTATOKEN0\n"),
        ):
            with self.subTest(text=text[:24]):
                self.assertTrue(scales_linearly(cs.redact_wrapped_tokens, text, quarter=quarter), "not linear")

    def test_a_token_wrapped_across_more_lines_goes_whole(self) -> None:
        # Each line but the last ends in a joiner and is one run alone on its
        # line; there is no cap on the number of lines.
        for text, expected in (
            (f"v: {WRAPPED_HEAD}\nTHREE-\n{WRAPPED_REST}\nchannel = #alerts\n", f"v: {cs.REDACTED}\nchannel = #alerts\n"),
            (f"v: {WRAPPED_HEAD}\nA-\nB_\nC.\nD-\nEND0\nnext\n", f"v: {cs.REDACTED}\nnext\n"),
            (f"v: {WRAPPED_HEAD}\r\n  MID-  \r\n    {WRAPPED_REST}\r\n", f"v: {cs.REDACTED}\r\n"),
            (f"v: {WRAPPED_HEAD}\nMID-\n{WRAPPED_REST})\n", f"v: {cs.REDACTED})\n"),
            (f"v: {WRAPPED_HEAD}\nMID-\n{WRAPPED_REST}", f"v: {cs.REDACTED}"),
            # A tab, alone or after spaces, before a later line break.
            (f"v: {WRAPPED_HEAD}\nMID-\t\n{WRAPPED_REST}\nnext\n", f"v: {cs.REDACTED}\nnext\n"),
            (f"v: {WRAPPED_HEAD}\nMID- \t\nTWO_\t\n{WRAPPED_REST}\nnext\n", f"v: {cs.REDACTED}\nnext\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual((expected, 1), cs.redact_tool_output_counted(text))

    def test_blanks_after_a_wrapped_tokens_first_line_are_its_lines_end(self) -> None:
        # Spaces or tabs between the first line's joiner and its break are
        # read as the later lines' are (#9003).
        for blanks in (" ", "\t", " \t "):
            with self.subTest(blanks=repr(blanks)):
                text = f"v: {WRAPPED_HEAD}{blanks}\nMID-\n{WRAPPED_REST}\nnext\n"
                self.assertEqual((f"v: {cs.REDACTED}\nnext\n", 1), cs.redact_tool_output_counted(text))
        # Blanks don't make a wrap of what isn't one: a head ending in a letter
        # or digit, or a next line that holds more than one run.
        for text, kept in (
            (f"v: {WRAPPED_HEAD}TAIL0 \nNEXT0\n", "\nNEXT0\n"),
            (f"v: {WRAPPED_HEAD} \nnext line of the log\n", "\nnext line of the log\n"),
        ):
            with self.subTest(text=text):
                out, _ = cs.redact_tool_output_counted(text)
                self.assertTrue(out.endswith(kept), out)

    def test_a_wrapped_token_stops_at_a_line_that_is_not_one_run_alone(self) -> None:
        # The line after the last run taken is the output's own: a key and its
        # separator, a sentence, a quoted value, a run after a bracket on the
        # line before, or any line after a run ending in a letter or digit.
        for text, expected in (
            (f"v: {WRAPPED_HEAD}\nMID-\nclient_secret = other\n", f"v: {cs.REDACTED}\nclient_secret = other\n"),
            (f"v: {WRAPPED_HEAD}\nMID-\nnext line of the log\n", f"v: {cs.REDACTED}\nnext line of the log\n"),
            (f"v: {WRAPPED_HEAD}\nMID-\n{WRAPPED_REST}\"\n", f"v: {cs.REDACTED}\n{WRAPPED_REST}\"\n"),
            (f"v: ({WRAPPED_HEAD}\nMID-)\nNEXT0\n", f"v: ({cs.REDACTED})\nNEXT0\n"),
            (f"v: {WRAPPED_HEAD}\nMID-\nRUN) = other\n", f"v: {cs.REDACTED}\nRUN) = other\n"),
            (f"v: {WRAPPED_HEAD}\nMID-\nRUN]: other\n", f"v: {cs.REDACTED}\nRUN]: other\n"),
            (f"v: {WRAPPED_HEAD}\nMID0\nNEXT0\n", f"v: {cs.REDACTED}\nNEXT0\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual((expected, 1), cs.redact_tool_output_counted(text))

    def test_lone_words_ending_in_a_joiner_after_a_wrapped_token_go_with_it(self) -> None:
        # The documented cost of no cap: a line holding one word that ends in
        # a joiner reads as more of the token, and so does the lone run after
        # it. It fails closed: text is redacted, nothing leaks.
        text = f"v: {WRAPPED_HEAD}\n{WRAPPED_REST}-\npre-\nThanks\nnext line\n"
        self.assertEqual((f"v: {cs.REDACTED}\nnext line\n", 1), cs.redact_tool_output_counted(text))

    def test_a_token_wrapped_across_many_lines_is_read_in_linear_time(self) -> None:
        # Each line taken is consumed once; a chain rebuilt or rescanned per
        # line is quadratic here.
        block = f"v: {WRAPPED_HEAD}\n" + "AAAA-\n" * 1_000 + "END0\n"
        for text, quarter in (
            wrapped(f"v: {WRAPPED_HEAD}\n", "AAAA-\n", 400_000, "END0\n"),
            (block * 400, block * 100),
        ):
            with self.subTest(text=text[:24], size=len(text)):
                self.assertTrue(scales_linearly(cs.redact_wrapped_tokens, text, quarter=quarter), "not linear")
                out, count = cs.redact_wrapped_tokens(text)
                self.assertNotIn("AAAA", out)
                self.assertEqual(text.count("v: "), count)

    def test_a_wrapped_token_inside_a_cut_head_goes_whole(self) -> None:
        import credential_proxy

        text = f"v: {WRAPPED_HEAD}\n{WRAPPED_REST}\nmore output"
        out, _ = credential_proxy.redact_tool_output(text, cut_at=len(text))
        self.assertNotIn(WRAPPED_REST, out)

    def test_a_cut_inside_the_rest_leaves_no_fragment(self) -> None:
        import credential_proxy

        text = f"v: {WRAPPED_HEAD}\n{WRAPPED_REST}"
        start = text.index(WRAPPED_REST)
        for cut in range(start + 1, len(text) + 1):
            with self.subTest(cut=cut):
                out, _ = credential_proxy.redact_tool_output(text[:cut], cut_at=cut)
                self.assertNotIn("SYNTHETIC", out)
                self.assertNotIn(text[start:cut], out.replace(cs.REDACTED, ""))

    def test_a_cut_anywhere_in_a_token_wrapped_across_three_lines_leaves_no_fragment(self) -> None:
        import credential_proxy

        # With and without blanks after the first line's joiner (#9003).
        for blanks in ("", " \t"):
            text = f"v: {WRAPPED_HEAD}{blanks}\nMID-\n{WRAPPED_REST}"
            for cut in range(text.index("\n"), len(text) + 1):
                with self.subTest(blanks=repr(blanks), cut=cut):
                    out, _ = credential_proxy.redact_tool_output(text[:cut] + "\n[cut]", cut_at=cut)
                    kept = out.replace(cs.REDACTED, "").replace("[cut]", "").replace("\n", "")
                    self.assertEqual("v: ", kept.replace(blanks, "") if blanks else kept)

    def test_a_cut_inside_a_short_heads_rest_leaves_no_fragment(self) -> None:
        # Each head is short of its shape's minimum on its own line, so only
        # the line after it makes it a token; a cut anywhere from the line
        # break to the end of that line takes the head and what was kept.
        import credential_proxy

        for head, rest in SHORT_WRAPPED_TOKENS:
            text = f"v: {head}\n{rest}"
            brk = text.index("\n")
            for cut in range(brk, len(text) + 1):
                with self.subTest(head=head, cut=cut):
                    out, _ = credential_proxy.redact_tool_output(text[:cut] + "\n[cut]", cut_at=cut)
                    self.assertEqual(f"v: {cs.REDACTED}\n[cut]", out)

    def test_a_cut_wrapped_head_needs_the_cut_body_minimum(self) -> None:
        # As for a single-line cut: a lead with fewer than CUT_BODY_MIN_CHARS
        # characters after it, here across the break, is not enough of a token.
        # And a bare `\r` is no line break, as for the uncut pass.
        for text in ("v: xoxb-\nab", "v: ya29.a\nb", "v: ya29.SYN-\rNOT"):
            with self.subTest(text=text):
                self.assertEqual((text, 0), cs.redact_cut_tail(text))
        for text in ("v: xoxb-\nabcd", "v: xoxb-SYN-\r", "v: xoxb-SYN-\r\n  NOT"):
            with self.subTest(text=text):
                self.assertEqual((f"v: {cs.REDACTED}", 1), cs.redact_cut_tail(text))

    def test_blanks_after_a_cut_wrapped_heads_joiner_are_its_lines_end(self) -> None:
        # As the uncut pass reads them (#9003): spaces or tabs between the
        # joiner and the break, before a cut inside the next line or right
        # after a `\r`, leave the token a wrapped one.
        for text in ("v: xoxb-SYN- \nNOT", "v: xoxb-SYN-\t\nNOT", "v: xoxb-SYN- \t \r\n  NOT", "v: xoxb-SYN- \r"):
            with self.subTest(text=text):
                self.assertEqual((f"v: {cs.REDACTED}", 1), cs.redact_cut_tail(text))
        # Blanks after a head ending in a letter or digit are no wrap.
        self.assertEqual(("v: xoxb-SYN0 \nNOT", 0), cs.redact_cut_tail("v: xoxb-SYN0 \nNOT"))

    def test_a_cut_wrapped_tail_goes_from_the_earliest_lead(self) -> None:
        # Failing closed: a glued prefix the uncut pass keeps goes with a cut
        # token, from the earliest lead whose alphabet runs to the break.
        self.assertEqual((f"v: {cs.REDACTED}", 1), cs.redact_cut_tail("v: AIza-xoxb-SYN-\nNOT"))

    def test_a_cut_wrapped_tail_is_read_in_linear_time(self) -> None:
        for text, quarter in (
            wrapped("", "eyJ", 1_000_000, "-\nAB"),
            wrapped("", "xoxb-", 600_000, "\nAB"),
            wrapped("", "a", 3_000_000, "-\nAB"),
            wrapped("v: xoxb-SYN-", " ", 3_000_000, "\nAB"),
        ):
            with self.subTest(text=text[:16]):
                self.assertTrue(scales_linearly(cs.redact_cut_tail, text, quarter=quarter), "not linear")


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


def scales_linearly(call, text, *args, quarter=None, deadline=30.0, max_ratio=8.0, repetitions=3, clock=time.thread_time):
    """Whether `call(*args, text)` takes time linear in `text`: the full text against a
    quarter of it, in the same process, each timed best of `repetitions`.

    A ratio, not a bound in seconds, so a slower runner slows both runs alike
    and the answer stays the same (#9809). The two sizes are timed in turn,
    not in two blocks. Linear is about 4 and quadratic about 16; `max_ratio` sits between them. A call that doesn't
    finish within `deadline` fails first, in a child process
    (`finishes_within`), so a quadratic regression on the full text fails by
    name rather than running on.

    It times with `time.thread_time`, the calling thread's CPU time, not the
    wall clock: a thread preempted by a busy neighbour on a shared runner
    accrues none while it waits, so a burst of load that lands on one timing
    and not the other doesn't skew the ratio (#10582). The work it guards, a
    regex's backtracking in CPython's engine, runs in this thread and counts
    in full, so a super-linear pattern still reads about 16.

    The quarter must be the same text, shorter. By default `text` must be
    four copies of its quarter, a run of one repeated unit. A text that wraps
    a run in a fixed head or tail passes `quarter` itself: the same head and
    tail around a quarter of the run.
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


# Text that takes many starts of the JWT shape, near the broker's 4 MiB output
# cap: a run of prefixes with no `.`, prefixes each with a short first segment
# and a `.`, prefixes glued to a letter (whose boundary fails), and a JSON
# escape before each prefix.
JWT_ADVERSARIAL_RUNS = (
    "eyJ-" * (1024 * 1024),
    "eyJAAAA." * (512 * 1024),
    "xeyJ" * (1024 * 1024),
    "\\neyJ-" * (640 * 1024),
)
# Short texts whose JWT matches, compared with the plain pattern's.
JWT_LAYOUTS = (
    "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
    "eyJ-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
    "x-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
    "xeyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
    "xeyJ-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
    "eyJAAAA.eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
    '{"token":"\\neyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q"}',
    "eyJhbGciOiJIUzI1.eyJzdWIi.SflKxwRJSMeKKF2Q",
    "eyJ-" * 50 + ".eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
)


class LinearJwtShapeTest(unittest.TestCase):
    """#8322: the JWT shape is searched in time linear in the text, with the plain pattern's matches."""

    def shapes(self):
        log = dict(cs.CREDENTIAL_SHAPES)["a signed JWT"]
        tool = next(shape for shape in cs.TOOL_OUTPUT_SHAPES if isinstance(shape, cs._JwtShape))
        return {"log": log, "tool output": tool}

    def test_a_negative_pos_reads_as_zero(self) -> None:
        text = "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q xx"
        for form, shape in self.shapes().items():
            with self.subTest(form=form):
                self.assertEqual(shape.regex.search(text, -3).span(), shape.search(text, -3).span())

    def test_matches_are_the_plain_patterns(self) -> None:
        for form, shape in self.shapes().items():
            for text in JWT_LAYOUTS:
                with self.subTest(form=form, text=text[:40]):
                    mark = lambda match: f"<{match.group(0)}>"  # noqa: E731
                    self.assertEqual(shape.regex.subn(mark, text), shape.subn(mark, text))
                    plain, linear = shape.regex.search(text), shape.search(text)
                    self.assertEqual(plain and plain.span(), linear and linear.span())

    def test_many_starts_are_read_in_linear_time(self) -> None:
        for form, shape in self.shapes().items():
            for text in JWT_ADVERSARIAL_RUNS:
                with self.subTest(form=form, text=text[:16]):
                    # The plain pattern ran for minutes on these.
                    self.assertTrue(scales_linearly(shape.subn, text, cs.REDACTED), "not linear")

    def test_the_redaction_passes_read_a_capped_run_in_linear_time(self) -> None:
        text = JWT_ADVERSARIAL_RUNS[0]
        for name, redact in (("log", cs.redact_counted), ("tool output", cs.redact_tool_output_counted)):
            with self.subTest(form=name):
                self.assertTrue(scales_linearly(redact, text), "not linear")


class ScalesLinearlyTest(unittest.TestCase):
    """`scales_linearly` tells a quadratic call from a linear one by the ratio alone,
    well inside its deadline (#9809)."""

    @staticmethod
    def _clock_for_durations(durations):
        elapsed = 0.0
        readings = []
        for duration in durations:
            readings.append(elapsed)
            elapsed += duration
            readings.append(elapsed)
        return iter(readings).__next__

    def test_a_linear_call_passes_and_a_quadratic_one_fails(self) -> None:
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

    def test_a_real_regex_rescan_fails_and_a_real_linear_scan_passes(self) -> None:
        # On the default clock, the real thing: `a*b` over a run of `a`s
        # rescans the rest of the run from every start, quadratic in CPython's
        # engine, and must read as not linear; one scan for `ab` must not.
        rescan, scan = re.compile(r"a*b"), re.compile(r"ab")
        run = "a" * 16000
        self.assertFalse(scales_linearly(rescan.findall, run), "a quadratic regex read as linear")
        self.assertTrue(scales_linearly(scan.findall, run), "a linear regex read as not linear")

    def test_it_times_cpu_not_the_wall_clock(self) -> None:
        # A wall-clock default lets a burst of load on a shared runner flip the
        # verdict (#10582); the thread's CPU time doesn't count time preempted.
        self.assertIs(inspect.signature(scales_linearly).parameters["clock"].default, time.thread_time)


    def test_a_slow_full_text_caps_the_repeat_count(self) -> None:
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

    def test_a_fast_quarter_is_repeated_until_it_takes_the_minimum(self) -> None:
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

    def test_a_single_slow_reading_does_not_flip_the_verdict(self) -> None:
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

    def test_exceeding_the_deadline_returns_false(self) -> None:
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


    def test_a_wrapped_run_takes_its_own_quarter(self) -> None:
        # The head and tail stay; only the run shrinks. Timed for real, at a
        # size where each timing is a tenth of a second or more.
        def linear(text):
            return sum(1 for _ in text)

        def quadratic(text):
            return sum(text.count(text[i]) for i in range(len(text)))

        text, quarter = wrapped("head=", "ab", 2_000_000, "=tail")
        self.assertEqual((text[:5], text[-5:], quarter[:5], quarter[-5:]), ("head=", "=tail", "head=", "=tail"))
        self.assertTrue(scales_linearly(linear, text, quarter=quarter))
        text, quarter = wrapped("head=", "ab", 2_000, "=tail")
        self.assertFalse(scales_linearly(quadratic, text, quarter=quarter))
        with self.assertRaises(ValueError):
            scales_linearly(linear, text)


class UrlPasswordBeforeJwtTest(unittest.TestCase):
    """A password in a URL is read before a JWT, as the gateway reads them, and a cut
    text's earliest shape start wins."""

    def test_a_url_password_holding_a_jwt_run_goes_whole(self) -> None:
        text = "db: postgres://admin:s3cret-eyJ" + "A" * 8 + "." + "B" * 8 + "." + "C" * 8 + "@db:5432 end"
        for redact in (cs.redact, lambda t: cs.redact_tool_output_counted(t)[0]):
            with self.subTest(redact=redact):
                self.assertEqual(f"db: {cs.REDACTED}db:5432 end", redact(text))

    def test_a_cut_url_password_holding_a_jwt_lead_goes_from_the_scheme(self) -> None:
        text = "DATABASE_URL=postgres://admin:s3cret-eyJhbGci"
        redacted, _ = cs.redact_tool_output_counted(text)
        self.assertEqual(("DATABASE_URL=" + cs.REDACTED, 1), cs.redact_cut_tail(redacted))

    def test_a_jwt_alone_is_still_a_jwt(self) -> None:
        text = "token eyJ" + "A" * 8 + "." + "B" * 8 + "." + "C" * 8 + " end"
        self.assertEqual("a signed JWT", cs.find_credential_shape(text))
        self.assertEqual(f"token {cs.REDACTED} end", cs.redact(text))

    def test_a_url_never_opens_inside_a_jwt_run_glued_onto_its_scheme(self) -> None:
        # A short last part runs straight on into the scheme; the URL's match
        # would open inside it and leave the JWT's first two parts. The run
        # goes with the URL instead.
        run = "eyJ" + "A" * 8 + "." + "B" * 8 + "." + "C" * 8
        cases = {
            "joined by +": ("x " + run + "+https://user:pw@host end", f"x {cs.REDACTED}host end"),
            "joined by .": ("x " + run + ".https://user:pw@host end", f"x {cs.REDACTED}host end"),
            "joined by -": ("x " + run + "-https://user:pw@host end", f"x {cs.REDACTED}host end"),
            "into the scheme": ("x " + run + "redis://u:pw@host end", f"x {cs.REDACTED}host end"),
            "at the start": (run + "+https://user:pw@host", f"{cs.REDACTED}host"),
        }
        for redact in (cs.redact, lambda t: cs.redact_tool_output_counted(t)[0]):
            for name, (text, want) in cases.items():
                with self.subTest(redact=redact, case=name):
                    self.assertEqual(want, redact(text))

    def test_a_url_never_opens_inside_a_jwt_that_runs_on_from_an_earlier_one(self) -> None:
        # The second JWT starts inside the first one's last part and runs on
        # into the scheme; the run is both, through to the second one's end.
        first = "eyJ" + "A" * 8 + "." + "B" * 8 + "." + "C" * 4
        second = "eyJ" + "D" * 8 + "." + "E" * 8 + "." + "F" * 8
        text = "x " + first + second + "+https://user:pw@host end"
        for redact in (cs.redact, lambda t: cs.redact_tool_output_counted(t)[0]):
            with self.subTest(redact=redact):
                self.assertEqual(f"x {cs.REDACTED}host end", redact(text))

    def test_a_url_after_a_whole_jwt_and_a_space_keeps_both_masks_apart(self) -> None:
        run = "eyJ" + "A" * 8 + "." + "B" * 8 + "." + "C" * 8
        text = "x " + run + " https://user:pw@host end"
        for redact in (cs.redact, lambda t: cs.redact_tool_output_counted(t)[0]):
            with self.subTest(redact=redact):
                self.assertEqual(f"x {cs.REDACTED} {cs.REDACTED}host end", redact(text))

    def test_the_url_shape_still_finds_a_url_inside_a_jwt_run(self) -> None:
        # Where a match opens doesn't change whether a text holds one: a
        # filing with it is still refused, and named as the URL.
        run = "eyJ" + "A" * 8 + "." + "B" * 8 + "." + "C" * 8
        self.assertEqual("a password in a URL", cs.find_credential_shape(run + "+https://user:pw@host"))

class JwtOverlapTest(unittest.TestCase):
    """A JWT that starts inside an earlier match's last part and runs on past it is masked through to its end."""

    REAL = "eyJ" + "R" * 20 + "." + "P" * 20 + "." + "S" * 20

    def _short(self, n):
        return "eyJ" + "A" * n + "." + "B" * n + ".CC-"

    def test_the_later_parts_go_with_the_mask(self):
        for redact in (cs.redact, lambda t: cs.redact_tool_output_counted(t)[0]):
            for text in (f"x {self._short(12)}{self.REAL} end", f"x {self._short(8)}{self.REAL} end"):
                with self.subTest(redact=redact, text=text[:20]):
                    self.assertEqual(f"x {cs.REDACTED} end", redact(text))

    def test_a_jwt_glued_by_a_word_character_inside_the_last_part_goes_too(self):
        # `_` and a letter are in the last part's alphabet: the later JWT
        # follows a word character there, and is still masked through.
        for glue in ("_", "Q"):
            with self.subTest(glue=glue):
                text = "x eyJ" + "A" * 12 + "." + "B" * 12 + ".CC" + glue + self.REAL + " end"
                self.assertEqual((f"x {cs.REDACTED} end", 1), cs.redact_tool_output_counted(text))

    def test_a_jwt_starting_in_a_joined_jwts_middle_part_goes_too(self):
        third = "-eyJ" + "X" * 12 + "." + "Y" * 12 + "." + "Z" * 12
        joined = "eyJ" + "R" * 12 + "." + "P" * 12
        text = f"x {self._short(12)}{joined}{third} end"
        for redact in (cs.redact, lambda t: cs.redact_tool_output_counted(t)[0]):
            with self.subTest(redact=redact):
                self.assertEqual(f"x {cs.REDACTED} end", redact(text))

    def test_a_cut_after_a_mask_takes_the_dotted_parts_left_at_the_end(self):
        # The cut JWT's start is under the mask; what follows it at the cut goes too.
        for text in (
            f"x {self._short(12)}eyJ" + "R" * 12 + "." + "P" * 12 + ".SSSS-eyJ" + "T" * 12 + ".UUUUUUU",
            f"x {self._short(12)}eyJ" + "T" * 12 + ".UUUU",
            f"x {self._short(12)}eyJ" + "R" * 12 + "." + "P" * 12 + ".SS",
        ):
            with self.subTest(text=text[-20:]):
                redacted, _ = cs.redact_tool_output_counted(text)
                self.assertEqual((f"x {cs.REDACTED}", 1), cs.redact_cut_tail(redacted))
        self.assertEqual(("plain text ends here", 0), cs.redact_cut_tail("plain text ends here"))

    def test_a_cut_wrapped_run_that_continues_a_masks_jwt_goes_from_the_mask(self):
        # The run before the break starts with the JWT's `.` straight after a
        # mask that took its lead: it goes from the mask on.
        text = "a=eyJ" + "A" * 12 + "." + "B" * 12 + ".CC-eyJ" + "R" * 12 + "." + "P" * 12 + ".SS-eyJ" + "T" * 3 + "." + "U" * 9 + "-\n"
        redacted, _ = cs.redact_tool_output_counted(text)
        self.assertEqual((f"a={cs.REDACTED}", 1), cs.redact_cut_tail(redacted))
        self.assertEqual(("plain - \nok", 0), cs.redact_cut_tail("plain - \nok"))

    def test_a_jwt_starting_in_the_matchs_middle_part_goes_too(self):
        # The match takes the later JWT's header into its middle part and its
        # payload as its last part; the later one's signature goes with it.
        text = "x eyJ" + "A" * 12 + "." + "B" * 12 + "eyJ" + "R" * 12 + "." + "P" * 12 + "." + "S" * 12 + " end"
        for redact in (cs.redact, lambda t: cs.redact_tool_output_counted(t)[0]):
            with self.subTest(redact=redact):
                self.assertEqual(f"x {cs.REDACTED} end", redact(text))

    def test_a_wrapped_jwt_starting_in_the_matchs_middle_part_goes_whole(self):
        # The wrapped-token pass reads the match to where its mask ends, so
        # the later JWT's wrapped rest goes with it, cut or not.
        head = "x eyJ" + "A" * 12 + "." + "B" * 12 + "eyJ" + "R" * 12 + "." + "P" * 12 + "." + "S" * 8 + "-\n"
        out, _ = cs.redact_tool_output_counted(head + "T" * 8)
        self.assertEqual("x " + cs.REDACTED, cs.redact_cut_tail(out)[0])
        self.assertEqual(f"x {cs.REDACTED}\nnext\n", cs.redact_tool_output_counted(head + "T" * 8 + "\nnext\n")[0])

    def test_a_wrapped_jwt_starting_in_the_matchs_last_part_goes_whole(self):
        text = "x eyJ" + "A" * 10 + "." + "B" * 10 + "." + "C" * 6 + "eyJ" + "D" * 10 + "." + "E" * 10 + "." + "F" * 4 + "_\n  " + "G" * 8 + "\nnext\n"
        self.assertEqual(f"x {cs.REDACTED}\nnext\n", cs.redact_tool_output_counted(text)[0])

    def test_two_jwts_joined_by_a_dot_go_as_one(self):
        # A JWT's payload starts with `eyJ`, so the first one's payload,
        # signature and the second one's header read as a JWT that starts in
        # its middle part: the two, and the dot between, go as one mask.
        jwt = "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q"
        for redact in (cs.redact, lambda t: cs.redact_tool_output_counted(t)[0]):
            with self.subTest(redact=redact):
                self.assertEqual(f"x {cs.REDACTED} end", redact(f"x {jwt}.{jwt} end"))

    def test_a_chain_of_overlaps_goes_whole(self):
        text = f"x {self._short(12)}{self._short(12)}{self.REAL} end"
        self.assertEqual((f"x {cs.REDACTED} end", 1), cs.redact_tool_output_counted(text))

    def test_an_eyj_in_the_last_part_that_starts_no_longer_jwt_changes_nothing(self):
        # The last part holds an `eyJ` that ends where the match does, or
        # starts no JWT: the match is masked as before.
        for text in (f"x {self._short(12)}eyJtail end", "x eyJ" + "A" * 12 + "." + "B" * 12 + ".CCeyJ" + "D" * 12 + " end"):
            with self.subTest(text=text[:30]):
                self.assertEqual(f"x {cs.REDACTED} end", cs.redact_tool_output_counted(text)[0])

    def test_overlaps_are_read_in_linear_time(self):
        shape = dict(cs.CREDENTIAL_SHAPES)["a signed JWT"]
        for text, quarter in (
            wrapped("", "eyJ" + "A" * 12 + "." + "B" * 12 + ".CC-", 200_000, "end"),
            wrapped("", "eyJ" + "A" * 12 + "." + "B" * 12 + ".eyJ", 200_000),
            # One last part full of `eyJ`s that start nothing: each start is
            # skipped past, not stepped over one character at a time.
            wrapped("eyJ" + "A" * 12 + "." + "B" * 12 + ".", "eyJ", 200_000, ".x"),
        ):
            with self.subTest(text=text[:20]):
                self.assertTrue(scales_linearly(shape.subn, text, cs.REDACTED, quarter=quarter), "not linear")


class CutUrlSchemeThroughAMaskTest(unittest.TestCase):
    """A cut URL whose scheme a JWT's mask came before, or took the start of."""

    RUN = "eyJ" + "A" * 8 + "." + "B" * 8 + "." + "C" * 8

    def test_a_cut_password_after_a_masked_scheme_goes_from_the_mask(self) -> None:
        cases = {
            "spaced": ("DSN= " + self.RUN + "://u:hunter2", "DSN= " + cs.REDACTED),
            "after a joiner": ("DSN=x-" + self.RUN + "://u:hunter2", "DSN=" + cs.REDACTED),
            "in an escape": ("DSN= " + self.RUN + "://u:hunter2\\u00", "DSN= " + cs.REDACTED),
            "a cut run after the password": (
                '{"d":" ' + self.RUN + "://u:hunter2-eyJabcdef",
                '{"d":" ' + cs.REDACTED,
            ),
        }
        for name, (text, want) in cases.items():
            with self.subTest(name):
                redacted, _ = cs.redact_tool_output_counted(text)
                self.assertEqual(want, cs.redact_cut_tail(redacted)[0])

    def test_the_characters_before_a_mask_start_with_a_letter_as_a_scheme_does(self) -> None:
        # A joiner or a broken escape's digits before the mask aren't a
        # scheme's start; the match opens on the mask.
        for lead in ("9-", "\\u004-"):
            with self.subTest(lead=lead):
                redacted, _ = cs.redact_tool_output_counted(lead + self.RUN + "://u:hunter2")
                self.assertEqual(lead + cs.REDACTED, cs.redact_cut_tail(redacted)[0])

    def test_a_mask_before_a_scheme_with_no_password_is_left(self) -> None:
        text = "see " + cs.REDACTED + "://example.com/path"
        self.assertEqual((text, 0), cs.redact_cut_tail(text))


if __name__ == "__main__":
    unittest.main()
