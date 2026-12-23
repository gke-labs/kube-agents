"""The bus's and the operator's copies of heldConfigTampered stay identical.

a2a/lib/held.go and k8s-operator/internal/controller/agentprofile_durables.go
both define heldConfigTampered because neither Go module imports the other.
Drift is asymmetric: if the operator drops or misses a check the dispatcher
enforces, it adopts a consumer the dispatcher refuses to bind; if the bus
drops or misses a check, SubscribeHeld and EnsureHeldConsumer stop rejecting
that tampered setting.

This test extracts func heldConfigTampered from each file with a lexer-aware,
brace-balanced scan and requires the two declarations (signature through
closing brace) to match byte for byte. The leading doc comments sit outside
the extracted slice because each explains its own module's caller.
"""

from __future__ import annotations

import pathlib
import re
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BUS_REL = "a2a/lib/held.go"
_OPERATOR_REL = "k8s-operator/internal/controller/agentprofile_durables.go"
_BUS_COPY = _REPO_ROOT / _BUS_REL
_OPERATOR_COPY = _REPO_ROOT / _OPERATOR_REL
_FUNCTION_NAME = "heldConfigTampered"
_ENCODING = "utf-8"

_SPACE = " "
_NEWLINE = "\n"
_UNDERSCORE = "_"
_LINE_COMMENT = "//"
_BLOCK_COMMENT_OPEN = "/*"
_BLOCK_COMMENT_CLOSE = "*/"
_RAW_QUOTE = "`"
_ESCAPE = "\\"
# A backslash plus the single character it escapes in Go strings and runes.
_ESCAPE_STEP = 2
_DELIMITED_KINDS = {
    '"': "string literal",
    "'": "rune literal",
}
_BRACE_OPEN = "{"
_BRACE_CLOSE = "}"
_GROUP_OPEN = frozenset({"(", "["})
_GROUP_CLOSE = frozenset({")", "]"})
_CLOSE_DELIMITERS = frozenset({")", "]", "}"})
_SEMICOLON = ";"
# Go keywords that may appear at the end of a line inside a function signature
# without triggering automatic semicolon insertion.
_TYPE_PREFIX_KEYWORDS = frozenset({"chan", "func", "interface", "map", "struct"})
_NON_NEWLINE_RE = re.compile(r"[^\n]")
_TYPE_LITERAL_RE = re.compile(r"\b(?:struct|interface)\s*$")
_TRAILING_TOKEN_RE = re.compile(r"(\w+|\S)\s*$")
_FUNC_DECL_TEMPLATE = r"\bfunc\s+{name}\s*(?=[\(\[])"


def _blank_preserving_newlines(segment: str) -> str:
    """Replace every character except newlines with a space, keeping offsets intact."""
    return _NON_NEWLINE_RE.sub(_SPACE, segment)


def _mask_go_non_code(source: str, label: str) -> str:
    """Return a same-length copy of Go source with comments, strings, and runes blanked."""
    masked: list[str] = []
    index = 0
    length = len(source)
    while index < length:
        if source.startswith(_LINE_COMMENT, index):
            end = source.find(_NEWLINE, index + len(_LINE_COMMENT))
            if end < 0:
                masked.append(_SPACE * (length - index))
                break
            masked.append(_SPACE * (end - index))
            masked.append(_NEWLINE)
            index = end + 1
            continue
        if source.startswith(_BLOCK_COMMENT_OPEN, index):
            close = source.find(_BLOCK_COMMENT_CLOSE, index + len(_BLOCK_COMMENT_OPEN))
            if close < 0:
                raise AssertionError(f"{label}: unclosed block comment")
            end = close + len(_BLOCK_COMMENT_CLOSE)
            masked.append(_blank_preserving_newlines(source[index:end]))
            index = end
            continue
        char = source[index]
        if char == _RAW_QUOTE:
            close = source.find(_RAW_QUOTE, index + 1)
            if close < 0:
                raise AssertionError(f"{label}: unclosed raw string literal")
            end = close + 1
            masked.append(_blank_preserving_newlines(source[index:end]))
            index = end
            continue
        if char in _DELIMITED_KINDS:
            kind = _DELIMITED_KINDS[char]
            masked.append(_SPACE)
            index += 1
            while index < length and source[index] != char:
                if source[index] == _NEWLINE:
                    raise AssertionError(f"{label}: unclosed {kind}")
                if source[index] == _ESCAPE:
                    if index + 1 >= length or source[index + 1] == _NEWLINE:
                        raise AssertionError(f"{label}: unclosed {kind}")
                    masked.extend((_SPACE, _SPACE))
                    index += _ESCAPE_STEP
                    continue
                masked.append(_SPACE)
                index += 1
            if index >= length:
                raise AssertionError(f"{label}: unclosed {kind}")
            masked.append(_SPACE)
            index += 1
            continue
        masked.append(char)
        index += 1
    return "".join(masked)


def _matching_brace(masked: str, open_index: int, label: str, description: str) -> int:
    """Return the index of the brace matching masked[open_index]."""
    depth = 0
    for index in range(open_index, len(masked)):
        char = masked[index]
        if char == _BRACE_OPEN:
            depth += 1
        elif char == _BRACE_CLOSE:
            depth -= 1
            if depth == 0:
                return index
    raise AssertionError(f"{label}: {description} is unclosed")


def _ends_signature_line(prefix: str) -> bool:
    """Whether a newline after prefix triggers Go automatic semicolon insertion."""
    match = _TRAILING_TOKEN_RE.search(prefix)
    if match is None:
        return False
    tail = match.group(1)
    if tail in _CLOSE_DELIMITERS:
        return True
    return (tail[0].isalpha() or tail[0] == _UNDERSCORE) and tail not in _TYPE_PREFIX_KEYWORDS


def _find_body_open(masked: str, decl_start: int, sig_start: int, name: str, label: str) -> int:
    """Return the index of the `{` opening func `name`'s body."""
    group_depth = 0
    index = sig_start
    length = len(masked)
    while index < length:
        char = masked[index]
        if char in _GROUP_OPEN:
            group_depth += 1
        elif char in _GROUP_CLOSE:
            group_depth -= 1
            if group_depth < 0:
                raise AssertionError(f"{label}: func {name} has unmatched {char!r}")
        elif group_depth == 0:
            if char == _BRACE_OPEN:
                if _TYPE_LITERAL_RE.search(masked[decl_start:index]) is not None:
                    index = _matching_brace(masked, index, label, f"type in func {name}") + 1
                    continue
                return index
            if char == _SEMICOLON or (char == _NEWLINE and _ends_signature_line(masked[decl_start:index])):
                raise AssertionError(f"{label}: func {name} has no body")
        index += 1
    raise AssertionError(f"{label}: func {name} has no body")


def extract_go_function(source: str, name: str, label: str) -> str:
    """Extract top-level Go `func <name>` from `func` through its closing `}`."""
    masked = _mask_go_non_code(source, label)
    decl_re = re.compile(_FUNC_DECL_TEMPLATE.format(name=re.escape(name)))
    matches = list(decl_re.finditer(masked))
    if not matches:
        raise AssertionError(f"{label} does not declare func {name}")
    if len(matches) > 1:
        raise AssertionError(f"{label} declares func {name} {len(matches)} times")
    match = matches[0]
    body_open = _find_body_open(masked, match.start(), match.end(), name, label)
    body_close = _matching_brace(masked, body_open, label, f"func {name}")
    return source[match.start() : body_close + 1]


def _read_source(path: pathlib.Path) -> str:
    """Read a Go source file as UTF-8 without translating CR or CRLF."""
    with path.open(encoding=_ENCODING, newline="") as handle:
        return handle.read()


class HeldConfigTamperedParityTest(unittest.TestCase):
    maxDiff = None

    def test_both_copies_match_byte_for_byte(self) -> None:
        bus_fn = extract_go_function(_read_source(_BUS_COPY), _FUNCTION_NAME, _BUS_REL)
        operator_fn = extract_go_function(_read_source(_OPERATOR_COPY), _FUNCTION_NAME, _OPERATOR_REL)
        self.assertEqual(
            bus_fn,
            operator_fn,
            f"{_FUNCTION_NAME} differs between {_BUS_REL} and {_OPERATOR_REL}: update both copies "
            "so the operator and dispatcher reject the exact same tampered consumer configs",
        )

    def test_disk_reads_preserve_cr_and_crlf(self) -> None:
        lf_src = f'package p\nfunc {_FUNCTION_NAME}() string {{\n\treturn ""\n}}\n'.encode(_ENCODING)
        crlf_src = lf_src.replace(b"\n", b"\r\n")
        bare_cr_src = (
            f'package p\n// note\rfunc {_FUNCTION_NAME}() string {{ return "decoy" }}\n'
            f'var s = "a\rb"\nfunc {_FUNCTION_NAME}() string {{ return "ok" }}\r\n'
        ).encode(_ENCODING)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            lf_path = root / "lf.go"
            crlf_path = root / "crlf.go"
            cr_path = root / "cr.go"
            lf_path.write_bytes(lf_src)
            crlf_path.write_bytes(crlf_src)
            cr_path.write_bytes(bare_cr_src)
            with (
                mock.patch.dict(globals(), {"_BUS_COPY": lf_path, "_OPERATOR_COPY": crlf_path}),
                self.assertRaisesRegex(AssertionError, "differs between"),
            ):
                self.test_both_copies_match_byte_for_byte()
            with mock.patch.dict(globals(), {"_BUS_COPY": cr_path, "_OPERATOR_COPY": cr_path}):
                self.test_both_copies_match_byte_for_byte()

    def test_one_token_and_comment_mutations_fail_while_doc_comment_may_differ(self) -> None:
        source = _read_source(_BUS_COPY)
        original = extract_go_function(source, _FUNCTION_NAME, _BUS_REL)
        for old, new in (
            ("cc.MaxDeliver > 0", "cc.MaxDeliver >= 0"),
            ("case cc.MemoryStorage:", "case !cc.MemoryStorage:"),
            ("cc jetstream.ConsumerConfig", "cfg jetstream.ConsumerConfig"),
            ('return ""\n}', 'return "" // drift\n}'),
        ):
            with self.subTest(old=old, new=new):
                mutated_fn = original.replace(old, new, 1)
                self.assertNotEqual(original, mutated_fn)
                mutated_source = source.replace(original, mutated_fn, 1)
                self.assertNotEqual(
                    original,
                    extract_go_function(mutated_source, _FUNCTION_NAME, _BUS_REL),
                )
        recommented = source.replace(f"func {_FUNCTION_NAME}(", f"// caller-specific note\nfunc {_FUNCTION_NAME}(", 1)
        self.assertNotEqual(source, recommented)
        self.assertEqual(original, extract_go_function(recommented, _FUNCTION_NAME, _BUS_REL))

    def test_brace_matching_ignores_strings_runes_and_comments(self) -> None:
        expected = "\n".join(
            (
                f"func {_FUNCTION_NAME}(s string, r rune) string {{",
                '\t_ = "close } inside string"',
                '\t_ = "escaped quote \\"} inside string"',
                '\tif s == "\\\\" { return "ok\\\\" }',
                "\t_ = `raw string with",
                "}",
                "and trailing backslash \\`",
                "\tif r == '}' || r == '\\'' || r == '\\\\' { return \"}\" }",
                "\t// closing } inside line comment",
                "\t/*",
                "}",
                "\t*/",
                '\treturn "tail" // trailing }',
                "}",
            )
        )
        source = "\n".join(
            (
                "package p",
                f"// func {_FUNCTION_NAME}() string {{ return \"line comment\" }}",
                f"/* func {_FUNCTION_NAME}() string {{ return \"block comment\" }} */",
                f"var rawDecoy = `func {_FUNCTION_NAME}() string {{ return \"raw\" }}`",
                f'var strDecoy = "func {_FUNCTION_NAME}() string {{ return \\"str\\" }}"',
                expected,
                'func neighbor() string { return "next" }',
                "",
            )
        )
        self.assertEqual(extract_go_function(source, _FUNCTION_NAME, "sample.go"), expected)

    def test_extractor_handles_type_braces_and_multiline_signatures(self) -> None:
        for expected in (
            "func f(x struct{}) struct{ a int } { return struct{ a int }{} }",
            "func f[T interface{ ~int }](x T) T {\n\treturn x\n}",
            'func f(\n\tx int,\n) string /* inline */ {\n\treturn ""\n}',
        ):
            with self.subTest(expected=expected):
                source = f"package p\n\n{expected}\n\nfunc after() {{}}\n"
                self.assertEqual(extract_go_function(source, "f", "sig.go"), expected)
        self.assertEqual(extract_go_function("package p\nfunc f() {}", "f", "eof.go"), "func f() {}")
        bare_cr = 'package p\n// note\rfunc f() {}\nvar s = "a\rb"\nfunc f() { _ = "ok" }\r\n'
        self.assertEqual(extract_go_function(bare_cr, "f", "cr.go"), 'func f() { _ = "ok" }')

    def test_extractor_rejects_missing_duplicate_bodyless_and_unclosed(self) -> None:
        cases = (
            ("package p\nfunc other() {}\n", "does not declare"),
            (f"package p\nfunc {_FUNCTION_NAME}Extra() {{}}\n", "does not declare"),
            (f"package p\ntype T struct{{}}\nfunc (T) {_FUNCTION_NAME}() {{}}\n", "does not declare"),
            (f"package p\nfunc {_FUNCTION_NAME}() {{}}\nfunc {_FUNCTION_NAME}() {{}}\n", "declares .* 2 times"),
            (f"package p\nfunc {_FUNCTION_NAME}() string\nfunc next() {{}}\n", "has no body"),
            (f"package p\nfunc {_FUNCTION_NAME}() \u03b11\nfunc next() {{}}\n", "has no body"),
            (f"package p\nfunc {_FUNCTION_NAME}() \u03b1chan\nfunc next() {{}}\n", "has no body"),
            (f"package p\nfunc {_FUNCTION_NAME}() string /*\n*/ {{}}\n", "has no body"),
            (f"package p\nfunc {_FUNCTION_NAME}() string", "has no body"),
            (f"package p\nfunc {_FUNCTION_NAME}() {{\n", "is unclosed"),
            (f"package p\nfunc {_FUNCTION_NAME}()) {{}}\n", "unmatched"),
            (f"package p\n/* func {_FUNCTION_NAME}() {{}}", "unclosed block comment"),
            ("package p\nvar s = `unclosed", "unclosed raw string literal"),
            ('package p\nvar s = "unclosed\n', "unclosed string literal"),
            ('package p\nvar s = "eof', "unclosed string literal"),
            ('package p\nvar s = "trailing\\\n', "unclosed string literal"),
            ("package p\nvar r = '\n", "unclosed rune literal"),
        )
        for source, pattern in cases:
            with self.subTest(source=source), self.assertRaisesRegex(AssertionError, pattern):
                extract_go_function(source, _FUNCTION_NAME, "bad.go")


if __name__ == "__main__":
    unittest.main()
