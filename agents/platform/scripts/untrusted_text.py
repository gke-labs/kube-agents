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



# The categories a marker check reads past: combining marks of every kind
# (Mn nonspacing, Mc spacing, Me enclosing), format characters (Cf) and
# controls (Cc). The characters in them come from unicodedata at run time,
# not a hand-kept list; written against Unicode 16.0.0 (Python 3.14's
# unicodedata), and a newer table only adds characters to each.
FOLD_DROPPED_CATEGORIES = frozenset({"Mn", "Mc", "Me", "Cf", "Cc"})


def _fold_piece(ch: str) -> str:
    """What one character of `text` contributes to `fold_marks(text)`."""
    kept = "".join(c for c in unicodedata.normalize("NFKD", ch) if unicodedata.category(c) not in FOLD_DROPPED_CATEGORIES)
    return unicodedata.normalize("NFKC", kept)


def fold_marks(text: str) -> str:
    """`text` as a marker check should read it: each character decomposed,
    with the FOLD_DROPPED_CATEGORIES characters dropped, then recomposed
    under NFKC. Spellings that differ only by marks, format characters or
    controls, or that are equal under NFKC, read the same here."""
    return "".join(_fold_piece(ch) for ch in text or "")


def sub_folded(pattern: re.Pattern[str], replacement: str, text: str) -> str:
    """`text` with every span that `pattern` matches in `fold_marks(text)`
    replaced, and every other character left as written.

    A match in the folded view maps back to the characters of `text` it was
    read from, together with the dropped characters that follow its last
    one (a mark on its last letter, say). Only those spans are replaced, so
    a token spelled with marks or lookalike forms is replaced like the plain
    one while the rest of the text keeps its accents and forms."""
    if not text:
        return ""
    view: list[str] = []
    owner: list[int] = []
    for index, ch in enumerate(text):
        piece = _fold_piece(ch)
        view.append(piece)
        owner.extend([index] * len(piece))
    folded = "".join(view)
    out: list[str] = []
    cursor = 0
    for match in pattern.finditer(folded):
        if match.end() == match.start():
            continue
        start, end = owner[match.start()], owner[match.end() - 1] + 1
        if start < cursor:
            continue
        while end < len(text) and not view[end]:
            end += 1
        out.append(text[cursor:start])
        out.append(replacement)
        cursor = end
    out.append(text[cursor:])
    return "".join(out)
