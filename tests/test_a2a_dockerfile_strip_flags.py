"""Guard that shipped a2a and ghes-proxy Go builds pass -s and -w in -ldflags."""

from __future__ import annotations

import pathlib
import re
import shlex
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
A2A_DIR = REPO_ROOT / "a2a"
DOCKERFILE_PREFIX = "Dockerfile"
DOCKERIGNORE_SUFFIX = ".dockerignore"
GHES_PROXY_DOCKERFILE = REPO_ROOT / "hack" / "ghes-proxy" / "Dockerfile"
EXPECTED_GO_DOCKERFILES = frozenset(
    {
        "a2a/Dockerfile.authcallout",
        "a2a/Dockerfile.dispatcher",
        "a2a/Dockerfile.gateway",
        "a2a/Dockerfile.hermes-bridge",
        "a2a/Dockerfile.teams-inbound",
        "a2a/Dockerfile.tools",
        "a2a/Dockerfile.verifier",
        "a2a/Dockerfile.web-console",
        "a2a/Dockerfile.worker",
        "hack/ghes-proxy/Dockerfile",
    }
)
RUN_INSTRUCTION_RE = re.compile(r"^RUN\s+(.*)$", re.IGNORECASE)
GO_BUILD_RE = re.compile(
    r"""\bgo\s+(?:--?C(?:=|\s+)(?:"[^"]*"|'[^']*'|\S+)\s+)?build\b"""
)
GO_BUILD_TOKEN = "go"
GO_CHDIR_FLAGS = frozenset({"-C", "--C"})
GO_CHDIR_PREFIXES = ("-C=", "--C=")
GO_CHDIR_ARG_STEP = 2
BUILD_SUBCOMMAND = "build"
END_OF_FLAGS = "--"
COMMENT_PREFIX = "#"
SINGLE_QUOTE = "'"
DOUBLE_QUOTE = '"'
BACKSLASH = "\\"
WORD_START_DELIMITERS = frozenset({" ", "\t", ";", "|", "&", "("})
DEFAULT_SOURCE = "<dockerfile>"
UTF8_ENCODING = "utf-8"
LDFLAGS_FLAG = "-ldflags"
LDFLAGS_PREFIX = "-ldflags="
DOUBLE_DASH_LDFLAGS_FLAG = "--ldflags"
DOUBLE_DASH_LDFLAGS_PREFIX = "--ldflags="
FLAG_PREFIX = "-"
DOUBLE_FLAG_PREFIX = "--"
EQUALS_SIGN = "="
GO_BOOL_TRUE_VALUES = frozenset({"1", "t", "T", "true", "TRUE", "True"})
REQUIRED_STRIP_FLAGS = frozenset({"-s", "-w"})
# Common value-taking `cmd/link` flags so a following `-s`/`-w` argument is not misread as stripping.
LINK_VALUE_FLAGS = frozenset(
    {
        "-B",
        "-E",
        "-H",
        "-I",
        "-L",
        "-R",
        "-T",
        "-X",
        "-buildid",
        "-buildmode",
        "-extar",
        "-extld",
        "-extldflags",
        "-importcfg",
        "-installsuffix",
        "-k",
        "-linkmode",
        "-o",
        "-pluginpath",
        "-r",
        "-tmpdir",
    }
)
# Exact build-stage-only `go build` commands whose output is never copied into a runtime stage.
UNSHIPPED_BUILD_COMMANDS = frozenset(
    {
        (
            "a2a/Dockerfile.worker",
            (
                "go",
                "-C",
                "/licenses",
                "build",
                "-o",
                "/usr/local/bin/go-licenses",
                "github.com/google/go-licenses/v2",
            ),
        ),
    }
)
COMMAND_SEPARATOR_CHARS = frozenset({";", "|", "&", "(", ")"})
LINE_CONTINUATION_RE = re.compile(r"\\[ \t]*\n(?:[ \t]*\n)*")


def _dockerfile_run_commands(text: str) -> list[str]:
    """Return joined RUN shell bodies, ignoring full-line comments."""
    uncommented = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith(COMMENT_PREFIX)
    )
    joined = LINE_CONTINUATION_RE.sub(" ", uncommented)
    bodies: list[str] = []
    for raw in joined.splitlines():
        match = RUN_INSTRUCTION_RE.match(raw.strip())
        if match:
            bodies.append(match.group(1))
    return bodies


def _strip_inline_comment(body: str) -> str:
    """Drop an unquoted POSIX shell `#` comment starting at a word boundary."""
    in_single = False
    in_double = False
    escaped = False
    at_word_start = True
    for idx, ch in enumerate(body):
        if escaped:
            escaped = False
            at_word_start = False
            continue
        if in_single:
            if ch == SINGLE_QUOTE:
                in_single = False
            continue
        if ch == BACKSLASH:
            escaped = True
            at_word_start = False
            continue
        if in_double:
            if ch == DOUBLE_QUOTE:
                in_double = False
            continue
        if ch == COMMENT_PREFIX and at_word_start:
            return body[:idx]
        if ch == SINGLE_QUOTE:
            in_single = True
            at_word_start = False
        elif ch == DOUBLE_QUOTE:
            in_double = True
            at_word_start = False
        else:
            at_word_start = ch in WORD_START_DELIMITERS
    return body


def _tokenize_shell(body: str) -> list[str]:
    """Split a POSIX shell command line after stripping unquoted word-start `#` comments."""
    lexer = shlex.shlex(_strip_inline_comment(body), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _is_command_separator(token: str) -> bool:
    """True when a shlex token consists solely of shell command-separator characters."""
    return bool(token) and all(ch in COMMAND_SEPARATOR_CHARS for ch in token)


def _go_build_args_start(tokens: list[str], idx: int) -> int | None:
    """If `tokens[idx:]` starts a `go [-C dir] build` command, return the index after `build`."""
    if idx >= len(tokens) or tokens[idx] != GO_BUILD_TOKEN:
        return None
    cursor = idx + 1
    if cursor < len(tokens):
        tok = tokens[cursor]
        if tok in GO_CHDIR_FLAGS:
            if cursor + 1 >= len(tokens) or _is_command_separator(tokens[cursor + 1]):
                return None
            cursor += GO_CHDIR_ARG_STEP
        elif tok.startswith(GO_CHDIR_PREFIXES):
            cursor += 1
    if cursor < len(tokens) and tokens[cursor] == BUILD_SUBCOMMAND:
        return cursor + 1
    return None


def _go_build_commands(text: str, *, source: str = DEFAULT_SOURCE) -> list[list[str]]:
    """Extract argv slices for each shipped `go build` invocation inside a RUN line."""
    commands: list[list[str]] = []
    for body in _dockerfile_run_commands(text):
        stripped = _strip_inline_comment(body)
        try:
            tokens = _tokenize_shell(stripped)
        except ValueError as exc:
            if GO_BUILD_RE.search(stripped):
                raise AssertionError(
                    f"{source}: failed to parse RUN containing `go build`: {exc}"
                ) from exc
            continue
        idx = 0
        while idx < len(tokens):
            args_start = _go_build_args_start(tokens, idx)
            if args_start is not None:
                end = args_start
                while end < len(tokens) and not _is_command_separator(tokens[end]):
                    end += 1
                argv = tokens[idx:end]
                if (source, tuple(argv)) not in UNSHIPPED_BUILD_COMMANDS:
                    commands.append(argv)
                idx = end
                continue
            idx += 1
    return commands


def _missing_strip_flags(argv: list[str]) -> set[str]:
    """Return whichever of `-s` / `-w` are absent from a `go build` command's -ldflags."""
    # For unpatterned flags, Go's flag package uses the last -ldflags/--ldflags value;
    # patterned values (`pattern=...`) are rejected conservatively below.
    args_start = _go_build_args_start(argv, 0)
    if args_start is None:
        return set(REQUIRED_STRIP_FLAGS)
    last_ldflags = ""
    idx = args_start
    while idx < len(argv):
        tok = argv[idx]
        if tok == END_OF_FLAGS:
            break
        if tok.startswith(LDFLAGS_PREFIX):
            last_ldflags = tok[len(LDFLAGS_PREFIX) :]
        elif tok.startswith(DOUBLE_DASH_LDFLAGS_PREFIX):
            last_ldflags = tok[len(DOUBLE_DASH_LDFLAGS_PREFIX) :]
        elif tok in (LDFLAGS_FLAG, DOUBLE_DASH_LDFLAGS_FLAG) and idx + 1 < len(argv):
            last_ldflags = argv[idx + 1]
            idx += 1
        idx += 1
    # A non-flag prefix (including `pattern = ...` or leading quotes) scopes or invalidates -ldflags.
    if not last_ldflags.lstrip().startswith(FLAG_PREFIX):
        return set(REQUIRED_STRIP_FLAGS)
    try:
        link_tokens = shlex.split(last_ldflags, comments=False, posix=True)
    except ValueError:
        return set(REQUIRED_STRIP_FLAGS)
    enabled: set[str] = set()
    idx = 0
    while idx < len(link_tokens):
        tok = link_tokens[idx]
        if tok == END_OF_FLAGS:
            break
        if not tok.startswith(FLAG_PREFIX):
            idx += 1
            continue
        name_and_val = (
            tok[len(DOUBLE_FLAG_PREFIX) :]
            if tok.startswith(DOUBLE_FLAG_PREFIX)
            else tok[len(FLAG_PREFIX) :]
        )
        if EQUALS_SIGN in name_and_val:
            name, raw_val = name_and_val.split(EQUALS_SIGN, 1)
            canonical = f"{FLAG_PREFIX}{name}"
            if canonical in REQUIRED_STRIP_FLAGS:
                if raw_val in GO_BOOL_TRUE_VALUES:
                    enabled.add(canonical)
                else:
                    enabled.discard(canonical)
        else:
            canonical = f"{FLAG_PREFIX}{name_and_val}"
            if canonical in REQUIRED_STRIP_FLAGS:
                enabled.add(canonical)
            elif canonical in LINK_VALUE_FLAGS:
                idx += 1
        idx += 1
    return set(REQUIRED_STRIP_FLAGS) - enabled


class GoDockerfileStripFlagsTest(unittest.TestCase):
    def test_a2a_and_ghes_proxy_go_builds_strip_symbols_and_dwarf(self) -> None:
        candidates = sorted(
            path
            for path in A2A_DIR.iterdir()
            if path.is_file()
            and path.name.startswith(DOCKERFILE_PREFIX)
            and not path.name.endswith(DOCKERIGNORE_SUFFIX)
        )
        candidates.append(GHES_PROXY_DOCKERFILE)

        checked: set[str] = set()
        failures: list[str] = []
        for path in candidates:
            rel = path.relative_to(REPO_ROOT).as_posix()
            cmds = _go_build_commands(path.read_text(encoding=UTF8_ENCODING), source=rel)
            if not cmds:
                continue
            checked.add(rel)
            for argv in cmds:
                missing = sorted(_missing_strip_flags(argv))
                if missing:
                    failures.append(f"{rel}: missing {missing} in {' '.join(argv)}")

        self.assertTrue(
            EXPECTED_GO_DOCKERFILES.issubset(checked),
            f"missing expected Go Dockerfiles: {sorted(EXPECTED_GO_DOCKERFILES - checked)}",
        )
        self.assertEqual(failures, [])

    def test_parser_rejects_unstripped_and_partial_and_accepts_both_orders(self) -> None:
        sample = (
            """
        # go build -o /ignored .
        RUN echo "unterminated without target
        RUN echo ok # replaced go build
        RUN go -C /licenses build -o /usr/local/bin/go-licenses github.com/google/go-licenses/v2
        RUN V=${FOO#v} CGO_ENABLED=0 go build -trimpath -o /out/a ./cmd/a """
            + "\\ \n\n"
            + """         && CGO_ENABLED=0 go build -trimpath -ldflags="-s" -o /out/b ./cmd/b \\
         && CGO_ENABLED=0 go build -trimpath --ldflags "-w -s -X main.v=1" -o /out/c ./cmd/c \\
         && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -ldflags="-s" -o /out/d ./cmd/d;go -C /src build -ldflags="-s -w" -o /out/e .
        RUN go --C=/src build -o /out/e2 .
        RUN go build -- -ldflags="-s -w" .
        RUN go build --ldflags="-s -w" -o /out/f . # don't strip
        RUN go build -o /out/g . # TODO: -ldflags="-s -w"
        RUN echo "#" && echo 'it' && echo \\# && go build -o /out/h .
        RUN go -C /licenses build -o /out/ ./cmd/app github.com/google/go-licenses/v2
        RUN (cd /src && go build -o /out/i .); go build -ldflags="-s -w" -o /out/j .
        RUN (cd /src && go build -ldflags="-s -w" -o /out/k .)&& go build -o /out/l .
        RUN go build -ldflags="-s -w -s=false" -o /out/m .
        RUN go build -ldflags="-s -w --w=false" -o /out/n .
        RUN go build -ldflags="-s=false -s -w" -o /out/o .
        RUN go build -ldflags="other/pkg=-X a=b -s -w" -o /out/p .
        RUN go build -ldflags="other/pkg = -s -w" -o /out/p2 .
        RUN go build -ldflags="-w -extldflags -s" -o /out/p3 .
        RUN go build -ldflags="-s=true --w=1" -o /out/p4 .
        RUN go build -ldflags="--s --w" -o /out/p5 .
        RUN go build -ldflags="-s -- -w" -o /out/q .
        RUN go build 2>&1 -ldflags="-s -w" -o /out/r .
        """
        )
        cmds = _go_build_commands(sample, source="a2a/Dockerfile.worker")
        expected = [
            {"-s", "-w"},  # a
            {"-w"},  # b
            set(),  # c
            {"-w"},  # d
            set(),  # e (go -C /src build -ldflags="-s -w")
            {"-s", "-w"},  # e2 (go --C=/src build)
            {"-s", "-w"},  # -- stops flag scan
            set(),  # f (inline comment with apostrophe stripped)
            {"-s", "-w"},  # g (inline comment does not supply -ldflags)
            {"-s", "-w"},  # h (quoted/escaped # does not truncate)
            {"-s", "-w"},  # multi-package with go-licenses is NOT exempt
            {"-s", "-w"},  # i: compound `);` separator splits subshell from next build
            set(),  # j: build after `);` is parsed independently
            set(),  # k: compound `)&&` separator splits subshell from next build
            {"-s", "-w"},  # l: unstripped build after `)&&` is caught
            {"-s"},  # m: -s=false cancels earlier -s
            {"-w"},  # n: --w=false cancels earlier -w
            set(),  # o: later -s re-enables earlier -s=false
            {"-s", "-w"},  # p: patterned -ldflags rejected conservatively
            {"-s", "-w"},  # p2: patterned -ldflags with spaces around `=` rejected
            {"-s"},  # p3: -s consumed as -extldflags argument is not counted as stripping
            set(),  # p4: explicit =true/=1 boolean values enable stripping
            set(),  # p5: double-dash --s/--w enable stripping
            {"-w"},  # q: -- stops linker flag scan
            set(),  # r: leading 2>&1 redirection does not split before -ldflags
        ]
        self.assertEqual([_missing_strip_flags(cmd) for cmd in cmds], expected)

        # Unshipped exemption is scoped strictly to a2a/Dockerfile.worker.
        go_licenses_line = (
            "RUN go -C /licenses build -o /usr/local/bin/go-licenses"
            " github.com/google/go-licenses/v2\n"
        )
        self.assertEqual(
            len(_go_build_commands(go_licenses_line, source="a2a/Dockerfile.gateway")), 1
        )
        self.assertEqual(_go_build_commands("RUN echo go -C && build\n"), [])
        self.assertEqual(_go_build_commands("RUN (echo go -C); build\n"), [])
        self.assertEqual(_missing_strip_flags([]), {"-s", "-w"})
        self.assertEqual(
            _missing_strip_flags(["go", "build", "-ldflags", "'unclosed"]), {"-s", "-w"}
        )
        self.assertEqual(
            _missing_strip_flags(["go", "build", "-ldflags", "-s 'unclosed"]), {"-s", "-w"}
        )
        with self.assertRaises(AssertionError):
            _go_build_commands('RUN go -C "my dir" build -o "unclosed .')


if __name__ == "__main__":
    unittest.main()
