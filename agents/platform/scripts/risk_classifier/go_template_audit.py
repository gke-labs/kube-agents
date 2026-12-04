"""AST-based Go `text/template` static auditor for offline Helm chart safety.

Mirrors Go's `text/template/parse` grammar and enforces:
1. A strict allow-list of pure, deterministic Go/Sprig/Helm template functions
   (rejecting `lookup`, `tpl`, clock/time functions like `now`/`date`/`unixEpoch`,
   randomness/crypto-generation, and unknown functions).
2. Root-context isolation: the Helm root context (`.` at top level, `$` anywhere)
   may only be accessed via explicit safe fields (`.Values`, `.Chart`, `.Files`,
   `.Template`, `.Release.Service`, `.Release.Name`, `.Release.Namespace`) or
   passed directly as the context argument to `include`/`template`/`block`.
   All other uses (variable aliasing like `$root := (.)`, `index`/`printf`/`toYaml`
   on root, `.Capabilities`, `.Subcharts`, `.Release.IsUpgrade`, etc.) fail closed.
3. Cross-file `.Release.Name`/`.Release.Namespace` taint tracking across `define`
   and `include`/`template` calls so `.Release`-derived values cannot influence
   conditionals or comparisons (while allowing idiomatic `helm create` templates,
   including `with .Values.*` + `toYaml .` and the `fullname` dedup helper).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

MAX_TEMPLATE_TOKENS = 50_000
MAX_TEMPLATE_AST_DEPTH = 64

_ALLOWED_TEMPLATE_FUNCS = frozenset(
    {
        # Go text/template builtins
        "and",
        "or",
        "not",
        "eq",
        "ne",
        "lt",
        "le",
        "gt",
        "ge",
        "len",
        "index",
        "slice",
        "print",
        "printf",
        "println",
        "urlquery",
        "html",
        "js",
        # Helm helpers
        "include",
        "toYaml",
        "fromYaml",
        "fromYamlArray",
        "toJson",
        "fromJson",
        "fromJsonArray",
        "toToml",
        "fromToml",
        "required",
        "fail",
        # Sprig pure strings
        "trim",
        "trimAll",
        "trimSuffix",
        "trimPrefix",
        "upper",
        "lower",
        "title",
        "untitle",
        "repeat",
        "substr",
        "nospace",
        "trunc",
        "abbrev",
        "abbrevboth",
        "initials",
        "wrap",
        "wrapWith",
        "contains",
        "hasPrefix",
        "hasSuffix",
        "quote",
        "squote",
        "cat",
        "indent",
        "nindent",
        "replace",
        "plural",
        "snakecase",
        "camelcase",
        "kebabcase",
        "swapcase",
        "regexMatch",
        "mustRegexMatch",
        "regexFindAll",
        "mustRegexFindAll",
        "regexFind",
        "mustRegexFind",
        "regexReplaceAll",
        "mustRegexReplaceAll",
        "regexReplaceAllLiteral",
        "mustRegexReplaceAllLiteral",
        "regexSplit",
        "mustRegexSplit",
        "regexQuoteMeta",
        "split",
        "splitList",
        "splitn",
        "join",
        "sortAlpha",
        "toString",
        "toStrings",
        # Sprig pure math/conversion
        "add",
        "add1",
        "sub",
        "div",
        "mod",
        "mul",
        "max",
        "min",
        "floor",
        "ceil",
        "round",
        "atoi",
        "int",
        "int64",
        "float64",
        "seq",
        "until",
        "untilStep",
        "addf",
        "add1f",
        "subf",
        "divf",
        "mulf",
        "maxf",
        "minf",
        # Sprig pure defaults/logic
        "default",
        "empty",
        "coalesce",
        "all",
        "any",
        "compact",
        "ternary",
        "typeOf",
        "typeIs",
        "typeIsLike",
        "kindOf",
        "kindIs",
        "deepEqual",
        "semver",
        "semverCompare",
        # Sprig pure lists/dicts
        "list",
        "first",
        "mustFirst",
        "rest",
        "mustRest",
        "last",
        "mustLast",
        "initial",
        "mustInitial",
        "append",
        "mustAppend",
        "prepend",
        "mustPrepend",
        "concat",
        "reverse",
        "mustReverse",
        "uniq",
        "mustUniq",
        "without",
        "mustWithout",
        "has",
        "mustHas",
        "mustSlice",
        "chunk",
        "dict",
        "get",
        "set",
        "unset",
        "hasKey",
        "pluck",
        "dig",
        "merge",
        "mustMerge",
        "mergeOverwrite",
        "mustMergeOverwrite",
        "keys",
        "pick",
        "omit",
        "values",
        "deepCopy",
        "mustDeepCopy",
        # Sprig deterministic encoding/hashing
        "b64enc",
        "b64dec",
        "b32enc",
        "b32dec",
        "sha1sum",
        "sha256sum",
        "adler32sum",
        "toPrettyJson",
        "toRawJson",
        # Sprig pure path/url
        "base",
        "dir",
        "ext",
        "clean",
        "isAbs",
        "osBase",
        "osDir",
        "osExt",
        "osClean",
        "osIsAbs",
        "urlParse",
        "urlJoin",
    }
)
_RELEASE_TAINT_FORMAT_FUNCS = frozenset(
    {
        "print",
        "printf",
        "println",
        "quote",
        "squote",
        "indent",
        "nindent",
        "trunc",
        "trimSuffix",
        "trimPrefix",
        "trim",
        "trimAll",
        "lower",
        "upper",
        "title",
        "untitle",
        "cat",
        "toString",
        "toYaml",
        "toJson",
        "toPrettyJson",
        "toRawJson",
        "b64enc",
        "urlquery",
        "html",
        "js",
    }
)
_FULLNAME_SAFE_PRINTF_FORMATS = frozenset({"%s-%s", "%s.%s", "%s_%s"})
_MIN_FULLNAME_TRUNC_LEN = 16
_SAFE_ROOT_FIELDS = frozenset({"Values", "Chart", "Files", "Template"})
_TAINT_SAFE = "safe"
_TAINT_RELEASE = "release"
_TAINT_ROOT = "root"

_TEMPLATE_KEYWORDS = frozenset(
    {"if", "else", "end", "range", "with", "define", "template", "block", "break", "continue"}
)


class TemplateAuditError(ValueError):
    """Raised when a Helm Go template fails static offline-safety auditing."""


@dataclasses.dataclass(frozen=True)
class _TmplToken:
    kind: str
    value: Any
    adjacent: bool = False


@dataclasses.dataclass(frozen=True)
class _TextNode:
    text: str


@dataclasses.dataclass(frozen=True)
class _ListNode:
    nodes: tuple[Any, ...]


@dataclasses.dataclass(frozen=True)
class _ActionNode:
    pipe: _PipeNode


@dataclasses.dataclass(frozen=True)
class _IfNode:
    pipe: _PipeNode
    then_list: _ListNode
    else_list: _ListNode | None


@dataclasses.dataclass(frozen=True)
class _WithNode:
    pipe: _PipeNode
    then_list: _ListNode
    else_list: _ListNode | None


@dataclasses.dataclass(frozen=True)
class _RangeNode:
    pipe: _PipeNode
    then_list: _ListNode
    else_list: _ListNode | None


@dataclasses.dataclass(frozen=True)
class _TemplateNode:
    name: str
    pipe: _PipeNode | None


@dataclasses.dataclass(frozen=True)
class _DefineNode:
    name: str
    body: _ListNode


@dataclasses.dataclass(frozen=True)
class _BlockNode:
    name: str
    pipe: _PipeNode
    body: _ListNode


@dataclasses.dataclass(frozen=True)
class _ControlFlowNode:
    kind: str


@dataclasses.dataclass(frozen=True)
class _PipeNode:
    decls: tuple[tuple[str, bool], ...]
    cmds: tuple[_CommandNode, ...]


@dataclasses.dataclass(frozen=True)
class _CommandNode:
    args: tuple[Any, ...]


@dataclasses.dataclass(frozen=True)
class _IdentNode:
    name: str


@dataclasses.dataclass(frozen=True)
class _DotNode:
    pass


@dataclasses.dataclass(frozen=True)
class _FieldNode:
    idents: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class _VarNode:
    name: str
    idents: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class _ChainNode:
    node: Any
    idents: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class _PipeExprNode:
    pipe: _PipeNode


@dataclasses.dataclass(frozen=True)
class _LiteralNode:
    kind: str
    value: Any


def _unescape_go_string(raw: str, rel_path: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            raise TemplateAuditError(f"unterminated string escape in {rel_path!r}")
        esc = raw[i]
        i += 1
        simple = {
            "a": "\a",
            "b": "\b",
            "f": "\f",
            "n": "\n",
            "r": "\r",
            "t": "\t",
            "v": "\v",
            "\\": "\\",
            '"': '"',
            "'": "'",
        }
        if esc in simple:
            out.append(simple[esc])
        elif esc == "x" and i + 2 <= n:
            try:
                out.append(chr(int(raw[i : i + 2], 16)))
            except ValueError as exc:
                raise TemplateAuditError(f"invalid hex escape in {rel_path!r}") from exc
            i += 2
        elif esc == "u" and i + 4 <= n:
            try:
                out.append(chr(int(raw[i : i + 4], 16)))
            except ValueError as exc:
                raise TemplateAuditError(f"invalid unicode escape in {rel_path!r}") from exc
            i += 4
        elif esc == "U" and i + 8 <= n:
            try:
                out.append(chr(int(raw[i : i + 8], 16)))
            except ValueError as exc:
                raise TemplateAuditError(f"invalid unicode escape in {rel_path!r}") from exc
            i += 8
        elif "0" <= esc <= "7":
            oct_digits = esc
            for _ in range(2):
                if i < n and "0" <= raw[i] <= "7":
                    oct_digits += raw[i]
                    i += 1
            out.append(chr(int(oct_digits, 8)))
        else:
            raise TemplateAuditError(f"unsupported string escape \\{esc} in {rel_path!r}")
    return "".join(out)


def _is_go_ident_start(ch: str) -> bool:
    return ch == "_" or ch.isalpha()


def _is_go_ident_cont(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _lex_go_template(text: str, rel_path: str) -> list[_TmplToken]:
    tokens: list[_TmplToken] = []
    n = len(text)
    i = 0

    def emit(kind: str, value: Any, *, adjacent: bool = False) -> None:
        if len(tokens) >= MAX_TEMPLATE_TOKENS:
            raise TemplateAuditError(f"template {rel_path!r} exceeds token limit")
        tokens.append(_TmplToken(kind, value, adjacent=adjacent))

    while i < n:
        start = text.find("{{", i)
        if start == -1:
            if i < n:
                emit("TEXT", text[i:])
            break
        if start > i:
            emit("TEXT", text[i:start])
        j = start + 2
        if j < n and text[j] == "-" and j + 1 < n and text[j + 1].isspace():
            j += 1
        while j < n and text[j].isspace():
            j += 1
        if text.startswith("/*", j):
            end_c = text.find("*/", j + 2)
            if end_c == -1:
                raise TemplateAuditError(f"unclosed Go template comment in {rel_path!r}")
            k = end_c + 2
            while k < n and text[k].isspace():
                k += 1
            if k < n and text[k] == "-":
                k += 1
            if not text.startswith("}}", k):
                raise TemplateAuditError(f"malformed Go template comment in {rel_path!r}")
            i = k + 2
            continue

        emit("LDELIM", "{{")
        closed = False
        saw_space = True
        while j < n:
            ch = text[j]
            if ch.isspace():
                saw_space = True
                j += 1
                continue
            is_adj = not saw_space
            saw_space = False
            if text.startswith("/*", j):
                end_c = text.find("*/", j + 2)
                if end_c == -1:
                    raise TemplateAuditError(f"unclosed Go template comment in {rel_path!r}")
                j = end_c + 2
                saw_space = True
                continue
            if ch == "-" and j + 2 < n and text[j + 1] == "}" and text[j + 2] == "}":
                emit("RDELIM", "}}")
                i = j + 3
                closed = True
                break
            if ch == "}" and j + 1 < n and text[j + 1] == "}":
                emit("RDELIM", "}}")
                i = j + 2
                closed = True
                break
            if ch == "(":
                emit("LPAREN", "(")
                j += 1
                continue
            if ch == ")":
                emit("RPAREN", ")")
                j += 1
                continue
            if ch == "|":
                emit("PIPE", "|")
                j += 1
                continue
            if ch == ",":
                emit("COMMA", ",")
                j += 1
                continue
            if ch == ":" and j + 1 < n and text[j + 1] == "=":
                emit("DECLARE", ":=")
                j += 2
                continue
            if ch == "=":
                emit("ASSIGN", "=")
                j += 1
                continue
            if ch == '"':
                k = j + 1
                while k < n:
                    if text[k] == "\\":
                        k += 2
                        continue
                    if text[k] == '"':
                        break
                    if text[k] == "\n":
                        raise TemplateAuditError(f"unterminated quoted string in {rel_path!r}")
                    k += 1
                if k >= n or text[k] != '"':
                    raise TemplateAuditError(f"unterminated quoted string in {rel_path!r}")
                emit("STRING", _unescape_go_string(text[j + 1 : k], rel_path))
                j = k + 1
                continue
            if ch == "`":
                k = text.find("`", j + 1)
                if k == -1:
                    raise TemplateAuditError(f"unterminated raw string in {rel_path!r}")
                emit("STRING", text[j + 1 : k])
                j = k + 1
                continue
            if ch == "'":
                k = j + 1
                while k < n:
                    if text[k] == "\\":
                        k += 2
                        continue
                    if text[k] == "'":
                        break
                    if text[k] == "\n":
                        raise TemplateAuditError(f"unterminated rune literal in {rel_path!r}")
                    k += 1
                if k >= n or text[k] != "'":
                    raise TemplateAuditError(f"unterminated rune literal in {rel_path!r}")
                emit("NUMBER", 0)
                j = k + 1
                continue
            if ch == "$":
                k = j + 1
                while k < n and _is_go_ident_cont(text[k]):
                    k += 1
                emit("VAR", text[j:k])
                j = k
                continue
            if ch == ".":
                if j + 1 < n and _is_go_ident_start(text[j + 1]):
                    k = j + 1
                    while k < n and _is_go_ident_cont(text[k]):
                        k += 1
                    emit("FIELD", text[j + 1 : k], adjacent=is_adj)
                    j = k
                    continue
                if j + 1 < n and text[j + 1].isdigit():
                    k = j + 1
                    while k < n and (text[k].isalnum() or text[k] in "._+-"):
                        if text[k] in "+-" and text[k - 1] not in "eEpP":
                            break
                        k += 1
                    emit("NUMBER", text[j:k])
                    j = k
                    continue
                emit("DOT", ".")
                j += 1
                continue
            if ch.isdigit() or (ch in "+-" and j + 1 < n and (text[j + 1].isdigit() or text[j + 1] == ".")):
                k = j + 1
                while k < n and (text[k].isalnum() or text[k] in "._+-"):
                    if text[k] in "+-" and text[k - 1] not in "eEpP":
                        break
                    k += 1
                raw_num = text[j:k]
                num_val: Any = raw_num
                try:
                    num_val = int(raw_num.replace("_", ""), 0)
                except ValueError:
                    pass
                emit("NUMBER", num_val)
                j = k
                continue
            if _is_go_ident_start(ch):
                k = j + 1
                while k < n and _is_go_ident_cont(text[k]):
                    k += 1
                word = text[j:k]
                if word in _TEMPLATE_KEYWORDS:
                    emit("KW", word)
                elif word == "true":
                    emit("BOOL", True)
                elif word == "false":
                    emit("BOOL", False)
                elif word == "nil":
                    emit("NIL", None)
                else:
                    emit("IDENT", word)
                j = k
                continue
            raise TemplateAuditError(f"unexpected character {ch!r} in template action in {rel_path!r}")
        if not closed:
            raise TemplateAuditError(f"unclosed Go template action in {rel_path!r}")

    emit("EOF", None)
    return tokens


class _GoTemplateParser:
    def __init__(self, tokens: list[_TmplToken], rel_path: str) -> None:
        self._tokens = tokens
        self._rel_path = rel_path
        self._pos = 0
        self._depth = 0

    def _peek(self, offset: int = 0) -> _TmplToken:
        idx = self._pos + offset
        if idx >= len(self._tokens):
            return self._tokens[-1]
        return self._tokens[idx]

    def _next(self) -> _TmplToken:
        tok = self._peek()
        if self._pos < len(self._tokens) - 1:
            self._pos += 1
        return tok

    def _expect(self, kind: str, value: Any = None) -> _TmplToken:
        tok = self._next()
        if tok.kind != kind or (value is not None and tok.value != value):
            raise TemplateAuditError(
                f"unexpected template token {tok.kind}({tok.value!r}) in {self._rel_path!r}"
            )
        return tok

    def parse(self) -> _ListNode:
        body, stop = self._parse_list(stop_keywords=frozenset())
        if stop is not None:
            raise TemplateAuditError(f"unexpected {stop!r} in {self._rel_path!r}")
        return body

    def _parse_list(self, *, stop_keywords: frozenset[str]) -> tuple[_ListNode, str | None]:
        self._depth += 1
        if self._depth > MAX_TEMPLATE_AST_DEPTH:
            raise TemplateAuditError(f"template {self._rel_path!r} exceeds nesting depth limit")
        nodes: list[Any] = []
        try:
            while True:
                tok = self._peek()
                if tok.kind == "EOF":
                    if stop_keywords:
                        raise TemplateAuditError(f"unclosed template block in {self._rel_path!r}")
                    return _ListNode(tuple(nodes)), None
                if tok.kind == "TEXT":
                    nodes.append(_TextNode(self._next().value))
                    continue
                if tok.kind != "LDELIM":
                    raise TemplateAuditError(f"unexpected token {tok.kind} in {self._rel_path!r}")
                self._next()
                head = self._peek()
                if head.kind == "KW" and head.value in stop_keywords:
                    kw = self._next().value
                    return _ListNode(tuple(nodes)), kw
                nodes.append(self._parse_action())
        finally:
            self._depth -= 1

    def _parse_action(self) -> Any:
        tok = self._peek()
        if tok.kind == "KW":
            kw = tok.value
            if kw in ("if", "with", "range"):
                self._next()
                return self._parse_branch(kw)
            if kw == "define":
                self._next()
                name = self._expect("STRING").value
                self._expect("RDELIM")
                body, stop = self._parse_list(stop_keywords=frozenset({"end"}))
                if stop != "end":
                    raise TemplateAuditError(f"unclosed define in {self._rel_path!r}")
                self._expect("RDELIM")
                return _DefineNode(name=name, body=body)
            if kw == "block":
                self._next()
                name = self._expect("STRING").value
                pipe = self._parse_pipeline(end_kinds=frozenset({"RDELIM"}))
                self._expect("RDELIM")
                body, stop = self._parse_list(stop_keywords=frozenset({"end"}))
                if stop != "end":
                    raise TemplateAuditError(f"unclosed block in {self._rel_path!r}")
                self._expect("RDELIM")
                return _BlockNode(name=name, pipe=pipe, body=body)
            if kw == "template":
                self._next()
                name = self._expect("STRING").value
                pipe: _PipeNode | None = None
                if self._peek().kind != "RDELIM":
                    pipe = self._parse_pipeline(end_kinds=frozenset({"RDELIM"}))
                self._expect("RDELIM")
                return _TemplateNode(name=name, pipe=pipe)
            if kw in ("break", "continue"):
                self._next()
                self._expect("RDELIM")
                return _ControlFlowNode(kind=kw)
            raise TemplateAuditError(f"unexpected keyword {kw!r} in {self._rel_path!r}")

        pipe = self._parse_pipeline(end_kinds=frozenset({"RDELIM"}))
        self._expect("RDELIM")
        return _ActionNode(pipe=pipe)

    def _parse_branch(self, kind: str) -> Any:
        pipe = self._parse_pipeline(end_kinds=frozenset({"RDELIM"}))
        self._expect("RDELIM")
        then_list, stop = self._parse_list(stop_keywords=frozenset({"else", "end"}))
        else_list: _ListNode | None = None
        if stop == "else":
            nxt = self._peek()
            if nxt.kind == "KW" and nxt.value == kind and kind in ("if", "with"):
                self._next()
                nested = self._parse_branch(kind)
                else_list = _ListNode((nested,))
                return _IfNode(pipe, then_list, else_list) if kind == "if" else _WithNode(pipe, then_list, else_list)
            self._expect("RDELIM")
            else_list, stop = self._parse_list(stop_keywords=frozenset({"end"}))
        if stop != "end":
            raise TemplateAuditError(f"unclosed {kind} block in {self._rel_path!r}")
        self._expect("RDELIM")
        if kind == "if":
            return _IfNode(pipe=pipe, then_list=then_list, else_list=else_list)
        if kind == "with":
            return _WithNode(pipe=pipe, then_list=then_list, else_list=else_list)
        return _RangeNode(pipe=pipe, then_list=then_list, else_list=else_list)

    def _parse_pipeline(self, *, end_kinds: frozenset[str]) -> _PipeNode:
        self._depth += 1
        if self._depth > MAX_TEMPLATE_AST_DEPTH:
            raise TemplateAuditError(f"template {self._rel_path!r} exceeds expression depth limit")
        try:
            decls: list[tuple[str, bool]] = []
            if self._peek(0).kind == "VAR":
                if self._peek(1).kind in ("DECLARE", "ASSIGN"):
                    v1 = self._next().value
                    op = self._next().kind
                    decls.append((v1, op == "DECLARE"))
                elif (
                    self._peek(1).kind == "COMMA"
                    and self._peek(2).kind == "VAR"
                    and self._peek(3).kind in ("DECLARE", "ASSIGN")
                ):
                    v1 = self._next().value
                    self._next()
                    v2 = self._next().value
                    op = self._next().kind
                    decls.append((v1, op == "DECLARE"))
                    decls.append((v2, op == "DECLARE"))

            cmds: list[_CommandNode] = []
            while True:
                cmds.append(self._parse_command(end_kinds=end_kinds | frozenset({"PIPE"})))
                if self._peek().kind == "PIPE":
                    self._next()
                    continue
                if self._peek().kind in end_kinds:
                    break
                raise TemplateAuditError(
                    f"unexpected token {self._peek().kind}({self._peek().value!r}) in pipeline in {self._rel_path!r}"
                )
            return _PipeNode(decls=tuple(decls), cmds=tuple(cmds))
        finally:
            self._depth -= 1

    def _parse_command(self, *, end_kinds: frozenset[str]) -> _CommandNode:
        args: list[Any] = []
        while self._peek().kind not in end_kinds:
            tok = self._peek()
            if tok.kind == "EOF":
                raise TemplateAuditError(f"unexpected EOF in template command in {self._rel_path!r}")
            node = self._parse_operand()
            if self._peek().kind == "FIELD" and self._peek().adjacent:
                chained: list[str] = []
                while self._peek().kind == "FIELD" and self._peek().adjacent:
                    chained.append(self._next().value)
                if isinstance(node, _VarNode):
                    node = _VarNode(name=node.name, idents=node.idents + tuple(chained))
                elif isinstance(node, _FieldNode):
                    node = _FieldNode(idents=node.idents + tuple(chained))
                else:
                    node = _ChainNode(node=node, idents=tuple(chained))
            args.append(node)
        if not args:
            raise TemplateAuditError(f"empty template command in {self._rel_path!r}")
        return _CommandNode(args=tuple(args))

    def _parse_operand(self) -> Any:
        tok = self._next()
        if tok.kind == "IDENT":
            return _IdentNode(tok.value)
        if tok.kind == "DOT":
            return _DotNode()
        if tok.kind == "FIELD":
            idents = [tok.value]
            while self._peek().kind == "FIELD" and self._peek().adjacent:
                idents.append(self._next().value)
            return _FieldNode(tuple(idents))
        if tok.kind == "VAR":
            idents_v: list[str] = []
            while self._peek().kind == "FIELD" and self._peek().adjacent:
                idents_v.append(self._next().value)
            return _VarNode(name=tok.value, idents=tuple(idents_v))
        if tok.kind == "STRING":
            return _LiteralNode("string", tok.value)
        if tok.kind == "NUMBER":
            return _LiteralNode("number", tok.value)
        if tok.kind == "BOOL":
            return _LiteralNode("bool", tok.value)
        if tok.kind == "NIL":
            return _LiteralNode("nil", None)
        if tok.kind == "LPAREN":
            pipe = self._parse_pipeline(end_kinds=frozenset({"RPAREN"}))
            self._expect("RPAREN")
            return _PipeExprNode(pipe)
        raise TemplateAuditError(
            f"unexpected operand {tok.kind}({tok.value!r}) in {self._rel_path!r}"
        )


def _eval_root_field(idents: tuple[str, ...], rel_path: str) -> str:
    if not idents:
        return _TAINT_ROOT
    top = idents[0]
    if top in _SAFE_ROOT_FIELDS:
        return _TAINT_SAFE
    if top == "Release":
        if len(idents) == 2 and idents[1] == "Service":
            return _TAINT_SAFE
        if len(idents) == 2 and idents[1] in ("Name", "Namespace"):
            return _TAINT_RELEASE
        raise TemplateAuditError(
            f"offline-invisible .Release directive in {rel_path!r} is not supported"
        )
    raise TemplateAuditError(
        f"offline-invisible root field .{top} in {rel_path!r} is not supported"
    )


class _ChartTemplateAuditor:
    def __init__(self, parsed_files: dict[str, _ListNode]) -> None:
        self._parsed_files = parsed_files
        self._defines: dict[str, tuple[str, _ListNode]] = {}
        self._define_cache: dict[tuple[str, str], str] = {}
        self._active_defines: set[tuple[str, str]] = set()
        for rel_path, tree in parsed_files.items():
            self._collect_defines(tree, rel_path)

    def _collect_defines(self, lst: _ListNode, rel_path: str) -> None:
        for node in lst.nodes:
            if isinstance(node, (_DefineNode, _BlockNode)):
                self._defines[node.name] = (rel_path, node.body)
                self._collect_defines(node.body, rel_path)
            elif isinstance(node, (_IfNode, _WithNode, _RangeNode)):
                self._collect_defines(node.then_list, rel_path)
                if node.else_list is not None:
                    self._collect_defines(node.else_list, rel_path)

    def audit_all(self) -> None:
        for rel_path, tree in self._parsed_files.items():
            self._audit_list(tree, rel_path, dot_kind=_TAINT_ROOT, dollar_kind=_TAINT_ROOT, scopes=[{}])
        for name, (rel_path, _) in self._defines.items():
            if (name, _TAINT_ROOT) not in self._define_cache and (name, _TAINT_SAFE) not in self._define_cache:
                self._eval_define(name, _TAINT_ROOT, caller_path=rel_path)

    def _lookup_var(self, name: str, dollar_kind: str, scopes: list[dict[str, str]], rel_path: str) -> str:
        if name == "$":
            return dollar_kind
        for scope in reversed(scopes):
            if name in scope:
                return scope[name]
        raise TemplateAuditError(f"undefined template variable {name!r} in {rel_path!r}")

    def _assign_var(self, name: str, kind: str, is_declare: bool, scopes: list[dict[str, str]], rel_path: str) -> None:
        if kind == _TAINT_ROOT:
            raise TemplateAuditError(
                f"assigning root context to variable {name!r} in {rel_path!r} is not supported"
            )
        if is_declare:
            scopes[-1][name] = kind
            return
        for scope in reversed(scopes):
            if name in scope:
                if kind == _TAINT_RELEASE:
                    scope[name] = _TAINT_RELEASE
                return
        raise TemplateAuditError(f"assignment to undefined variable {name!r} in {rel_path!r}")

    def _eval_define(self, name: str, arg_kind: str, *, caller_path: str) -> str:
        if name not in self._defines:
            raise TemplateAuditError(f"undefined template {name!r} referenced in {caller_path!r}")
        if arg_kind == _TAINT_RELEASE:
            raise TemplateAuditError(
                f"passing .Release-derived context to template {name!r} in {caller_path!r} is not supported"
            )
        key = (name, arg_kind)
        if key in self._define_cache:
            return self._define_cache[key]
        if key in self._active_defines:
            raise TemplateAuditError(f"recursive template {name!r} in {caller_path!r} is not supported")
        self._active_defines.add(key)
        try:
            def_path, body = self._defines[name]
            taint = self._audit_list(body, def_path, dot_kind=arg_kind, dollar_kind=arg_kind, scopes=[{}])
            self._define_cache[key] = taint
            return taint
        finally:
            self._active_defines.discard(key)

    def _is_release_name_expr(self, expr: Any, dot_kind: str, dollar_kind: str) -> bool:
        if isinstance(expr, _FieldNode) and dot_kind == _TAINT_ROOT:
            return expr.idents == ("Release", "Name")
        if isinstance(expr, _VarNode) and expr.name == "$" and dollar_kind == _TAINT_ROOT:
            return expr.idents == ("Release", "Name")
        return False

    def _is_safe_fullname_branch(
        self,
        branch: _ListNode | None,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
    ) -> bool:
        if branch is None:
            return False
        actions: list[_ActionNode] = []
        for node in branch.nodes:
            if isinstance(node, _TextNode):
                if node.text.strip():
                    return False
            elif isinstance(node, _ActionNode):
                actions.append(node)
            else:
                return False
        if len(actions) != 1:
            return False
        pipe = actions[0].pipe
        if pipe.decls or not pipe.cmds:
            return False
        first = pipe.cmds[0]
        if len(first.args) == 1 and self._is_release_name_expr(first.args[0], dot_kind, dollar_kind):
            pass
        elif (
            len(first.args) == 4
            and isinstance(first.args[0], _IdentNode)
            and first.args[0].name == "printf"
            and isinstance(first.args[1], _LiteralNode)
            and first.args[1].kind == "string"
            and first.args[1].value in _FULLNAME_SAFE_PRINTF_FORMATS
        ):
            a1, a2 = first.args[2], first.args[3]
            if self._is_release_name_expr(a1, dot_kind, dollar_kind):
                if self._eval_expr(a2, rel_path, dot_kind, dollar_kind, scopes) != _TAINT_SAFE:
                    return False
            elif self._is_release_name_expr(a2, dot_kind, dollar_kind):
                if self._eval_expr(a1, rel_path, dot_kind, dollar_kind, scopes) != _TAINT_SAFE:
                    return False
            else:
                return False
        else:
            return False

        for cmd in pipe.cmds[1:]:
            if not cmd.args or not isinstance(cmd.args[0], _IdentNode):
                return False
            fn = cmd.args[0].name
            if fn == "trunc":
                if (
                    len(cmd.args) != 2
                    or not isinstance(cmd.args[1], _LiteralNode)
                    or cmd.args[1].kind != "number"
                    or not isinstance(cmd.args[1].value, int)
                    or cmd.args[1].value < _MIN_FULLNAME_TRUNC_LEN
                ):
                    return False
            elif fn in ("trimSuffix", "trimPrefix"):
                if (
                    len(cmd.args) != 2
                    or not isinstance(cmd.args[1], _LiteralNode)
                    or cmd.args[1].kind != "string"
                ):
                    return False
            elif fn == "lower":
                if len(cmd.args) != 1:
                    return False
            else:
                return False
        return True

    def _is_safe_fullname_dedup_if(
        self,
        node: _IfNode,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
    ) -> bool:
        if node.pipe.decls or len(node.pipe.cmds) != 1:
            return False
        cmd = node.pipe.cmds[0]
        if (
            len(cmd.args) != 3
            or not isinstance(cmd.args[0], _IdentNode)
            or cmd.args[0].name != "contains"
        ):
            return False
        if not self._is_release_name_expr(cmd.args[2], dot_kind, dollar_kind):
            return False
        if self._eval_expr(cmd.args[1], rel_path, dot_kind, dollar_kind, scopes) != _TAINT_SAFE:
            return False
        return self._is_safe_fullname_branch(
            node.then_list, rel_path, dot_kind, dollar_kind, scopes
        ) and self._is_safe_fullname_branch(
            node.else_list, rel_path, dot_kind, dollar_kind, scopes
        )

    def _audit_list(
        self,
        lst: _ListNode,
        rel_path: str,
        *,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
    ) -> str:
        taint = _TAINT_SAFE
        for node in lst.nodes:
            if isinstance(node, (_TextNode, _DefineNode, _ControlFlowNode)):
                continue
            if isinstance(node, _ActionNode):
                k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, scopes, allow_root_result=False)
                if k == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
            elif isinstance(node, _TemplateNode):
                arg_k = (
                    self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, scopes, allow_root_result=True)
                    if node.pipe is not None
                    else _TAINT_SAFE
                )
                if self._eval_define(node.name, arg_k, caller_path=rel_path) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
            elif isinstance(node, _BlockNode):
                arg_k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, scopes, allow_root_result=True)
                if self._eval_define(node.name, arg_k, caller_path=rel_path) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
            elif isinstance(node, _IfNode):
                if self._is_safe_fullname_dedup_if(node, rel_path, dot_kind, dollar_kind, scopes):
                    taint = _TAINT_RELEASE
                    continue
                child_scopes = scopes + [{}]
                cond_k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, child_scopes, allow_root_result=False)
                if cond_k != _TAINT_SAFE:
                    raise TemplateAuditError(
                        f"conditional branching on .Release or root context in {rel_path!r} is not supported"
                    )
                if self._audit_list(node.then_list, rel_path, dot_kind=dot_kind, dollar_kind=dollar_kind, scopes=child_scopes) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
                if node.else_list is not None:
                    if self._audit_list(node.else_list, rel_path, dot_kind=dot_kind, dollar_kind=dollar_kind, scopes=scopes + [{}]) == _TAINT_RELEASE:
                        taint = _TAINT_RELEASE
            elif isinstance(node, _WithNode):
                child_scopes = scopes + [{}]
                val_k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, child_scopes, allow_root_result=False)
                if val_k != _TAINT_SAFE:
                    raise TemplateAuditError(
                        f"with-block on .Release or root context in {rel_path!r} is not supported"
                    )
                if self._audit_list(node.then_list, rel_path, dot_kind=_TAINT_SAFE, dollar_kind=dollar_kind, scopes=child_scopes) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
                if node.else_list is not None:
                    if self._audit_list(node.else_list, rel_path, dot_kind=dot_kind, dollar_kind=dollar_kind, scopes=scopes + [{}]) == _TAINT_RELEASE:
                        taint = _TAINT_RELEASE
            elif isinstance(node, _RangeNode):
                child_scopes = scopes + [{}]
                val_k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, child_scopes, allow_root_result=False)
                if val_k != _TAINT_SAFE:
                    raise TemplateAuditError(
                        f"range-block on .Release or root context in {rel_path!r} is not supported"
                    )
                if self._audit_list(node.then_list, rel_path, dot_kind=_TAINT_SAFE, dollar_kind=dollar_kind, scopes=child_scopes) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
                if node.else_list is not None:
                    if self._audit_list(node.else_list, rel_path, dot_kind=dot_kind, dollar_kind=dollar_kind, scopes=scopes + [{}]) == _TAINT_RELEASE:
                        taint = _TAINT_RELEASE
        return taint

    def _eval_pipe(
        self,
        pipe: _PipeNode,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
        *,
        allow_root_result: bool,
    ) -> str:
        cur_kind: str | None = None
        for idx, cmd in enumerate(pipe.cmds):
            is_last = idx == len(pipe.cmds) - 1
            cur_kind = self._eval_command(
                cmd,
                rel_path,
                dot_kind,
                dollar_kind,
                scopes,
                piped_kind=cur_kind,
                allow_root_result=allow_root_result and is_last and not pipe.decls,
            )
        assert cur_kind is not None
        if pipe.decls:
            for var_name, is_declare in pipe.decls:
                self._assign_var(var_name, cur_kind, is_declare, scopes, rel_path)
            return _TAINT_SAFE
        if cur_kind == _TAINT_ROOT and not allow_root_result:
            raise TemplateAuditError(
                f"direct use of root context in {rel_path!r} is not supported"
            )
        return cur_kind

    def _eval_command(
        self,
        cmd: _CommandNode,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
        *,
        piped_kind: str | None,
        allow_root_result: bool,
    ) -> str:
        head = cmd.args[0]
        if isinstance(head, _IdentNode):
            fn = head.name
            if fn not in _ALLOWED_TEMPLATE_FUNCS:
                raise TemplateAuditError(
                    f"disallowed Helm template function {fn!r} in {rel_path!r}"
                )
            if fn == "include":
                arg_nodes = list(cmd.args[1:])
                if piped_kind is None:
                    if len(arg_nodes) != 2:
                        raise TemplateAuditError(f"invalid include call in {rel_path!r}")
                    name_node, ctx_node = arg_nodes[0], arg_nodes[1]
                    if not isinstance(name_node, _LiteralNode) or name_node.kind != "string":
                        raise TemplateAuditError(
                            f"dynamic include template name in {rel_path!r} is not supported"
                        )
                    ctx_k = self._eval_expr(
                        ctx_node, rel_path, dot_kind, dollar_kind, scopes, allow_root=True
                    )
                    return self._eval_define(name_node.value, ctx_k, caller_path=rel_path)
                if len(arg_nodes) != 1:
                    raise TemplateAuditError(f"invalid piped include call in {rel_path!r}")
                name_node = arg_nodes[0]
                if not isinstance(name_node, _LiteralNode) or name_node.kind != "string":
                    raise TemplateAuditError(
                        f"dynamic include template name in {rel_path!r} is not supported"
                    )
                return self._eval_define(name_node.value, piped_kind, caller_path=rel_path)

            arg_kinds = [
                self._eval_expr(a, rel_path, dot_kind, dollar_kind, scopes, allow_root=False)
                for a in cmd.args[1:]
            ]
            if piped_kind is not None:
                arg_kinds.append(piped_kind)

            if any(k == _TAINT_ROOT for k in arg_kinds):
                raise TemplateAuditError(
                    f"passing root context to {fn!r} in {rel_path!r} is not supported"
                )
            if fn == "default":
                if len(arg_kinds) < 2:
                    raise TemplateAuditError(f"invalid default call in {rel_path!r}")
                if arg_kinds[-1] != _TAINT_SAFE:
                    raise TemplateAuditError(
                        f"conditional default on .Release in {rel_path!r} is not supported"
                    )
                return _TAINT_RELEASE if _TAINT_RELEASE in arg_kinds[:-1] else _TAINT_SAFE

            if _TAINT_RELEASE in arg_kinds:
                if fn not in _RELEASE_TAINT_FORMAT_FUNCS:
                    raise TemplateAuditError(
                        f"inspecting or branching on .Release via {fn!r} in {rel_path!r} is not supported"
                    )
                return _TAINT_RELEASE
            return _TAINT_SAFE

        if len(cmd.args) == 1 and piped_kind is None:
            return self._eval_expr(
                head, rel_path, dot_kind, dollar_kind, scopes, allow_root=allow_root_result
            )
        head_k = self._eval_expr(head, rel_path, dot_kind, dollar_kind, scopes, allow_root=False)
        arg_kinds = [
            self._eval_expr(a, rel_path, dot_kind, dollar_kind, scopes, allow_root=False)
            for a in cmd.args[1:]
        ]
        if piped_kind is not None:
            arg_kinds.append(piped_kind)
        if head_k == _TAINT_ROOT or any(k == _TAINT_ROOT for k in arg_kinds):
            raise TemplateAuditError(
                f"dynamic root context access in {rel_path!r} is not supported"
            )
        if head_k == _TAINT_RELEASE or _TAINT_RELEASE in arg_kinds:
            raise TemplateAuditError(
                f"method call on .Release-derived value in {rel_path!r} is not supported"
            )
        return _TAINT_SAFE

    def _eval_expr(
        self,
        expr: Any,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
        *,
        allow_root: bool = False,
    ) -> str:
        if isinstance(expr, _LiteralNode):
            return _TAINT_SAFE
        if isinstance(expr, _DotNode):
            if dot_kind == _TAINT_ROOT and not allow_root:
                raise TemplateAuditError(
                    f"dynamic root context access in {rel_path!r} is not supported"
                )
            return dot_kind
        if isinstance(expr, _FieldNode):
            if dot_kind == _TAINT_ROOT:
                return _eval_root_field(expr.idents, rel_path)
            return dot_kind
        if isinstance(expr, _VarNode):
            base_k = self._lookup_var(expr.name, dollar_kind, scopes, rel_path)
            if base_k == _TAINT_ROOT:
                if expr.idents:
                    return _eval_root_field(expr.idents, rel_path)
                if not allow_root:
                    raise TemplateAuditError(
                        f"dynamic root context access via {expr.name!r} in {rel_path!r} is not supported"
                    )
                return _TAINT_ROOT
            return base_k
        if isinstance(expr, _ChainNode):
            base_k = self._eval_expr(
                expr.node, rel_path, dot_kind, dollar_kind, scopes, allow_root=True
            )
            if base_k == _TAINT_ROOT:
                return _eval_root_field(expr.idents, rel_path)
            return base_k
        if isinstance(expr, _PipeExprNode):
            return self._eval_pipe(
                expr.pipe, rel_path, dot_kind, dollar_kind, scopes, allow_root_result=allow_root
            )
        if isinstance(expr, _IdentNode):
            if expr.name not in _ALLOWED_TEMPLATE_FUNCS:
                raise TemplateAuditError(
                    f"disallowed Helm template function {expr.name!r} in {rel_path!r}"
                )
            return _TAINT_SAFE
        raise TemplateAuditError(f"unsupported template expression in {rel_path!r}")


def audit_chart_templates(templates: Mapping[str, str]) -> None:
    """Parse and audit all templates in a Helm chart for offline safety."""
    parsed: dict[str, _ListNode] = {}
    for rel_path, text in sorted(templates.items()):
        tokens = _lex_go_template(text, rel_path)
        parsed[rel_path] = _GoTemplateParser(tokens, rel_path).parse()
    _ChartTemplateAuditor(parsed).audit_all()
