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


if __name__ == "__main__":
    unittest.main()
