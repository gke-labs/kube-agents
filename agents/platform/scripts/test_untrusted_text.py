"""untrusted_text keeps printable text and drops every class the three callers used to drop on their own."""

import re
import unittest

import untrusted_text

KEPT = ["a", "Z", "0", " ", "\t", "\n", "é", "日", "\U0001f600"]
DROPPED_CONTROLS = ["\x00", "\x1b", "\x7f", "\x85", "\x9f"]
DROPPED_INVISIBLE = ["​", "‏", "‪", "‮", "⁠", "⁯", "﻿", "­", "͏", "؜", "᠎"]
DROPPED_SEPARATORS = [" ", " ", "⠀"]
DROPPED_TAGS = ["\U000e0041", "\U000e007f", "\U0010ffff"]


class IsSafeCharTest(unittest.TestCase):
    def test_printable_text_tab_and_newline_are_kept(self):
        for ch in KEPT:
            self.assertTrue(untrusted_text.is_safe_char(ch), repr(ch))

    def test_controls_invisibles_separators_and_tags_are_dropped(self):
        for ch in DROPPED_CONTROLS + DROPPED_INVISIBLE + DROPPED_SEPARATORS + DROPPED_TAGS:
            self.assertFalse(untrusted_text.is_safe_char(ch), repr(ch))


class StripUnsafeTest(unittest.TestCase):
    def test_carriage_returns_ansi_sequences_and_unsafe_characters_go(self):
        dirty = "line\r\n\x1b[31mred\x1b[0m \x9b1mcsi​zero sep\U000e0041tag"
        self.assertEqual(untrusted_text.strip_unsafe(dirty), "line\nred csizerosep" + "tag")

    def test_empty_input_is_empty_output(self):
        self.assertEqual(untrusted_text.strip_unsafe(""), "")
        self.assertEqual(untrusted_text.strip_unsafe(None), "")


# Forms of the notice marker, as inputs of the matcher: one space, more whitespace between
# the two words, whitespace after the bracket and before the colon, another letter case, a
# line break, and a space that is not ASCII.
NOTICE_MARKER_FORMS = (
    "[SECURITY NOTICE:",
    "[SECURITY  NOTICE:",
    "[SECURITY\tNOTICE:",
    "[ SECURITY NOTICE:",
    "[SECURITY NOTICE :",
    "[ security  notice :",
    "[SECURITY\nNOTICE:",
    "[\u00a0SECURITY\u00a0NOTICE\u00a0:",
)
# Texts with no marker: the two words apart, no bracket, and no colon.
TEXTS_WITH_NO_NOTICE_MARKER = (
    "a plain line with [brackets] and a colon: the security review is on Monday",
    "SECURITY NOTICE: no bracket",
    "[SECURITY NOTICE] has no colon",
)


def apply_delimiter_tokens(text):
    """`text` after each entry of the shared list, with the letter case ignored, as the users of the list apply it."""
    for pattern, replacement in untrusted_text.LLM_PROMPT_DELIMITER_TOKENS:
        text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
    return text


class NoticeMarkerPatternTest(unittest.TestCase):
    """The shared token list replaces the notice marker with any whitespace between its parts."""

    def test_each_whitespace_form_of_the_marker_is_replaced(self):
        for form in NOTICE_MARKER_FORMS:
            with self.subTest(form=form):
                cleaned = apply_delimiter_tokens(f"before {form} after")
                self.assertIn("[SECURITY_NOTICE_TEXT:", cleaned)
                self.assertNotIn("NOTICE", cleaned.upper().replace("SECURITY_NOTICE_TEXT", ""))

    def test_a_text_with_no_marker_is_unchanged(self):
        for text in TEXTS_WITH_NO_NOTICE_MARKER:
            with self.subTest(text=text):
                self.assertEqual(apply_delimiter_tokens(text), text)


# A placeholder token, not any real marker: the property is the helper's.
PLACEHOLDER_RE = re.compile(r"keep[\W_]*out", re.IGNORECASE)
PLACEHOLDER_REPL = "[TOKEN]"


def fullwidth(text):
    return "".join(chr(ord(ch) + 0xFEE0) if "!" <= ch <= "~" else ch for ch in text)


class SubFoldedTest(unittest.TestCase):
    def sub(self, text):
        return untrusted_text.sub_folded(PLACEHOLDER_RE, PLACEHOLDER_REPL, text)

    def test_the_plain_token_is_replaced_and_other_text_is_left_as_written(self):
        self.assertEqual(self.sub("a keep_out b"), "a [TOKEN] b")
        self.assertEqual(self.sub("caf\u00e9 keep-out"), "caf\u00e9 [TOKEN]")
        self.assertEqual(self.sub("caf\u00e9 \uff41"), "caf\u00e9 \uff41")
        self.assertEqual(self.sub(""), "")

    def test_an_nfkc_equivalent_spelling_is_replaced(self):
        for text in (fullwidth("keep_out"), "keep_ou" + fullwidth("t"), "\uff4beep out"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(self.sub(text), PLACEHOLDER_REPL)

    def test_a_spelling_with_combining_marks_is_replaced(self):
        for text in ("ke\u0301ep_out", "keep_ou" + fullwidth("t") + "\u0307", "keep_o\u0353ut", "k\u20ddeep out"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(self.sub(text), PLACEHOLDER_REPL)

    def test_a_spelling_with_default_ignorables_is_replaced(self):
        for text in ("ke\u200bep_out", "keep\u2060out", "kee\u00adp_out", "k\u034feep_out"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(self.sub(text), PLACEHOLDER_REPL)

    def test_a_spelling_with_spacing_marks_format_characters_or_controls_is_replaced(self):
        for text in ("kee\u0903p_out", "ke\ufff9ep_out", "keep\U00013430out", "ke\x1bep_out", "kee\x85p out"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(self.sub(text), PLACEHOLDER_REPL)

    def test_a_spelling_with_a_default_ignorable_letter_is_replaced(self):
        # Default-ignorable code points outside the five categories (Hangul
        # fillers are letters) are in the table too.
        for code in (0x115F, 0x1160, 0x3164, 0xFFA0):
            with self.subTest(code=f"U+{code:04X}"):
                self.assertIn(code, untrusted_text.FOLD_DROPPED_CODES)
                self.assertEqual(self.sub("ke" + chr(code) + "ep out"), PLACEHOLDER_REPL)

    def test_a_spelling_with_a_private_use_or_unassigned_code_point_is_replaced(self):
        for code in (0x0378, 0xE000, 0xF8FF, 0xFFF0, 0x2800, 0xF0000, 0x10FFFD):
            with self.subTest(code=f"U+{code:04X}"):
                self.assertIn(code, untrusted_text.FOLD_DROPPED_CODES)
                self.assertEqual(self.sub("ke" + chr(code) + "ep out"), PLACEHOLDER_REPL)

    def test_the_table_drops_no_assigned_letter_digit_or_space(self):
        import unicodedata

        for ch in ("a", "Z", "0", " ", "\u00e9", "\u65e5", "\u0928", "\uac00", "\U0001f600"):
            with self.subTest(ch=ascii(ch)):
                self.assertNotIn(ord(ch), untrusted_text.FOLD_DROPPED_CODES, unicodedata.category(ch))

    def test_whitespace_after_a_match_is_kept(self):
        self.assertEqual(self.sub("keep_out\nnext"), "[TOKEN]\nnext")
        self.assertEqual(self.sub("keep_out\u0301\tnext"), "[TOKEN]\tnext")

    def test_only_the_matched_span_is_replaced_and_the_rest_keeps_its_form(self):
        self.assertEqual(self.sub("jos\u00e9 ke\u0301ep_out \uff21PP 10\u00a0m"), "jos\u00e9 [TOKEN] \uff21PP 10\u00a0m")
        # A mark on the token's last letter goes with it; one on the next word stays.
        self.assertEqual(self.sub("keep_out\u0307 x\u0301"), "[TOKEN] x\u0301")
        self.assertEqual(self.sub("keep out, keep\u200bout"), "[TOKEN], [TOKEN]")

    def test_the_dropped_table_is_the_shared_unicode_17_table(self):
        import hashlib

        spans = untrusted_text._TOKEN_VIEW_DROPPED_RANGES.split()
        self.assertEqual(len(spans), 806)
        self.assertEqual(len(untrusted_text.FOLD_DROPPED_CODES), 954981)
        self.assertEqual(hashlib.sha256("".join(f"{span}\n" for span in spans).encode()).hexdigest(),
                         "5844e737a0eab556fe6d82ba1b001769e970e0f7ad2922a852e9d129ef67fad6")

    def test_every_member_this_runtime_knows_is_in_the_table_and_dropped(self):
        import sys
        import unicodedata

        for code in range(sys.maxunicode + 1):
            ch = chr(code)
            if unicodedata.category(ch) in untrusted_text.FOLD_DROPPED_CATEGORIES:
                self.assertIn(code, untrusted_text.FOLD_DROPPED_CODES,
                              f"U+{code:04X}: Unicode added a member: regenerate the table")
                self.assertEqual(untrusted_text.fold_marks("a" + ch), "a", f"U+{code:04X}")

    def test_every_table_member_this_runtime_assigns_is_in_the_table_definition(self):
        # The other direction of the check above, at every Unicode version: a
        # member the runtime places outside the dropped categories, and not
        # unassigned, must be one the definition names outside them (the
        # default-ignorable letters and U+2800). Anything else is a code point
        # a newer Unicode assigned: regenerate the table.
        import unicodedata

        dropped = set(untrusted_text.FOLD_DROPPED_CATEGORIES) | {"Cn"}
        named = {0x115F, 0x1160, 0x2800, 0x3164, 0xFFA0}
        for span in untrusted_text._TOKEN_VIEW_DROPPED_RANGES.split():
            start, end = (int(part, 16) for part in span.split("-"))
            for code in range(start, end + 1):
                category = unicodedata.category(chr(code))
                if category not in dropped:
                    self.assertIn(code, named,
                                  f"U+{code:04X} ({category}): Unicode assigned a table member: regenerate the table, "
                                  "or add it to the named set if it is Default_Ignorable_Code_Point")

    def test_fold_marks_reads_lookalikes_and_marks_as_the_base_letter(self):
        self.assertEqual(untrusted_text.fold_marks(fullwidth("Ab") + "e\u0301\u200b"), "Abe")



class SubFoldedPropertyTest(unittest.TestCase):
    """Generated cells mixing text, marks and a placeholder token come out
    identical to the input except for the token's own span."""

    TEXT = ("a", "Z", "0", " ", "-", "\u00e9", "\u00df", "\u65e5", "\u0928", "\uff21", "\u00a0", "\U0001f600", "\u0644")
    MARKS = ("\u0301", "\u0307", "\u0353", "\u0338", "\u20dd", "\u0903", "\u093e", "\u200b", "\u2060", "\u00ad", "\ufff9", "\U00013430", "\x1b")

    def token_spelling(self, rng):
        letters = []
        for ch in "keep_out":
            if ch == "_":
                letters.append(rng.choice(["_", "-", " ", ".", ""]))
                continue
            letters.append(fullwidth(ch) if rng.random() < 0.2 else (ch.upper() if rng.random() < 0.2 else ch))
            if rng.random() < 0.4:
                letters.append(rng.choice(self.MARKS))
        return "".join(letters)

    def filler(self, rng):
        chunk = "".join(rng.choice(self.TEXT + self.MARKS) for _ in range(rng.randrange(0, 12)))
        return chunk

    def test_generated_cells_change_only_in_the_token_span(self):
        import random

        rng = random.Random(10252)
        for case in range(3000):
            before, token, after = self.filler(rng), self.token_spelling(rng), self.filler(rng)
            text = before + " " + token + " " + after
            with self.subTest(case=case, text=ascii(text)):
                self.assertEqual(untrusted_text.sub_folded(PLACEHOLDER_RE, PLACEHOLDER_REPL, text),
                                 before + " " + PLACEHOLDER_REPL + " " + after)

    def test_long_inputs_take_linear_time(self):
        import time

        # Each is about 0.1 s here; the bound is wide so load can't flake it.
        for text in ("\u0301" * 200_000, "\u1e31" * 200_000, "ke\u0301ep_out " * 15_000):
            with self.subTest(text=ascii(text[:4])):
                started = time.process_time()
                untrusted_text.sub_folded(PLACEHOLDER_RE, PLACEHOLDER_REPL, text)
                self.assertLess(time.process_time() - started, 5.0)

    def test_generated_cells_without_the_token_come_back_unchanged(self):
        import random

        rng = random.Random(9795)
        for case in range(3000):
            text = self.filler(rng) + self.filler(rng)
            with self.subTest(case=case, text=ascii(text)):
                self.assertEqual(untrusted_text.sub_folded(PLACEHOLDER_RE, PLACEHOLDER_REPL, text), text)

if __name__ == "__main__":
    unittest.main()
