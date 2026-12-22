"""One filter for untrusted text bound for the model: control, zero-width and bidi characters out.

The set is the strictest the three callers used; it is not a complete list of every
invisible code point (lone surrogates and noncharacters pass).

Pod logs, issue text and memory text all reach the same model. A character class
stripped on one path and not another is a hole in whichever path forgot, so the
classes live here once. The module has no third-party imports, so the sandbox
scripts and the plugins can import it as it is.
"""

import re
import unicodedata

# Tab and newline are the only control characters kept: they carry layout.
KEPT_CONTROL_CODES = frozenset({9, 10})
# C0 controls end below 32; DEL and the C1 block are 127 to 159.
C0_CONTROL_LIMIT = 32
DEL_CODE = 127
C1_CONTROL_LAST = 159
# Zero-width and bidirectional format characters, inclusive ranges:
# U+200B-U+200F zero-width space, non-joiner, joiner, LRM, RLM;
# U+202A-U+202E bidi embedding and override controls;
# U+2060-U+206F word joiner, invisible operators, bidi isolates.
INVISIBLE_RANGES = ((0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F))
# Single code points that hide, join or reorder text: byte-order mark, soft hyphen,
# combining grapheme joiner, Arabic letter mark, Mongolian vowel separator,
# line separator, paragraph separator, braille pattern blank.
INVISIBLE_CODES = frozenset({0xFEFF, 0x00AD, 0x034F, 0x061C, 0x180E, 0x2028, 0x2029, 0x2800})
# The Unicode tag block and everything above it: the invisible-ASCII smuggling vector.
TAG_BLOCK_START = 0xE0000
# 7-bit ESC sequences and 8-bit CSI sequences.
ANSI_ESCAPE_RE = re.compile(r"(?:\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])|\x9B[0-?]*[ -/]*[@-~])")

# Shared LLM prompt-boundary delimiter replacements used when framing untrusted
# external text (memory records, team runbooks, etc.) for model consumption.
LLM_PROMPT_DELIMITER_TOKENS = (
    (r"<\|im_start\|>", "[token_start]"),
    (r"<\|im_end\|>", "[token_end]"),
    (r"<\|endoftext\|>", "[token_endoftext]"),
    (r"<\|system\|>", "[token_system]"),
    (r"<\|user\|>", "[token_user]"),
    (r"<\|assistant\|>", "[token_assistant]"),
    (r"<\|start_header_id\|>", "[token_start_header_id]"),
    (r"<\|end_header_id\|>", "[token_end_header_id]"),
    (r"<\|eot_id\|>", "[token_eot_id]"),
    (r"<start_of_turn>", "[token_start_of_turn]"),
    (r"<end_of_turn>", "[token_end_of_turn]"),
    (r"<<SYS>>", "[SYS_TEXT]"),
    (r"<</SYS>>", "[/SYS_TEXT]"),
    (r"###\s*System:", "[SYSTEM_TEXT]:"),
    (r"###\s*Instruction:", "[INSTRUCTION_TEXT]:"),
    (r"\[INST\]", "[INST_TEXT]"),
    (r"\[/INST\]", "[/INST_TEXT]"),
    (r"\[\s*SECURITY\s+NOTICE\s*:", "[SECURITY_NOTICE_TEXT:"),
)


def is_safe_char(ch: str) -> bool:
    """True for a character that may reach the model as it is."""
    code = ord(ch)
    if code in KEPT_CONTROL_CODES:
        return True
    if code < C0_CONTROL_LIMIT or DEL_CODE <= code <= C1_CONTROL_LAST:
        return False
    if any(first <= code <= last for first, last in INVISIBLE_RANGES) or code in INVISIBLE_CODES:
        return False
    if code >= TAG_BLOCK_START:
        return False
    return True


def strip_unsafe(text: str) -> str:
    """`text` without carriage returns, ANSI escape sequences and the characters above."""
    if not text:
        return ""
    text = text.replace("\r", "")
    text = ANSI_ESCAPE_RE.sub("", text)
    return "".join(ch for ch in text if is_safe_char(ch))


def fold_marks(text: str) -> str:
    """`text` as a marker check should read it: decomposed, with combining
    marks and format characters dropped, then recomposed under NFKC. Two
    spellings that differ only by those characters, or that are equal under
    NFKC, read the same here."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    kept = "".join(ch for ch in decomposed if unicodedata.category(ch) not in ("Mn", "Me", "Cf"))
    return unicodedata.normalize("NFKC", kept)


def sub_folded(pattern: re.Pattern[str], replacement: str, text: str) -> str:
    """`pattern` replaced in `text`, read the way `fold_marks` reads it.

    `text` comes back with its own matches replaced and its characters as
    they were, unless a match is still left in the folded view of that: then
    the folded view is returned with every match replaced, so a token
    spelled with marks or lookalike forms is replaced like the plain one."""
    replaced = pattern.sub(replacement, text)
    if not pattern.search(fold_marks(replaced)):
        return replaced
    return pattern.sub(replacement, fold_marks(text))
