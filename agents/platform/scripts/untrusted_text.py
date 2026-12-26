"""One filter for untrusted text bound for the model: control, zero-width and bidi characters out.

It also holds the marker check's view (`fold_marks`, `sub_folded`): a pattern
matched on the text with marks, format characters, controls,
default-ignorables, private-use and unassigned code points read past,
replacing only the matched span. The fleet-audit collectors' sanitize_cell
uses it for the CLEAN_AUDIT_STOP marker.

The set is the strictest the three callers used; it is not a complete list of every
invisible code point (lone surrogates and noncharacters pass).

Pod logs, issue text and memory text all reach the same model. A character class
stripped on one path and not another is a hole in whichever path forgot, so the
classes live here once. The module has no third-party imports, so the sandbox
scripts and the plugins can import it as it is.
"""

import bisect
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



# The characters a marker check reads past, as merged ranges from Unicode
# 17.0.0: every code point in the categories Mn (nonspacing marks), Mc
# (spacing marks), Me (enclosing marks), Cf (format characters), Cc
# (controls) and Co (private use), every unassigned code point (Cn), every
# code point with the Default_Ignorable_Code_Point property, and U+2800.
# 806 ranges, 954981 code points. The set is a literal table, not this
# interpreter's unicodedata, so which characters are dropped doesn't depend on
# the runtime's Unicode version (the NFKD/NFKC steps around it still use the
# runtime's data). The tests hold the table's count and SHA-256 (over the
# "%04X-%04X\n" lines), fail when the runtime knows a member of
# FOLD_DROPPED_CATEGORIES the table lacks (Cn is left out of that check: a
# newer Unicode assigns code points, so it only shrinks), and fail when the
# runtime puts a table member in another assigned category the definition
# doesn't name there (only U+115F, U+1160, U+3164, U+FFA0 and U+2800 are):
# that is how a newer Unicode assigning an unassigned code point shows. At
# every Unicode version. To regenerate, run
# this Go program (`go run main.go`) on a toolchain with the newer Unicode,
# check it against that version's DerivedGeneralCategory.txt and
# DerivedCoreProperties.txt, and paste its ranges:
#
#   // Prints the token view's dropped set as merged ranges, from this Go
#   // toolchain's Unicode tables: every code point in Mn, Me, Mc, Cf, Cc or Co,
#   // every unassigned code point (Cn: in no category), every
#   // Default_Ignorable_Code_Point, and U+2800. Go has no DICP table; DICP is
#   // Other_Default_Ignorable_Code_Point + Cf + Variation_Selector minus
#   // White_Space, U+FFF9-FFFB, U+13430-13440 and Prepended_Concatenation_Mark
#   // (DerivedCoreProperties.txt), all of whose additions the sets below already
#   // hold except Other_Default_Ignorable_Code_Point, so the union is the same.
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
#   	tabs := []*unicode.RangeTable{unicode.Mn, unicode.Me, unicode.Mc, unicode.Cf, unicode.Cc, unicode.Co, unicode.Other_Default_Ignorable_Code_Point}
#   	// Go's unicode.C also holds unassigned code points, so assigned names the C subcategories.
#   	assigned := []*unicode.RangeTable{unicode.L, unicode.M, unicode.N, unicode.P, unicode.S, unicode.Z, unicode.Cc, unicode.Cf, unicode.Co, unicode.Cs}
#   	var ranges [][2]rune
#   	n := 0
#   	for r := rune(0); r <= unicode.MaxRune; r++ {
#   		if unicode.In(r, tabs...) || !unicode.In(r, assigned...) || r == 0x2800 {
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
FOLD_DROPPED_CATEGORIES = frozenset({"Mn", "Mc", "Me", "Cf", "Cc", "Co"})
_TOKEN_VIEW_DROPPED_RANGES = (
    "0000-001F 007F-009F 00AD-00AD 0300-036F 0378-0379 0380-0383 038B-038B 038D-038D 03A2-03A2 "
    "0483-0489 0530-0530 0557-0558 058B-058C 0590-05BD 05BF-05BF 05C1-05C2 05C4-05C5 05C7-05CF "
    "05EB-05EE 05F5-0605 0610-061A 061C-061C 064B-065F 0670-0670 06D6-06DD 06DF-06E4 06E7-06E8 "
    "06EA-06ED 070E-070F 0711-0711 0730-074C 07A6-07B0 07B2-07BF 07EB-07F3 07FB-07FD 0816-0819 "
    "081B-0823 0825-0827 0829-082F 083F-083F 0859-085D 085F-085F 086B-086F 0890-089F 08CA-0903 "
    "093A-093C 093E-094F 0951-0957 0962-0963 0981-0984 098D-098E 0991-0992 09A9-09A9 09B1-09B1 "
    "09B3-09B5 09BA-09BC 09BE-09CD 09CF-09DB 09DE-09DE 09E2-09E5 09FE-0A04 0A0B-0A0E 0A11-0A12 "
    "0A29-0A29 0A31-0A31 0A34-0A34 0A37-0A37 0A3A-0A58 0A5D-0A5D 0A5F-0A65 0A70-0A71 0A75-0A75 "
    "0A77-0A84 0A8E-0A8E 0A92-0A92 0AA9-0AA9 0AB1-0AB1 0AB4-0AB4 0ABA-0ABC 0ABE-0ACF 0AD1-0ADF "
    "0AE2-0AE5 0AF2-0AF8 0AFA-0B04 0B0D-0B0E 0B11-0B12 0B29-0B29 0B31-0B31 0B34-0B34 0B3A-0B3C "
    "0B3E-0B5B 0B5E-0B5E 0B62-0B65 0B78-0B82 0B84-0B84 0B8B-0B8D 0B91-0B91 0B96-0B98 0B9B-0B9B "
    "0B9D-0B9D 0BA0-0BA2 0BA5-0BA7 0BAB-0BAD 0BBA-0BCF 0BD1-0BE5 0BFB-0C04 0C0D-0C0D 0C11-0C11 "
    "0C29-0C29 0C3A-0C3C 0C3E-0C57 0C5B-0C5B 0C5E-0C5F 0C62-0C65 0C70-0C76 0C81-0C83 0C8D-0C8D "
    "0C91-0C91 0CA9-0CA9 0CB4-0CB4 0CBA-0CBC 0CBE-0CDB 0CDF-0CDF 0CE2-0CE5 0CF0-0CF0 0CF3-0D03 "
    "0D0D-0D0D 0D11-0D11 0D3B-0D3C 0D3E-0D4D 0D50-0D53 0D57-0D57 0D62-0D65 0D80-0D84 0D97-0D99 "
    "0DB2-0DB2 0DBC-0DBC 0DBE-0DBF 0DC7-0DE5 0DF0-0DF3 0DF5-0E00 0E31-0E31 0E34-0E3E 0E47-0E4E "
    "0E5C-0E80 0E83-0E83 0E85-0E85 0E8B-0E8B 0EA4-0EA4 0EA6-0EA6 0EB1-0EB1 0EB4-0EBC 0EBE-0EBF "
    "0EC5-0EC5 0EC7-0ECF 0EDA-0EDB 0EE0-0EFF 0F18-0F19 0F35-0F35 0F37-0F37 0F39-0F39 0F3E-0F3F "
    "0F48-0F48 0F6D-0F84 0F86-0F87 0F8D-0FBD 0FC6-0FC6 0FCD-0FCD 0FDB-0FFF 102B-103E 1056-1059 "
    "105E-1060 1062-1064 1067-106D 1071-1074 1082-108D 108F-108F 109A-109D 10C6-10C6 10C8-10CC "
    "10CE-10CF 115F-1160 1249-1249 124E-124F 1257-1257 1259-1259 125E-125F 1289-1289 128E-128F "
    "12B1-12B1 12B6-12B7 12BF-12BF 12C1-12C1 12C6-12C7 12D7-12D7 1311-1311 1316-1317 135B-135F "
    "137D-137F 139A-139F 13F6-13F7 13FE-13FF 169D-169F 16F9-16FF 1712-171E 1732-1734 1737-173F "
    "1752-175F 176D-176D 1771-177F 17B4-17D3 17DD-17DF 17EA-17EF 17FA-17FF 180B-180F 181A-181F "
    "1879-187F 1885-1886 18A9-18A9 18AB-18AF 18F6-18FF 191F-193F 1941-1943 196E-196F 1975-197F "
    "19AC-19AF 19CA-19CF 19DB-19DD 1A17-1A1D 1A55-1A7F 1A8A-1A8F 1A9A-1A9F 1AAE-1B04 1B34-1B44 "
    "1B4D-1B4D 1B6B-1B73 1B80-1B82 1BA1-1BAD 1BE6-1BFB 1C24-1C3A 1C4A-1C4C 1C8B-1C8F 1CBB-1CBC "
    "1CC8-1CD2 1CD4-1CE8 1CED-1CED 1CF4-1CF4 1CF7-1CF9 1CFB-1CFF 1DC0-1DFF 1F16-1F17 1F1E-1F1F "
    "1F46-1F47 1F4E-1F4F 1F58-1F58 1F5A-1F5A 1F5C-1F5C 1F5E-1F5E 1F7E-1F7F 1FB5-1FB5 1FC5-1FC5 "
    "1FD4-1FD5 1FDC-1FDC 1FF0-1FF1 1FF5-1FF5 1FFF-1FFF 200B-200F 202A-202E 2060-206F 2072-2073 "
    "208F-208F 209D-209F 20C2-20FF 218C-218F 242A-243F 244B-245F 2800-2800 2B74-2B75 2CEF-2CF1 "
    "2CF4-2CF8 2D26-2D26 2D28-2D2C 2D2E-2D2F 2D68-2D6E 2D71-2D7F 2D97-2D9F 2DA7-2DA7 2DAF-2DAF "
    "2DB7-2DB7 2DBF-2DBF 2DC7-2DC7 2DCF-2DCF 2DD7-2DD7 2DDF-2DFF 2E5E-2E7F 2E9A-2E9A 2EF4-2EFF "
    "2FD6-2FEF 302A-302F 3040-3040 3097-309A 3100-3104 3130-3130 3164-3164 318F-318F 31E6-31EE "
    "321F-321F A48D-A48F A4C7-A4CF A62C-A63F A66F-A672 A674-A67D A69E-A69F A6F0-A6F1 A6F8-A6FF "
    "A7DD-A7F0 A802-A802 A806-A806 A80B-A80B A823-A827 A82C-A82F A83A-A83F A878-A881 A8B4-A8CD "
    "A8DA-A8F1 A8FF-A8FF A926-A92D A947-A95E A97D-A983 A9B3-A9C0 A9CE-A9CE A9DA-A9DD A9E5-A9E5 "
    "A9FF-A9FF AA29-AA3F AA43-AA43 AA4C-AA4F AA5A-AA5B AA7B-AA7D AAB0-AAB0 AAB2-AAB4 AAB7-AAB8 "
    "AABE-AABF AAC1-AAC1 AAC3-AADA AAEB-AAEF AAF5-AB00 AB07-AB08 AB0F-AB10 AB17-AB1F AB27-AB27 "
    "AB2F-AB2F AB6C-AB6F ABE3-ABEA ABEC-ABEF ABFA-ABFF D7A4-D7AF D7C7-D7CA D7FC-D7FF E000-F8FF "
    "FA6E-FA6F FADA-FAFF FB07-FB12 FB18-FB1C FB1E-FB1E FB37-FB37 FB3D-FB3D FB3F-FB3F FB42-FB42 "
    "FB45-FB45 FDD0-FDEF FE00-FE0F FE1A-FE2F FE53-FE53 FE67-FE67 FE6C-FE6F FE75-FE75 FEFD-FF00 "
    "FFA0-FFA0 FFBF-FFC1 FFC8-FFC9 FFD0-FFD1 FFD8-FFD9 FFDD-FFDF FFE7-FFE7 FFEF-FFFB FFFE-FFFF "
    "1000C-1000C 10027-10027 1003B-1003B 1003E-1003E 1004E-1004F 1005E-1007F 100FB-100FF 10103-10106 10134-10136 "
    "1018F-1018F 1019D-1019F 101A1-101CF 101FD-1027F 1029D-1029F 102D1-102E0 102FC-102FF 10324-1032C 1034B-1034F "
    "10376-1037F 1039E-1039E 103C4-103C7 103D6-103FF 1049E-1049F 104AA-104AF 104D4-104D7 104FC-104FF 10528-1052F "
    "10564-1056E 1057B-1057B 1058B-1058B 10593-10593 10596-10596 105A2-105A2 105B2-105B2 105BA-105BA 105BD-105BF "
    "105F4-105FF 10737-1073F 10756-1075F 10768-1077F 10786-10786 107B1-107B1 107BB-107FF 10806-10807 10809-10809 "
    "10836-10836 10839-1083B 1083D-1083E 10856-10856 1089F-108A6 108B0-108DF 108F3-108F3 108F6-108FA 1091C-1091E "
    "1093A-1093E 1095A-1097F 109B8-109BB 109D0-109D1 10A01-10A0F 10A14-10A14 10A18-10A18 10A36-10A3F 10A49-10A4F "
    "10A59-10A5F 10AA0-10ABF 10AE5-10AEA 10AF7-10AFF 10B36-10B38 10B56-10B57 10B73-10B77 10B92-10B98 10B9D-10BA8 "
    "10BB0-10BFF 10C49-10C7F 10CB3-10CBF 10CF3-10CF9 10D24-10D2F 10D3A-10D3F 10D66-10D6D 10D86-10D8D 10D90-10E5F "
    "10E7F-10E7F 10EAA-10EAC 10EAE-10EAF 10EB2-10EC1 10EC8-10ECF 10ED9-10EFF 10F28-10F2F 10F46-10F50 10F5A-10F6F "
    "10F82-10F85 10F8A-10FAF 10FCC-10FDF 10FF7-11002 11038-11046 1104E-11051 11070-11070 11073-11074 11076-11082 "
    "110B0-110BA 110BD-110BD 110C2-110CF 110E9-110EF 110FA-11102 11127-11135 11145-11146 11148-1114F 11173-11173 "
    "11177-11182 111B3-111C0 111C9-111CC 111CE-111CF 111E0-111E0 111F5-111FF 11212-11212 1122C-11237 1123E-1123E "
    "11241-1127F 11287-11287 11289-11289 1128E-1128E 1129E-1129E 112AA-112AF 112DF-112EF 112FA-11304 1130D-1130E "
    "11311-11312 11329-11329 11331-11331 11334-11334 1133A-1133C 1133E-1134F 11351-1135C 11362-1137F 1138A-1138A "
    "1138C-1138D 1138F-1138F 113B6-113B6 113B8-113D0 113D2-113D2 113D6-113D6 113D9-113FF 11435-11446 1145C-1145C "
    "1145E-1145E 11462-1147F 114B0-114C3 114C8-114CF 114DA-1157F 115AF-115C0 115DC-115FF 11630-11640 11645-1164F "
    "1165A-1165F 1166D-1167F 116AB-116B7 116BA-116BF 116CA-116CF 116E4-116FF 1171B-1172F 11747-117FF 1182C-1183A "
    "1183C-1189F 118F3-118FE 11907-11908 1190A-1190B 11914-11914 11917-11917 11930-1193E 11940-11940 11942-11943 "
    "11947-1194F 1195A-1199F 119A8-119A9 119D1-119E0 119E4-119FF 11A01-11A0A 11A33-11A39 11A3B-11A3E 11A47-11A4F "
    "11A51-11A5B 11A8A-11A99 11AA3-11AAF 11AF9-11AFF 11B0A-11BBF 11BE2-11BEF 11BFA-11BFF 11C09-11C09 11C2F-11C3F "
    "11C46-11C4F 11C6D-11C6F 11C90-11CFF 11D07-11D07 11D0A-11D0A 11D31-11D45 11D47-11D4F 11D5A-11D5F 11D66-11D66 "
    "11D69-11D69 11D8A-11D97 11D99-11D9F 11DAA-11DAF 11DDC-11DDF 11DEA-11EDF 11EF3-11EF6 11EF9-11F01 11F03-11F03 "
    "11F11-11F11 11F34-11F42 11F5A-11FAF 11FB1-11FBF 11FF2-11FFE 1239A-123FF 1246F-1246F 12475-1247F 12544-12F8F "
    "12FF3-12FFF 13430-13440 13447-1345F 143FB-143FF 14647-160FF 1611E-1612F 1613A-167FF 16A39-16A3F 16A5F-16A5F "
    "16A6A-16A6D 16ABF-16ABF 16ACA-16ACF 16AEE-16AF4 16AF6-16AFF 16B30-16B36 16B46-16B4F 16B5A-16B5A 16B62-16B62 "
    "16B78-16B7C 16B90-16D3F 16D7A-16E3F 16E9B-16E9F 16EB9-16EBA 16ED4-16EFF 16F4B-16F4F 16F51-16F92 16FA0-16FDF "
    "16FE4-16FF1 16FF7-16FFF 18CD6-18CFE 18D1F-18D7F 18DF3-1AFEF 1AFF4-1AFF4 1AFFC-1AFFC 1AFFF-1AFFF 1B123-1B131 "
    "1B133-1B14F 1B153-1B154 1B156-1B163 1B168-1B16F 1B2FC-1BBFF 1BC6B-1BC6F 1BC7D-1BC7F 1BC89-1BC8F 1BC9A-1BC9B "
    "1BC9D-1BC9E 1BCA0-1CBFF 1CCFD-1CCFF 1CEB4-1CEB9 1CED1-1CEDF 1CEF1-1CF4F 1CFC4-1CFFF 1D0F6-1D0FF 1D127-1D128 "
    "1D165-1D169 1D16D-1D182 1D185-1D18B 1D1AA-1D1AD 1D1EB-1D1FF 1D242-1D244 1D246-1D2BF 1D2D4-1D2DF 1D2F4-1D2FF "
    "1D357-1D35F 1D379-1D3FF 1D455-1D455 1D49D-1D49D 1D4A0-1D4A1 1D4A3-1D4A4 1D4A7-1D4A8 1D4AD-1D4AD 1D4BA-1D4BA "
    "1D4BC-1D4BC 1D4C4-1D4C4 1D506-1D506 1D50B-1D50C 1D515-1D515 1D51D-1D51D 1D53A-1D53A 1D53F-1D53F 1D545-1D545 "
    "1D547-1D549 1D551-1D551 1D6A6-1D6A7 1D7CC-1D7CD 1DA00-1DA36 1DA3B-1DA6C 1DA75-1DA75 1DA84-1DA84 1DA8C-1DEFF "
    "1DF1F-1DF24 1DF2B-1E02F 1E06E-1E0FF 1E12D-1E136 1E13E-1E13F 1E14A-1E14D 1E150-1E28F 1E2AE-1E2BF 1E2EC-1E2EF "
    "1E2FA-1E2FE 1E300-1E4CF 1E4EC-1E4EF 1E4FA-1E5CF 1E5EE-1E5EF 1E5FB-1E5FE 1E600-1E6BF 1E6DF-1E6DF 1E6E3-1E6E3 "
    "1E6E6-1E6E6 1E6EE-1E6EF 1E6F5-1E6FD 1E700-1E7DF 1E7E7-1E7E7 1E7EC-1E7EC 1E7EF-1E7EF 1E7FF-1E7FF 1E8C5-1E8C6 "
    "1E8D0-1E8FF 1E944-1E94A 1E94C-1E94F 1E95A-1E95D 1E960-1EC70 1ECB5-1ED00 1ED3E-1EDFF 1EE04-1EE04 1EE20-1EE20 "
    "1EE23-1EE23 1EE25-1EE26 1EE28-1EE28 1EE33-1EE33 1EE38-1EE38 1EE3A-1EE3A 1EE3C-1EE41 1EE43-1EE46 1EE48-1EE48 "
    "1EE4A-1EE4A 1EE4C-1EE4C 1EE50-1EE50 1EE53-1EE53 1EE55-1EE56 1EE58-1EE58 1EE5A-1EE5A 1EE5C-1EE5C 1EE5E-1EE5E "
    "1EE60-1EE60 1EE63-1EE63 1EE65-1EE66 1EE6B-1EE6B 1EE73-1EE73 1EE78-1EE78 1EE7D-1EE7D 1EE7F-1EE7F 1EE8A-1EE8A "
    "1EE9C-1EEA0 1EEA4-1EEA4 1EEAA-1EEAA 1EEBC-1EEEF 1EEF2-1EFFF 1F02C-1F02F 1F094-1F09F 1F0AF-1F0B0 1F0C0-1F0C0 "
    "1F0D0-1F0D0 1F0F6-1F0FF 1F1AE-1F1E5 1F203-1F20F 1F23C-1F23F 1F249-1F24F 1F252-1F25F 1F266-1F2FF 1F6D9-1F6DB "
    "1F6ED-1F6EF 1F6FD-1F6FF 1F7DA-1F7DF 1F7EC-1F7EF 1F7F1-1F7FF 1F80C-1F80F 1F848-1F84F 1F85A-1F85F 1F888-1F88F "
    "1F8AE-1F8AF 1F8BC-1F8BF 1F8C2-1F8CF 1F8D9-1F8FF 1FA58-1FA5F 1FA6E-1FA6F 1FA7D-1FA7F 1FA8B-1FA8D 1FAC7-1FAC7 "
    "1FAC9-1FACC 1FADD-1FADE 1FAEB-1FAEE 1FAF9-1FAFF 1FB93-1FB93 1FBFB-1FFFF 2A6E0-2A6FF 2B81E-2B81F 2CEAE-2CEAF "
    "2EBE1-2EBEF 2EE5E-2F7FF 2FA1E-2FFFF 3134B-3134F 3347A-10FFFF"
)


class _CodeRanges:
    """A set of code points held as sorted, merged ranges: `in` is a binary search."""

    def __init__(self, spans: str) -> None:
        pairs = [tuple(int(end, 16) for end in span.split("-")) for span in spans.split()]
        self._starts = [first for first, _ in pairs]
        self._ends = [last for _, last in pairs]

    def __contains__(self, code: object) -> bool:
        if not isinstance(code, int):
            return False
        index = bisect.bisect_right(self._starts, code) - 1
        return index >= 0 and code <= self._ends[index]

    def __len__(self) -> int:
        return sum(last - first + 1 for first, last in zip(self._starts, self._ends))


FOLD_DROPPED_CODES = _CodeRanges(_TOKEN_VIEW_DROPPED_RANGES)


def _fold_piece(ch: str) -> str:
    """What one character of `text` contributes to `fold_marks(text)`."""
    kept = "".join(c for c in unicodedata.normalize("NFKD", ch) if ord(c) not in FOLD_DROPPED_CODES)
    return unicodedata.normalize("NFKC", kept)


def fold_marks(text: str) -> str:
    """`text` as a marker check should read it, one character at a time:
    each character decomposed under NFKD, with the FOLD_DROPPED_CODES
    characters dropped, then recomposed under NFKC. A character and its
    compatibility forms read the same here, and marks, format characters,
    controls, default-ignorables, private-use and unassigned code points read as nothing. Because it works per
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
