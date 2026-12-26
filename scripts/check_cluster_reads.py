#!/usr/bin/env python3
"""Fail when a file under ``agents/`` adds a whole-cluster kubectl read.

A ``kubectl get <kinds> -A -o json`` returns every object of every kind named,
in every namespace, as one reply. In the agent's shell that reply crosses the
credential proxy, which cuts it at its output cap, so on a large cluster the
read fails and the collector or the model that issued it works from nothing.
The collectors and the upgrade scripts read clusters that way when this
check arrived (``scripts/cluster_reads_allowlist.txt`` lists them), and the
SOPs and skills tell the model to run the same shape. Nothing stopped a new
one being added; this check does. Three rules:

* ``multi-kind-dump``: a ``get`` whose kinds token names several kinds (holds
  a comma, or is ``all``), with ``-A``/``--all-namespaces`` and full objects
  out (``-o json`` or ``yaml``).
* ``unpaged-list``: one kind, the same flags, with no ``--chunk-size`` above
  zero, so the list is asked for in one page; and a ``get --raw`` of a
  whole-cluster collection (``/api/v1/<kind>``, ``/apis/<group>/<version>/<kind>``)
  with no ``limit=`` in the URL.
* ``unresolved-kinds``: the same flags with a kinds token the check cannot
  read (a parameter, an f-string, a shell expansion, an SOP's ``<kind>``
  placeholder), so it cannot show the read is one kind; or an ``-o`` whose
  value it cannot read, or a token it cannot read after the kinds of a
  ``kubectl``-led argv that names no ``-o`` (the token may be the ``-o
  json``), so it cannot show the read is a projection. No flag on the line
  clears it.

``--chunk-size`` pages the requests kubectl makes and not the reply it
prints, so it bounds nothing the credential proxy sees; it passes the
``unpaged-list`` rule because the issue that asked for this check names it as
the paged form. The hint does not offer it: every remedy the hint names
bounds the reply. Reads that pass: a namespaced ``get``; a ``-o jsonpath=``,
``custom-columns=``, ``name`` or ``wide`` projection; a table read with no
``-o`` at all on a shell line; a single object (``kind/name``, or a name
after the kind without ``-A``); and a ``--raw`` URL that names a namespace or
carries ``limit=``.

What is read, under ``agents/`` with the mirrored ``gke-*`` skills skipped
(their text changes on sync and is edited through the overlay):

* ``*.py`` through ``ast``: every list and tuple literal, and every ``+`` of
  a sequence constant and a literal (``KUBECTL_GET + [...]``), is walked and
  judged as the argv it builds. Names resolve against the module's top-level
  string and sequence constants, a starred name or literal splices its
  elements, a starred conditional splices both branches, a starred call or
  an unreadable side of a ``+`` splices one unknown token (a helper's prefix,
  stepped over as ``kubectl`` would be; after the kinds of a ``kubectl``-led
  ``-A`` read with no ``-o``, a token that may be the ``-o json``, so the read
  is ``unresolved-kinds``), an f-string resolves to its constant
  text with each ``{name}`` replaced by the module constant or loop element
  it names and ``{}`` where a value cannot be read, and ``for`` loops over
  literal sequences judge their body once per combination of their elements.
  A list that opens with ``get`` (no ``kubectl`` before it) and
  carries ``-A`` with no ``-o`` is judged full-object: the audit scripts pass
  such lists to a helper that appends ``-o json``; a list that opens with
  ``kubectl`` and names no ``-o`` is a table, as on a shell line. A string
  literal, an f-string or a ``+`` of strings that carries ``kubectl`` is read
  as a shell line (``shell=True``, ``.split()``), docstrings excepted. Test
  files (``test_*.py``) and ``testdata/`` trees are not read.
* ``*.sh``: every command line, continuations joined, comments dropped, each
  simple command of a pipeline on its own, ``kubectl`` found wherever it
  stands in it (after ``KUBECONFIG=... ``, ``env``, ``timeout 60``), a shell
  variable that names it (``$KUBECTL``, ``"${KUBECTL:-kubectl}"``) included.
  A quoted word that holds a whole command (``bash -c "kubectl ..."``, the
  ``"command": "kubectl ..."`` of a JSON example) is read as a line of its
  own, the JSON punctuation glued onto it (``",`` ``"}``) dropped. A kinds
  token that is a shell expansion (``"$KINDS"``) or an SOP placeholder
  (``<kind>``) cannot be shown to be one kind and falls under
  ``unresolved-kinds``.
* ``*.md``: the fenced code blocks (a fence closes on a run of the same
  character at least as long as the one that opened it, so a fence quoted
  inside a longer one stays inside) and the inline code spans. Prose is not
  read. A span is read wherever it stands, a warning included, so a line that
  quotes the shape in a span to warn against it (the personas' "filter large
  outputs at the source" example) carries ``<!-- cluster-reads-check: warning -->``
  and its spans are skipped; the marker binds the line it is on and nothing
  in a fence.

The reads the tree carried when the check arrived are pinned in
``scripts/cluster_reads_allowlist.txt``: one line per file and rule, with the
count that file has today and the reason it is still there. The list only
shrinks for the dumps and unpaged lists; the one addition it takes is an
``unresolved-kinds`` read whose kind is a runtime value, when the read is one
kind per call and bounded or falls back on a cut reply, pinned with a reason
that says so (the hint for the rule names that route). A file with more findings than its entry fails as a rise; a file
with fewer fails until the entry is lowered or removed; an entry naming a
file that is gone, an unknown rule, a zero count, a repeated file and rule,
or a malformed line fails the run. A file with no entry is held at zero.

The check also fails when it finds no file to scan: a moved tree would
otherwise turn the gate green with nothing checked.

Standard library only, so it runs in CI and in a bare clone.

Usage::

    python3 scripts/check_cluster_reads.py            # the gate
    python3 scripts/check_cluster_reads.py --counts   # allow-list lines for the tree as it is
"""

from __future__ import annotations

import argparse
import ast
import bisect
import itertools
import re
import shlex
import sys
from collections import deque
from collections.abc import Iterable, Iterator
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# The tree the rule binds: the agent blueprints, whose scripts the collectors
# run and whose SOPs and skills the model reads.
SCAN_ROOT = REPO / "agents"
# Mirrored skills (AGENTS.md "Skills Guidelines"): generated from
# third_party/google-skills and the overlay, never edited in place.
SKIP_PATH_PREFIXES = ("platform/skills/gke-",)
PYTHON_SUFFIX = ".py"
SHELL_SUFFIX = ".sh"
MARKDOWN_SUFFIX = ".md"
SCAN_SUFFIXES = (PYTHON_SUFFIX, SHELL_SUFFIX, MARKDOWN_SUFFIX)
# Tests carry offending argv on purpose, as the input a test feeds; fixtures
# under testdata/ are captured output, not commands the agent runs.
TEST_FILE_PREFIX = "test_"
TESTDATA_DIR = "testdata"

# The two rules, named as the report and the allow-list spell them.
RULE_MULTI_KIND = "multi-kind-dump"
RULE_UNPAGED = "unpaged-list"
RULE_UNRESOLVED = "unresolved-kinds"
RULES = (RULE_MULTI_KIND, RULE_UNPAGED, RULE_UNRESOLVED)
RULE_HINTS = {
    RULE_MULTI_KIND: "several kinds across every namespace as full objects: read one kind per call",
    RULE_UNPAGED: (
        "one kind across every namespace as full objects in one reply: project the fields (-o jsonpath=, "
        "custom-columns=), read per namespace, or bound the reply (limit= on a --raw URL)"
    ),
    RULE_UNRESOLVED: (
        "the kinds or the output format are not a literal this check can read, so it cannot show the read "
        "is one kind or a projection: pass a literal kind and format per call, or pin the site with a reason"
    ),
}

# The kubectl vocabulary the rules read.
KUBECTL = "kubectl"
KUBECTL_PATH_SUFFIX = "/" + KUBECTL
GET = "get"
ALL_NAMESPACES_FLAGS = ("-A", "--all-namespaces", "--all-namespaces=true")
# `-Ao json` is `-A` and `-o json` in one token; the `-A` is read off and the
# rest is a flag of its own.
ALL_NAMESPACES_SHORT_FLAG = "-A"
OUTPUT_SHORT_FLAG = "-o"
OUTPUT_LONG_FLAG = "--output"
OUTPUT_FLAGS = (OUTPUT_SHORT_FLAG, OUTPUT_LONG_FLAG)
FULL_OBJECT_FORMATS = ("json", "yaml")
CHUNK_SIZE_FLAG = "--chunk-size"
# kubectl documents `--chunk-size=0` as "disable chunking".
CHUNK_SIZE_DISABLED = "0"
RAW_FLAG = "--raw"
LIMIT_QUERY = "limit="
# A `--raw` URL that lists a whole-cluster collection: the core or a group
# API, a version, one resource segment and nothing after it but a query. A
# namespaced path (`/api/v1/namespaces/<ns>/pods`), a single object
# (`/api/v1/nodes/<name>`) and a discovery or health path have another shape.
RAW_COLLECTION_RE = re.compile(r"^/(?:api/v1|apis/[^/]+/[^/]+)/[^/?]+(?:\?|$)")
KIND_SEPARATOR = ","
# `kubectl get all` expands to several kinds on the server.
ALL_KINDS_ALIAS = "all"
NAME_SEPARATOR = "/"
FLAG_PREFIX = "-"
LONG_FLAG_PREFIX = FLAG_PREFIX * 2
FLAG_VALUE_SEPARATOR = "="
# `-o` is a short flag; `-ojson` is the same flag with its value glued on.
SHORT_FLAG_LENGTH = 2
# A flag that took the next token as its value spans two tokens.
FLAG_WITH_VALUE_WIDTH = 2
# Flags that take the next token as their value when not written with `=`,
# so that value is never mistaken for the kinds: kubectl's `get` flags and
# the global ones a command line carries. The credential proxy's transcript
# reader keeps the same table (`KUBECTL_VALUE_FLAGS` and `KUBECTL_FILE_FLAGS`
# in agents/platform/scripts/worker_transcript.py); the test holds this set
# to be a superset of those two and disjoint from its `KUBECTL_BOOLEAN_FLAGS`
# (a boolean flag listed here would eat the token after it), so a flag added
# there is added here and a boolean one never is.
FLAGS_WITH_VALUE = frozenset(
    {
        "-n", "--namespace", "-l", "--selector", "--field-selector", "-L", "--label-columns",
        "--sort-by", "--template", "--chunk-size", "--request-timeout", "--timeout", "--context",
        "--kubeconfig", "--cluster", "--user", "--token", "-s", "--server", "--as", "--as-group",
        "--as-uid", "--cache-dir", "--certificate-authority", "--client-certificate", "--client-key",
        "--tls-server-name", "--subresource", "--raw", "-f", "--filename",
        "-k", "--kustomize", "-v", "--v", "--field-manager", "--profile", "--profile-output",
        "--proxy-url", OUTPUT_SHORT_FLAG, OUTPUT_LONG_FLAG,
    }
)

# Shell reading. shlex with punctuation characters splits `|`, `;`, `&`,
# redirections and parentheses into their own tokens, and a token made of them
# ends a command, so `kubectl ... | jq` and `a && kubectl ...` are each read
# as their own argv. A line the lexer refuses (an unbalanced quote in an SOP
# fragment) is split on whitespace instead, so it is still read.
SHELL_PUNCTUATION = set("|&;<>()")
# The file descriptor of a redirection (`2>/dev/null`, `2>&1`) comes off the
# lexer as its own word before the `>`; it is not an argument, unless the
# word before it is a flag that takes the next token (`--chunk-size 500 >`).
REDIRECT_CHARS = set("<>")
# A word with a blank inside it came off the lexer from one quoted string; one
# that carries `kubectl` is a command of its own (`bash -c "kubectl ..."`).
QUOTED_COMMAND_RE = re.compile(r"\s")
# The JSON punctuation a line glues onto such a word when the quoted command
# is not its last token (`"command": "kubectl ... -o json", "rc": 0`): shell
# inert, and not part of the argv.
QUOTED_COMMAND_GLUE = ",}]"
# A shell expansion where the kinds should be (`"$KINDS"`, `${KINDS}`): the
# check cannot show it is one kind. A shell variable that names kubectl
# (`$KUBECTL`, `"${KUBECTL:-kubectl}"`) is kubectl.
SHELL_EXPANSION_MARK = "$"
# What may stand before a bare `get` in the Python reading: a `NAME=value`
# assignment, `env`, or a spliced helper prefix the check could not read.
ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
ENV_COMMAND = "env"
# An SOP's `<ctx>` or `<target kubeconfig>` is a placeholder, not a pair of
# redirections: it is read as one word, marked as a shell expansion would be
# (`$ctx`, `$target_kubeconfig`) so a `<kind>` where the kinds go is held as
# a value the check cannot read rather than as a kind named `kind`. A real
# `< in > out` has blanks inside the brackets and is left alone.
PLACEHOLDER_RE = re.compile(r"<(?=\S)([^<>\n]+?)(?<=\S)>")
PLACEHOLDER_JOIN = "_"
# Characters that `PLACEHOLDER_RE` or `shlex` (POSIX mode) can drop without
# splitting a token, allowing adjacent fragments to join into `kubectl`
# (`k"u"bectl`, `k\ubectl`, `<k>ubectl`). Stripping them before searching for
# `KUBECTL` keeps `may_mention_kubectl` a sound necessary condition.
SHELL_JOINER_CHARS = "'\"\\<>"
SHELL_JOINER_TABLE = str.maketrans("", "", SHELL_JOINER_CHARS)
# AST node field inspected for leading docstrings (same contract as `ast.walk`
# checking `getattr(node, "body", None)`).
AST_BODY_FIELD = "body"
# Field values whose subtrees can never hold a string expression, sequence,
# `for` loop, or `body` list (zero-field AST nodes are also skipped via `_fields`).
AST_SKIP_TYPES = frozenset((str, int, bool, float, bytes, type(None), ast.Name, ast.alias, ast.Import, ast.ImportFrom))
SHELL_COMMENT_PREFIX = "#"
SHELL_CONTINUATION = "\\"
# What a Python f-string resolves to where a value goes; a kinds token that
# carries it is not one kind the check can name.
FORMAT_PLACEHOLDER = "{}"
# An `-o` value that opens with one of these is a value the check cannot read
# (`-o OUTPUT` with a name it cannot resolve, `f"{FMT}"`, `"$FMT"`), so it
# cannot show the read is a projection. A `jsonpath={}` opens with its
# projection and passes.
UNREAD_OUTPUT_MARKS = (FORMAT_PLACEHOLDER, SHELL_EXPANSION_MARK)

# Markdown reading: a fence opens on a line whose first non-blank characters
# (after quote markers and a bullet or numbered list marker) are a run of
# three or more backticks or tildes and closes on the next line whose run is
# the same character and at least as long (CommonMark; scripts/check_docs_prose.py
# reads fences the same way), so a ```` ```bash ```` quoted inside a
# ```` ````markdown ```` fence stays inside it; the lines between are shell
# lines. Outside fences, a code span is a run of backticks closed by a run of
# the same length, and may wrap onto the next line but not across a blank one
# (a paragraph ends there, so a stray backtick pairs with nothing past it).
FENCE_RE = re.compile(r"^[\s>*+-]*(?:\d+[.)]\s+)?(?P<fence>`{3,}|~{3,})")
CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(?P<code>(?:(?!\n\n).)+?)(?<!`)\1(?!`)", re.DOTALL)
# A span is read wherever it stands, so a line that quotes the shape only to
# warn against it carries this marker and its spans are skipped. It binds the
# line it is on (the line a span starts on), never a fence: a fence is a
# command to run, and a comment inside one is its content.
WARNING_MARKER = "<!-- cluster-reads-check: warning -->"
LINE_BREAK = "\n"
SPACE = " "

# The shrinking allow-list: `<path> <rule> <count> <reason>` per line, the
# path relative to the repository root, the rule as this check reports it,
# the count above zero, the reason the rest of the line. `#` lines and blank
# lines are ignored.
ALLOWLIST = REPO / "scripts" / "cluster_reads_allowlist.txt"
ALLOWLIST_FIELDS = 4
LIST_FILE_COMMENT_PREFIX = "#"
ALLOWLIST_MALFORMED_ERROR = "{allowlist}:{line}: expected `<path> <rule> <count> <reason>` with a count above zero, got {text!r}"
ALLOWLIST_UNKNOWN_RULE_ERROR = "{allowlist}:{line}: rule {rule!r} is not one of {rules}"
ALLOWLIST_DUPLICATE_ERROR = "{allowlist}:{line}: {path} already has an entry for {rule!r} at line {first}"
ALLOWLIST_MISSING_PATH_ERROR = "{allowlist}:{line}: {path} is not a file this check scans; remove the entry"
ALLOWLIST_RISE_ERROR = (
    "{path}: {found} finding(s) of rule {rule!r}, the allow-list entry at {allowlist}:{line} allows {allowed}; "
    "the list only shrinks, so convert enough of the {found} listed below to return to {allowed}"
)
ALLOWLIST_DROP_ERROR = (
    "{path}: {found} finding(s) of rule {rule!r}, the allow-list entry at {allowlist}:{line} allows {allowed}; "
    "lower the entry to {found}"
)
ALLOWLIST_CLEAN_ERROR = (
    "{path}: no finding of rule {rule!r} left, the allow-list entry at {allowlist}:{line} allows {allowed}; "
    "remove the entry"
)
UNPINNED_ERROR = (
    "{path}: {found} finding(s) of rule {rule!r} and no allow-list entry; convert the read, mark a Markdown span that "
    "only warns against it with " + WARNING_MARKER + " on its line, or pin it with a reason"
)
FINDING_LINE = "  {path}:{line}: {rule}: {text}"
HINT_LINE = "    {hint}"
COUNT_LINE = "{path} {rule} {count}"
NO_FILES_ERROR = "no .py/.sh/.md file found under {root}; the tree moved and this check scans nothing"
OK_MESSAGE = "cluster-reads-check: {files} file(s) read, {pinned} pinned finding(s), nothing new"


class Finding:
    """One whole-cluster read: where it is, which rule caught it, the argv as read."""

    __slots__ = ("path", "line", "rule", "text")

    def __init__(self, path: Path, line: int, rule: str, text: str) -> None:
        self.path = path
        self.line = line
        self.rule = rule
        self.text = text

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Finding({self.path!s}:{self.line}, {self.rule!r}, {self.text!r})"


class AllowlistEntry:
    """One pinned (path, rule) count and the allow-list line that carries it."""

    __slots__ = ("path", "rule", "count", "line")

    def __init__(self, path: str, rule: str, count: int, line: int) -> None:
        self.path = path
        self.rule = rule
        self.count = count
        self.line = line

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"AllowlistEntry({self.path} {self.rule} {self.count} @{self.line})"


# --- judging one argv -------------------------------------------------------

Token = str | None


def is_flag(token: Token) -> bool:
    return token is not None and token.startswith(FLAG_PREFIX) and token != FLAG_PREFIX


def flag_name(token: str) -> str:
    """`--output=json` -> `--output`; `-ojson` -> `-o`; a long flag is itself."""
    if token.startswith(LONG_FLAG_PREFIX):
        return token.split(FLAG_VALUE_SEPARATOR, 1)[0]
    return token[:SHORT_FLAG_LENGTH]


def flag_value(token: str, following: Token) -> tuple[Token, bool]:
    """The value a flag carries and whether it consumed the following token."""
    if token.startswith(LONG_FLAG_PREFIX):
        if FLAG_VALUE_SEPARATOR in token:
            return token.split(FLAG_VALUE_SEPARATOR, 1)[1], False
        return following, True
    if len(token) > SHORT_FLAG_LENGTH:
        return token[SHORT_FLAG_LENGTH:].lstrip(FLAG_VALUE_SEPARATOR), False
    return following, True


def is_kubectl(token: Token) -> bool:
    """`kubectl`, a path ending in it, or a shell variable naming it (`$KUBECTL`, `${KUBECTL:-kubectl}`)."""
    if token is None:
        return False
    if token == KUBECTL or token.endswith(KUBECTL_PATH_SUFFIX):
        return True
    return token.startswith(SHELL_EXPANSION_MARK) and KUBECTL in token.lower()


def get_argv_start(tokens: list[Token], bare_get: bool) -> int | None:
    """Index of the `get` verb when the tokens are a `kubectl get` argv, else None.

    `kubectl` may stand anywhere in the simple command (`KUBECONFIG=$KC
    kubectl ...`, `timeout 60 kubectl ...`). Between it and `get` only flags
    and their values may sit (`--kubeconfig x get ...`); any other word is
    another subcommand. With `bare_get`, the Python reading, a list that
    opens with `get` after assignments, `env` or tokens the check could not
    read (a spliced helper prefix) is an argv too: a helper prepends
    `kubectl`.
    """
    index = next((i for i, token in enumerate(tokens) if is_kubectl(token)), None)
    if index is None:
        if not bare_get:
            return None
        index = 0
        while index < len(tokens) and (
            tokens[index] is None or tokens[index] == ENV_COMMAND or ENV_ASSIGNMENT_RE.match(tokens[index])
        ):
            index += 1
        return index if index < len(tokens) and tokens[index] == GET else None
    index += 1
    while index < len(tokens):
        token = tokens[index]
        if token == GET:
            return index
        if not is_flag(token):
            return None
        _, consumed = flag_value(token, None)
        index += FLAG_WITH_VALUE_WIDTH if consumed and flag_name(token) in FLAGS_WITH_VALUE else 1
    return None


def judge(tokens: list[Token], python_argv: bool) -> str | None:
    """The rule a `kubectl get` argv breaks, or None.

    `python_argv` is the Python reading: a list may open with `get` (a helper
    prepends `kubectl`), and such a list that names no `-o` is handed to a
    helper that appends `-o json`, so it counts as full objects. A shell
    line, or a list that opens with `kubectl`, needs the `-o`; with none it
    is a table.
    """
    start = get_argv_start(tokens, bare_get=python_argv)
    if start is None:
        return None
    helper_argv = python_argv and not any(is_kubectl(token) for token in tokens[:start])
    positionals: list[Token] = []
    all_namespaces = False
    output: Token = None
    output_named = False
    paged = False
    raw_url: Token = None
    index = start + 1
    while index < len(tokens):
        token = tokens[index]
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if token in ALL_NAMESPACES_FLAGS:
            all_namespaces = True
            index += 1
            continue
        if (
            token is not None
            and token.startswith(ALL_NAMESPACES_SHORT_FLAG)
            and len(token) > SHORT_FLAG_LENGTH
            and token[SHORT_FLAG_LENGTH].isalpha()
        ):
            all_namespaces = True
            token = FLAG_PREFIX + token[SHORT_FLAG_LENGTH:]
        if is_flag(token):
            name = flag_name(token)
            value, consumed = flag_value(token, following)
            if name in OUTPUT_FLAGS:
                output, output_named = value, True
            elif name == CHUNK_SIZE_FLAG:
                # Only a literal `0` disables chunking; a value the check
                # cannot read (`str(CHUNK_SIZE)`, a parameter) was still written.
                paged = value != CHUNK_SIZE_DISABLED
            elif name == RAW_FLAG:
                raw_url = value
            index += FLAG_WITH_VALUE_WIDTH if consumed and name in FLAGS_WITH_VALUE else 1
            continue
        positionals.append(token)
        index += 1
    if raw_url is not None:
        if LIMIT_QUERY in raw_url or not RAW_COLLECTION_RE.match(raw_url):
            return None
        return RULE_UNPAGED
    if not all_namespaces or not positionals:
        return None
    # kubectl refuses a name with -A, so the first positional is the kinds
    # and anything after it is the value of a flag this check does not know.
    kinds = positionals[0]
    output_unread = output_named and (output is None or output.startswith(UNREAD_OUTPUT_MARKS))
    # A `kubectl`-led list that names no `-o` is a table only when every token
    # after the kinds is read: one the check cannot read (a spliced call, an
    # unreadable side of a `+`) may be the `-o json`.
    output_unread = output_unread or (not output_named and not helper_argv and None in positionals[1:])
    full_object = output in FULL_OBJECT_FORMATS if output_named else helper_argv
    if not full_object and not output_unread:
        return None
    if output_unread or kinds is None or FORMAT_PLACEHOLDER in kinds or SHELL_EXPANSION_MARK in kinds:
        return RULE_UNRESOLVED
    if NAME_SEPARATOR in kinds:
        return None
    if KIND_SEPARATOR in kinds or kinds == ALL_KINDS_ALIAS:
        return RULE_MULTI_KIND
    if paged:
        return None
    return RULE_UNPAGED


def render(tokens: list[Token]) -> str:
    return SPACE.join(FORMAT_PLACEHOLDER if token is None else token for token in tokens)


# --- Python: argv literals through ast -------------------------------------


class ModuleConstants:
    """The module's top-level names bound to a string or a sequence of strings."""

    def __init__(self, module: ast.Module) -> None:
        self.nodes: dict[str, ast.expr] = {}
        for statement in module.body:
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
                self.nodes[statement.targets[0].id] = statement.value
            elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.value is not None:
                self.nodes[statement.target.id] = statement.value
        self.resolving: set[str] = set()
        # A loop variable bound to each element of a literal sequence in turn
        # (`for kind in KINDS:`), so the body is judged once per element: the
        # loop's first and last line, its variable and the elements, indexed by
        # variable name and populated via `register_loop` during `python_findings`'s
        # breadth-first walk (every enclosing `for` is visited before its descendants).
        # The element in force while a literal is resolved sits in `bound`.
        self.loops_by_name: dict[str, list[tuple[int, int, str, list[str]]]] = {}
        self.bound: dict[str, str] = {}

    def register_loop(self, node: ast.For) -> None:
        """Record a `for` loop over a literal string sequence unless it shadows a module constant."""
        if isinstance(node.target, ast.Name) and node.target.id not in self.nodes:
            values = self.sequence(node.iter)
            if values and all(isinstance(value, str) for value in values):
                self.loops_by_name.setdefault(node.target.id, []).append(
                    (node.lineno, node.end_lineno or node.lineno, node.target.id, values)
                )

    def string(self, node: ast.expr) -> Token:
        """The string a node resolves to, or None."""
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            if node.id in self.bound:
                return self.bound[node.id]
            return self.named_string(node.id)
        if isinstance(node, ast.JoinedStr):
            parts = []
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    parts.append(value.value)
                elif isinstance(value, ast.FormattedValue) and (text := self.string(value.value)) is not None:
                    parts.append(text)
                else:
                    parts.append(FORMAT_PLACEHOLDER)
            return "".join(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            # A side the check cannot read stands as `{}`, as in an f-string,
            # so the literal half of `"kubectl get ... " + rest` is still read.
            left, right = self.string(node.left), self.string(node.right)
            if left is None and right is None:
                return None
            return (FORMAT_PLACEHOLDER if left is None else left) + (FORMAT_PLACEHOLDER if right is None else right)
        return None

    def named_string(self, name: str) -> Token:
        node = self.nodes.get(name)
        if node is None or name in self.resolving:
            return None
        self.resolving.add(name)
        try:
            return self.string(node)
        finally:
            self.resolving.discard(name)

    def sequence(self, node: ast.expr) -> list[Token] | None:
        """The tokens a node resolves to as a sequence, or None when it is not one the check can read."""
        if isinstance(node, (ast.List, ast.Tuple)):
            tokens: list[Token] = []
            for element in node.elts:
                if isinstance(element, ast.Starred):
                    tokens.extend(self.starred(element.value))
                else:
                    tokens.append(self.string(element))
            return tokens
        if isinstance(node, ast.Name):
            inner = self.nodes.get(node.id)
            if inner is None or node.id in self.resolving:
                return None
            self.resolving.add(node.id)
            try:
                return self.sequence(inner)
            finally:
                self.resolving.discard(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            # `KUBECTL_GET + [...]`: a side the check cannot read stands as one
            # unknown token, as a starred call does.
            left, right = self.sequence(node.left), self.sequence(node.right)
            if left is None and right is None:
                return None
            return ([None] if left is None else left) + ([None] if right is None else right)
        return None

    def starred(self, node: ast.expr) -> list[Token]:
        """What a `*expr` splices: a known sequence's tokens, both branches of a conditional, else one unknown."""
        if isinstance(node, ast.IfExp):
            return self.starred(node.body) + self.starred(node.orelse)
        resolved = self.sequence(node)
        return [None] if resolved is None else resolved

    def bindings(self, node: ast.expr) -> Iterator[dict[str, str]]:
        """Each binding of the loop variables a literal names directly, one per combination of the enclosing loops' elements.

        One empty binding when it names none; a loop variable that shadows a
        module constant is read as the constant, and one that shadows an outer
        loop's is read from the inner loop. A list or tuple names its
        elements; an f-string the values it formats.
        """
        if not self.loops_by_name:
            yield {}
            return
        names = {element.id for element in direct_names(node) if element.id in self.loops_by_name}
        if not names:
            yield {}
            return
        lineno = node.lineno
        enclosing = sorted(
            (loop for name in names for loop in self.loops_by_name[name] if loop[0] <= lineno <= loop[1]),
            key=lambda loop: loop[0],
        )
        if not enclosing:
            yield {}
            return
        for combination in itertools.product(*(loop[3] for loop in enclosing)):
            yield {loop[2]: value for loop, value in zip(enclosing, combination)}


def direct_names(node: ast.expr) -> list[ast.Name]:
    """The names a list, tuple, f-string or `+` of strings refers to directly."""
    if isinstance(node, ast.Name):
        return [node]
    if isinstance(node, ast.BinOp):
        return direct_names(node.left) + direct_names(node.right)
    if isinstance(node, ast.JoinedStr):
        elements = [value.value for value in node.values if isinstance(value, ast.FormattedValue)]
    else:
        elements = list(getattr(node, "elts", ()))
    return [element for element in elements if isinstance(element, ast.Name)]


def is_string_expression(node: ast.AST) -> bool:
    """A string literal, an f-string, or a `+` of them: text a shell line may be written as."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return is_string_expression(node.left) or is_string_expression(node.right)
    return isinstance(node, ast.JoinedStr)


def _append_shell_text_findings(findings: list[Finding], path: Path, lineno: int, text: str) -> None:
    for offset, line in enumerate(text.splitlines()):
        if not may_mention_kubectl(line):
            continue
        for argv in commands(line):
            rule = judge(argv, python_argv=False)
            if rule is not None:
                findings.append(Finding(path, lineno + offset, rule, render(argv)))


def _append_string_expr_findings(
    findings: list[Finding], path: Path, constants: ModuleConstants, node: ast.expr
) -> None:
    for binding in constants.bindings(node):
        constants.bound = binding
        resolved = constants.string(node)
        constants.bound = {}
        if resolved is not None and KUBECTL in resolved:
            _append_shell_text_findings(findings, path, node.lineno, resolved)


def _append_sequence_findings(
    findings: list[Finding], path: Path, constants: ModuleConstants, node: ast.expr
) -> None:
    for binding in constants.bindings(node):
        constants.bound = binding
        tokens = constants.sequence(node)
        constants.bound = {}
        if tokens is not None:
            rule = judge(tokens, python_argv=True)
            if rule is not None:
                findings.append(Finding(path, node.lineno, rule, render(tokens)))


def python_findings(path: Path, text: str) -> list[Finding]:
    try:
        module = ast.parse(text, filename=str(path))
    except SyntaxError:
        return []
    constants = ModuleConstants(module)
    docstrings: set[int] = set()
    findings: list[Finding] = []
    # Single breadth-first pass matching `ast.walk`: every `for` loop, `body`
    # docstring, and enclosing expression is popped before its descendants, and
    # same-line findings keep their breadth-first order. Handled string
    # expressions simply omit their children from the queue; `skip_seq_and_binop`
    # is True beneath a non-string `+` so nested lists, tuples, and `+`
    # expressions are not judged again on their own (while leaf strings and
    # f-strings beneath it still are).
    queue: deque[tuple[ast.AST, bool]] = deque(((module, False),))
    popleft = queue.popleft
    append = queue.append
    while queue:
        node, skip_seq_and_binop = popleft()
        node_type = type(node)
        if node_type is ast.Constant:
            if id(node) not in docstrings:
                _append_shell_text_findings(findings, path, node.lineno, node.value)
            continue
        if node_type is ast.JoinedStr:
            _append_string_expr_findings(findings, path, constants, node)
            continue
        if not skip_seq_and_binop and node_type is ast.BinOp and type(node.op) is ast.Add:
            if is_string_expression(node):
                _append_string_expr_findings(findings, path, constants, node)
                continue
            _append_sequence_findings(findings, path, constants, node)
            skip_seq_and_binop = True
        elif not skip_seq_and_binop and (node_type is ast.List or node_type is ast.Tuple):
            _append_sequence_findings(findings, path, constants, node)
        elif node_type is ast.For:
            constants.register_loop(node)
        node_dict = node.__dict__
        if AST_BODY_FIELD in node_dict:
            body = node_dict[AST_BODY_FIELD]
            if (
                type(body) is list
                and body
                and type(body[0]) is ast.Expr
                and type(body[0].value) is ast.Constant
                and type(body[0].value.value) is str
                and KUBECTL in body[0].value.value
            ):
                docstrings.add(id(body[0].value))
        for field in node._fields:
            child = node_dict.get(field)
            child_type = type(child)
            if child_type is list:
                for item in child:
                    item_type = type(item)
                    if item_type is ast.Constant:
                        if type(item.value) is str and KUBECTL in item.value:
                            append((item, skip_seq_and_binop))
                    elif item_type not in AST_SKIP_TYPES and isinstance(item, ast.AST) and item._fields:
                        append((item, skip_seq_and_binop))
            elif child_type is ast.Constant:
                if type(child.value) is str and KUBECTL in child.value:
                    append((child, skip_seq_and_binop))
            elif child_type not in AST_SKIP_TYPES and isinstance(child, ast.AST) and child._fields:
                append((child, skip_seq_and_binop))
    # The walk is breadth-first; the report reads in line order.
    return sorted(findings, key=lambda finding: finding.line)


# --- shell lines and Markdown code -----------------------------------------


def shell_tokens(line: str) -> list[str]:
    line = PLACEHOLDER_RE.sub(lambda match: SHELL_EXPANSION_MARK + PLACEHOLDER_JOIN.join(match.group(1).split()), line)
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return line.split()


def takes_next_token(token: Token) -> bool:
    """A flag written without `=` whose value is the token after it."""
    return is_flag(token) and FLAG_VALUE_SEPARATOR not in token and flag_name(token) in FLAGS_WITH_VALUE


def commands(line: str) -> Iterator[list[Token]]:
    """Each simple command on a shell line, as its tokens.

    A quoted word that holds a whole command (`bash -c "kubectl ..."`, a
    JSON example's `"command": "kubectl ..."`) is read as a line of its own
    as well as standing in the command it is an argument of.
    """
    current: list[Token] = []
    for token in shell_tokens(line):
        if token and set(token) <= SHELL_PUNCTUATION:
            if (
                current
                and token[0] in REDIRECT_CHARS
                and current[-1].isdecimal()
                and not (len(current) > 1 and takes_next_token(current[-2]))
            ):
                current.pop()
            if current:
                yield current
            current = []
        else:
            if KUBECTL in token and QUOTED_COMMAND_RE.search(token):
                yield from commands(token.rstrip(QUOTED_COMMAND_GLUE))
            current.append(token)
    if current:
        yield current


def joined_lines(lines: Iterable[tuple[int, str]]) -> Iterator[tuple[int, str]]:
    """(first line number, text) with backslash continuations joined onto the line that opened them."""
    start: int | None = None
    buffer: list[str] = []
    for number, line in lines:
        stripped = line.rstrip()
        if stripped.endswith(SHELL_CONTINUATION):
            if start is None:
                start = number
            buffer.append(stripped[: -len(SHELL_CONTINUATION)])
            continue
        if start is not None:
            buffer.append(line)
            yield start, SPACE.join(buffer)
            start, buffer = None, []
        else:
            yield number, line
    if start is not None:
        yield start, SPACE.join(buffer)


def may_mention_kubectl(text: str) -> bool:
    """True when `text` can yield a token containing `kubectl` after placeholder and shell lexing."""
    lower = text.lower()
    return KUBECTL in lower or KUBECTL in lower.translate(SHELL_JOINER_TABLE)


def shell_line_findings(path: Path, lines: Iterable[tuple[int, str]]) -> list[Finding]:
    findings = []
    for number, line in joined_lines(lines):
        if line.lstrip().startswith(SHELL_COMMENT_PREFIX) or not may_mention_kubectl(line):
            continue
        for argv in commands(line):
            rule = judge(argv, python_argv=False)
            if rule is not None:
                findings.append(Finding(path, number, rule, render(argv)))
    return findings


def shell_findings(path: Path, text: str) -> list[Finding]:
    if not may_mention_kubectl(text):
        return []
    return shell_line_findings(path, enumerate(text.splitlines(), start=1))


def markdown_code(text: str) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """(fenced lines, code spans) of a Markdown page, each with the line it starts on."""
    fenced: list[tuple[int, str]] = []
    prose: list[tuple[int, str]] = []
    opener: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        match = FENCE_RE.match(line)
        if match:
            fence = match.group("fence")
            if opener is None:
                opener = fence
                continue
            if fence[0] == opener[0] and len(fence) >= len(opener):
                opener = None
                continue
        (fenced if opener is not None else prose).append((number, line))
    spans: list[tuple[int, str]] = []
    joined = LINE_BREAK.join(line for _, line in prose)
    offsets = [0]
    for _, line in prose:
        offsets.append(offsets[-1] + len(line) + len(LINE_BREAK))
    for match in CODE_SPAN_RE.finditer(joined):
        index = bisect.bisect_right(offsets, match.start()) - 1
        if WARNING_MARKER in prose[index][1]:
            continue
        spans.append((prose[index][0], match.group("code").replace(LINE_BREAK, SPACE)))
    return fenced, spans


def markdown_findings(path: Path, text: str) -> list[Finding]:
    if not may_mention_kubectl(text):
        return []
    fenced, spans = markdown_code(text)
    return shell_line_findings(path, fenced) + shell_line_findings(path, spans)


# --- the tree and the allow-list -------------------------------------------


def scanned_files(root: Path = SCAN_ROOT) -> list[Path]:
    """Every file under the root the check reads, in path order."""
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in SCAN_SUFFIXES:
            continue
        relative = path.relative_to(root).as_posix()
        if relative.startswith(SKIP_PATH_PREFIXES) or TESTDATA_DIR in path.relative_to(root).parts:
            continue
        if path.suffix == PYTHON_SUFFIX and path.name.startswith(TEST_FILE_PREFIX):
            continue
        files.append(path)
    return files


def file_findings(path: Path) -> list[Finding]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == PYTHON_SUFFIX:
        return python_findings(path, text)
    if path.suffix == SHELL_SUFFIX:
        return shell_findings(path, text)
    return markdown_findings(path, text)


def display_path(path: Path, base: Path = REPO) -> str:
    """The path as the report and the allow-list write it: relative to the scanned tree's parent when under it."""
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def list_file_lines(path: Path) -> Iterator[tuple[int, str]]:
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if line and not line.startswith(LIST_FILE_COMMENT_PREFIX):
            yield number, line


def load_allowlist(path: Path, scanned: set[str], base: Path = REPO) -> tuple[list[AllowlistEntry], list[str]]:
    """Every entry of the allow-list, and the lines that are not one."""
    entries: list[AllowlistEntry] = []
    errors: list[str] = []
    seen: dict[tuple[str, str], int] = {}
    shown = display_path(path, base)
    for number, line in list_file_lines(path):
        fields = line.split(None, ALLOWLIST_FIELDS - 1)
        count = int(fields[2]) if len(fields) == ALLOWLIST_FIELDS and fields[2].isdecimal() else 0
        if count < 1:
            errors.append(ALLOWLIST_MALFORMED_ERROR.format(allowlist=shown, line=number, text=line))
            continue
        entry_path, rule = fields[0], fields[1]
        if rule not in RULES:
            errors.append(ALLOWLIST_UNKNOWN_RULE_ERROR.format(allowlist=shown, line=number, rule=rule, rules=", ".join(RULES)))
            continue
        if (entry_path, rule) in seen:
            errors.append(ALLOWLIST_DUPLICATE_ERROR.format(allowlist=shown, line=number, path=entry_path, rule=rule, first=seen[(entry_path, rule)]))
            continue
        seen[(entry_path, rule)] = number
        if entry_path not in scanned:
            errors.append(ALLOWLIST_MISSING_PATH_ERROR.format(allowlist=shown, line=number, path=entry_path))
            continue
        entries.append(AllowlistEntry(entry_path, rule, count, number))
    return entries, errors


def counts_by_path_rule(findings: Iterable[Finding], base: Path) -> dict[tuple[str, str], list[Finding]]:
    grouped: dict[tuple[str, str], list[Finding]] = {}
    for finding in findings:
        grouped.setdefault((display_path(finding.path, base), finding.rule), []).append(finding)
    return grouped


def check(root: Path = SCAN_ROOT, allowlist: Path = ALLOWLIST) -> tuple[list[str], int, int]:
    """(errors, files read, pinned findings) for the tree under the root against the allow-list.

    Paths are written relative to the root's parent, so the tree `agents/`
    reads as `agents/...` whether it is the repository's or a fixture's.
    """
    base = root.parent
    files = scanned_files(root)
    if not files:
        return [NO_FILES_ERROR.format(root=display_path(root, base))], 0, 0
    findings: list[Finding] = []
    for path in files:
        findings.extend(file_findings(path))
    grouped = counts_by_path_rule(findings, base)
    entries, errors = load_allowlist(allowlist, {display_path(path, base) for path in files}, base)
    shown = display_path(allowlist, base)
    pinned = 0
    covered: set[tuple[str, str]] = set()
    for entry in entries:
        key = (entry.path, entry.rule)
        covered.add(key)
        found = grouped.get(key, [])
        context = dict(path=entry.path, rule=entry.rule, allowlist=shown, line=entry.line, allowed=entry.count, found=len(found))
        if not found:
            errors.append(ALLOWLIST_CLEAN_ERROR.format(**context))
        elif len(found) > entry.count:
            errors.append(ALLOWLIST_RISE_ERROR.format(**context))
            errors.extend(finding_lines(found, base))
        elif len(found) < entry.count:
            errors.append(ALLOWLIST_DROP_ERROR.format(**context))
        else:
            pinned += len(found)
    for key in sorted(grouped):
        if key in covered:
            continue
        found = grouped[key]
        errors.append(UNPINNED_ERROR.format(path=key[0], rule=key[1], found=len(found)))
        errors.extend(finding_lines(found, base))
    return errors, len(files), pinned


def finding_lines(found: list[Finding], base: Path) -> list[str]:
    lines = [FINDING_LINE.format(path=display_path(f.path, base), line=f.line, rule=f.rule, text=f.text) for f in found]
    lines.append(HINT_LINE.format(hint=RULE_HINTS[found[0].rule]))
    return lines


def count_lines(root: Path = SCAN_ROOT) -> list[str]:
    """`<path> <rule> <count>` for every (file, rule) with findings: the allow-list's first three fields."""
    findings: list[Finding] = []
    for path in scanned_files(root):
        findings.extend(file_findings(path))
    grouped = counts_by_path_rule(findings, root.parent)
    return [COUNT_LINE.format(path=path, rule=rule, count=len(found)) for (path, rule), found in sorted(grouped.items())]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=SCAN_ROOT, help="the tree to read (default: agents/)")
    parser.add_argument("--allowlist", type=Path, default=ALLOWLIST, help="the pinned findings (default: scripts/cluster_reads_allowlist.txt)")
    parser.add_argument("--counts", action="store_true", help="print `<path> <rule> <count>` per finding group instead of checking")
    args = parser.parse_args(argv)
    if args.counts:
        for line in count_lines(args.root):
            print(line)
        return 0
    errors, files, pinned = check(args.root, args.allowlist)
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print(OK_MESSAGE.format(files=files, pinned=pinned))
    return 0


if __name__ == "__main__":
    sys.exit(main())
