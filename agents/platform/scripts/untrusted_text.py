"""One filter for untrusted text bound for the model: control, zero-width and bidi characters out.

It also holds the marker check's view (`fold_marks`, `sub_folded`): a pattern
matched on the text with marks, format characters, controls and
default-ignorables read past, replacing only the matched span. The fleet-audit
collectors' sanitize_cell uses it for the CLEAN_AUDIT_STOP marker.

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



# The characters a marker check reads past: every code point in the
# categories Mn (nonspacing marks), Mc (spacing marks), Me (enclosing marks),
# Cf (format characters) and Cc (controls), and every code point with the
# Default_Ignorable_Code_Point property, as merged ranges from Unicode 17.0.0:
# 342 ranges, 6551 code points. The set is a literal table, not this
# interpreter's unicodedata, so which characters are dropped doesn't depend on
# the runtime's Unicode version (the NFKD/NFKC steps around it still use the
# runtime's data). The test holds the table's count and SHA-256 (over the
# "%04X-%04X\n" lines) and fails when the runtime knows a member of the five
# categories the table lacks. To regenerate, run this Go program
# (`go run main.go`) on a toolchain with the newer Unicode, check it against
# that version's DerivedGeneralCategory.txt and DerivedCoreProperties.txt, and
# paste its ranges:
#
#   // Prints the token view's dropped set: every code point in Mn, Me, Mc, Cf or
#   // Cc, or with the Default_Ignorable_Code_Point property, as merged ranges,
#   // from this Go toolchain's Unicode tables. Go has no DICP table; DICP is
#   // Other_Default_Ignorable_Code_Point + Cf + Variation_Selector minus
#   // White_Space, U+FFF9-FFFB, U+13430-13440 and Prepended_Concatenation_Mark
#   // (DerivedCoreProperties.txt), all of whose additions the categories below
#   // already hold except Other_Default_Ignorable_Code_Point, so the union is the
#   // same.
#   package main
#
#   import (
#   	"crypto/sha256"
#   	"fmt"
#   	"strings"
#   	"unicode"
#   )
#
#   func main() {
#   	tabs := []*unicode.RangeTable{unicode.Mn, unicode.Me, unicode.Mc, unicode.Cf, unicode.Cc, unicode.Other_Default_Ignorable_Code_Point}
#   	var ranges [][2]rune
#   	n := 0
#   	for r := rune(0); r <= unicode.MaxRune; r++ {
#   		if unicode.In(r, tabs...) {
#   			n++
#   			if k := len(ranges); k > 0 && ranges[k-1][1] == r-1 {
#   				ranges[k-1][1] = r
#   			} else {
#   				ranges = append(ranges, [2]rune{r, r})
#   			}
#   		}
#   	}
#   	var b strings.Builder
#   	for _, rg := range ranges {
#   		fmt.Fprintf(&b, "%04X-%04X\n", rg[0], rg[1])
#   	}
#   	fmt.Printf("unicode %s ranges %d codepoints %d sha256 %x\n", unicode.Version, len(ranges), n, sha256.Sum256([]byte(b.String())))
#   	fmt.Print(b.String())
#   }
FOLD_DROPPED_CATEGORIES = frozenset({"Mn", "Mc", "Me", "Cf", "Cc"})
_TOKEN_VIEW_DROPPED_RANGES = (
    "0000-001F 007F-009F 00AD-00AD 0300-036F 0483-0489 0591-05BD 05BF-05BF 05C1-05C2 05C4-05C5 "
    "05C7-05C7 0600-0605 0610-061A 061C-061C 064B-065F 0670-0670 06D6-06DD 06DF-06E4 06E7-06E8 "
    "06EA-06ED 070F-070F 0711-0711 0730-074A 07A6-07B0 07EB-07F3 07FD-07FD 0816-0819 081B-0823 "
    "0825-0827 0829-082D 0859-085B 0890-0891 0897-089F 08CA-0903 093A-093C 093E-094F 0951-0957 "
    "0962-0963 0981-0983 09BC-09BC 09BE-09C4 09C7-09C8 09CB-09CD 09D7-09D7 09E2-09E3 09FE-09FE "
    "0A01-0A03 0A3C-0A3C 0A3E-0A42 0A47-0A48 0A4B-0A4D 0A51-0A51 0A70-0A71 0A75-0A75 0A81-0A83 "
    "0ABC-0ABC 0ABE-0AC5 0AC7-0AC9 0ACB-0ACD 0AE2-0AE3 0AFA-0AFF 0B01-0B03 0B3C-0B3C 0B3E-0B44 "
    "0B47-0B48 0B4B-0B4D 0B55-0B57 0B62-0B63 0B82-0B82 0BBE-0BC2 0BC6-0BC8 0BCA-0BCD 0BD7-0BD7 "
    "0C00-0C04 0C3C-0C3C 0C3E-0C44 0C46-0C48 0C4A-0C4D 0C55-0C56 0C62-0C63 0C81-0C83 0CBC-0CBC "
    "0CBE-0CC4 0CC6-0CC8 0CCA-0CCD 0CD5-0CD6 0CE2-0CE3 0CF3-0CF3 0D00-0D03 0D3B-0D3C 0D3E-0D44 "
    "0D46-0D48 0D4A-0D4D 0D57-0D57 0D62-0D63 0D81-0D83 0DCA-0DCA 0DCF-0DD4 0DD6-0DD6 0DD8-0DDF "
    "0DF2-0DF3 0E31-0E31 0E34-0E3A 0E47-0E4E 0EB1-0EB1 0EB4-0EBC 0EC8-0ECE 0F18-0F19 0F35-0F35 "
    "0F37-0F37 0F39-0F39 0F3E-0F3F 0F71-0F84 0F86-0F87 0F8D-0F97 0F99-0FBC 0FC6-0FC6 102B-103E "
    "1056-1059 105E-1060 1062-1064 1067-106D 1071-1074 1082-108D 108F-108F 109A-109D 115F-1160 "
    "135D-135F 1712-1715 1732-1734 1752-1753 1772-1773 17B4-17D3 17DD-17DD 180B-180F 1885-1886 "
    "18A9-18A9 1920-192B 1930-193B 1A17-1A1B 1A55-1A5E 1A60-1A7C 1A7F-1A7F 1AB0-1ADD 1AE0-1AEB "
    "1B00-1B04 1B34-1B44 1B6B-1B73 1B80-1B82 1BA1-1BAD 1BE6-1BF3 1C24-1C37 1CD0-1CD2 1CD4-1CE8 "
    "1CED-1CED 1CF4-1CF4 1CF7-1CF9 1DC0-1DFF 200B-200F 202A-202E 2060-206F 20D0-20F0 2CEF-2CF1 "
    "2D7F-2D7F 2DE0-2DFF 302A-302F 3099-309A 3164-3164 A66F-A672 A674-A67D A69E-A69F A6F0-A6F1 "
    "A802-A802 A806-A806 A80B-A80B A823-A827 A82C-A82C A880-A881 A8B4-A8C5 A8E0-A8F1 A8FF-A8FF "
    "A926-A92D A947-A953 A980-A983 A9B3-A9C0 A9E5-A9E5 AA29-AA36 AA43-AA43 AA4C-AA4D AA7B-AA7D "
    "AAB0-AAB0 AAB2-AAB4 AAB7-AAB8 AABE-AABF AAC1-AAC1 AAEB-AAEF AAF5-AAF6 ABE3-ABEA ABEC-ABED "
    "FB1E-FB1E FE00-FE0F FE20-FE2F FEFF-FEFF FFA0-FFA0 FFF0-FFFB 101FD-101FD 102E0-102E0 10376-1037A "
    "10A01-10A03 10A05-10A06 10A0C-10A0F 10A38-10A3A 10A3F-10A3F 10AE5-10AE6 10D24-10D27 10D69-10D6D 10EAB-10EAC "
    "10EFA-10EFF 10F46-10F50 10F82-10F85 11000-11002 11038-11046 11070-11070 11073-11074 1107F-11082 110B0-110BA "
    "110BD-110BD 110C2-110C2 110CD-110CD 11100-11102 11127-11134 11145-11146 11173-11173 11180-11182 111B3-111C0 "
    "111C9-111CC 111CE-111CF 1122C-11237 1123E-1123E 11241-11241 112DF-112EA 11300-11303 1133B-1133C 1133E-11344 "
    "11347-11348 1134B-1134D 11357-11357 11362-11363 11366-1136C 11370-11374 113B8-113C0 113C2-113C2 113C5-113C5 "
    "113C7-113CA 113CC-113D0 113D2-113D2 113E1-113E2 11435-11446 1145E-1145E 114B0-114C3 115AF-115B5 115B8-115C0 "
    "115DC-115DD 11630-11640 116AB-116B7 1171D-1172B 1182C-1183A 11930-11935 11937-11938 1193B-1193E 11940-11940 "
    "11942-11943 119D1-119D7 119DA-119E0 119E4-119E4 11A01-11A0A 11A33-11A39 11A3B-11A3E 11A47-11A47 11A51-11A5B "
    "11A8A-11A99 11B60-11B67 11C2F-11C36 11C38-11C3F 11C92-11CA7 11CA9-11CB6 11D31-11D36 11D3A-11D3A 11D3C-11D3D "
    "11D3F-11D45 11D47-11D47 11D8A-11D8E 11D90-11D91 11D93-11D97 11EF3-11EF6 11F00-11F01 11F03-11F03 11F34-11F3A "
    "11F3E-11F42 11F5A-11F5A 13430-13440 13447-13455 1611E-1612F 16AF0-16AF4 16B30-16B36 16F4F-16F4F 16F51-16F87 "
    "16F8F-16F92 16FE4-16FE4 16FF0-16FF1 1BC9D-1BC9E 1BCA0-1BCA3 1CF00-1CF2D 1CF30-1CF46 1D165-1D169 1D16D-1D182 "
    "1D185-1D18B 1D1AA-1D1AD 1D242-1D244 1DA00-1DA36 1DA3B-1DA6C 1DA75-1DA75 1DA84-1DA84 1DA9B-1DA9F 1DAA1-1DAAF "
    "1E000-1E006 1E008-1E018 1E01B-1E021 1E023-1E024 1E026-1E02A 1E08F-1E08F 1E130-1E136 1E2AE-1E2AE 1E2EC-1E2EF "
    "1E4EC-1E4EF 1E5EE-1E5EF 1E6E3-1E6E3 1E6E6-1E6E6 1E6EE-1E6EF 1E6F5-1E6F5 1E8D0-1E8D6 1E944-1E94A E0000-E0FFF"
)
FOLD_DROPPED_CODES = frozenset(
    code
    for span in _TOKEN_VIEW_DROPPED_RANGES.split()
    for code in range(int(span.split("-")[0], 16), int(span.split("-")[1], 16) + 1)
)


def _fold_piece(ch: str) -> str:
    """What one character of `text` contributes to `fold_marks(text)`."""
    kept = "".join(c for c in unicodedata.normalize("NFKD", ch) if ord(c) not in FOLD_DROPPED_CODES)
    return unicodedata.normalize("NFKC", kept)


def fold_marks(text: str) -> str:
    """`text` as a marker check should read it, one character at a time:
    each character decomposed under NFKD, with the FOLD_DROPPED_CODES
    characters dropped, then recomposed under NFKC. A character and its
    compatibility forms read the same here, and marks, format characters,
    controls and default-ignorables read as nothing. Because it works per
    character, a sequence that only composes under NFKC as a whole (Hangul
    jamo, say) is not joined: callers that want that normalise the whole
    text with NFKC first, as the collectors' sanitize_cell does."""
    return "".join(_fold_piece(ch) for ch in text or "")


def sub_folded(pattern: re.Pattern[str], replacement: str, text: str) -> str:
    """`text` with the spans `pattern` matches in `fold_marks(text)`
    replaced, and every other character left as written.

    A match in the folded view maps back to the characters of `text` it was
    read from, together with any dropped characters, other than whitespace,
    that directly follow its last one (a mark on its last letter, say). Only
    those spans are replaced, so a token spelled with marks or lookalike
    forms is replaced like the plain one while the rest of the text keeps
    its accents and forms.

    Limits, none of which a pattern over NFKC text meets: an empty match is
    skipped; a match that starts on a character an earlier match already
    replaced is skipped; and a match that covers only part of a character
    that folds to several (a ligature, say) replaces that whole character.
    `\b` and lookarounds see the folded view's word boundaries."""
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
        while end < len(text) and not view[end] and not text[end].isspace():
            end += 1
        out.append(text[cursor:start])
        out.append(replacement)
        cursor = end
    out.append(text[cursor:])
    return "".join(out)
