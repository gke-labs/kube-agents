"""Guard that a2a and ghes-proxy Go Dockerfiles strip binaries with -s and -w."""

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
GO_BUILD_RE = re.compile(r"\bgo\s+build\b")
GO_BUILD_TOKEN = "go"
BUILD_SUBCOMMAND = "build"
GO_BUILD_ARGS_OFFSET = 2
LDFLAGS_FLAG = "-ldflags"
LDFLAGS_PREFIX = "-ldflags="
DOUBLE_DASH_LDFLAGS_FLAG = "--ldflags"
DOUBLE_DASH_LDFLAGS_PREFIX = "--ldflags="
REQUIRED_STRIP_FLAGS = frozenset({"-s", "-w"})
COMMAND_SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
LINE_CONTINUATION_RE = re.compile(r"\\\r?\n")


def _dockerfile_run_commands(text: str) -> list[str]:
    """Return joined RUN shell bodies, ignoring comment lines."""
    uncommented = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    joined = LINE_CONTINUATION_RE.sub(" ", uncommented)
    bodies: list[str] = []
    for raw in joined.splitlines():
        match = RUN_INSTRUCTION_RE.match(raw.strip())
        if match:
            bodies.append(match.group(1))
    return bodies


def _tokenize_shell(body: str) -> list[str]:
    """Split a POSIX shell command line, separating unspaced operators like `&&` and `;`."""
    lexer = shlex.shlex(body, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    return list(lexer)


def _go_build_commands(text: str, *, source: str = "<dockerfile>") -> list[list[str]]:
    """Extract argv slices for each `go build` invocation inside a Dockerfile RUN line."""
    commands: list[list[str]] = []
    for body in _dockerfile_run_commands(text):
        try:
            tokens = _tokenize_shell(body)
        except ValueError as exc:
            if GO_BUILD_RE.search(body):
                raise AssertionError(f"{source}: failed to parse RUN containing `go build`: {exc}") from exc
            continue
        idx = 0
        while idx + 1 < len(tokens):
            if tokens[idx] == GO_BUILD_TOKEN and tokens[idx + 1] == BUILD_SUBCOMMAND:
                end = idx + GO_BUILD_ARGS_OFFSET
                while end < len(tokens) and tokens[end] not in COMMAND_SEPARATORS:
                    end += 1
                commands.append(tokens[idx:end])
                idx = end
                continue
            idx += 1
    return commands


def _missing_strip_flags(argv: list[str]) -> set[str]:
    """Return whichever of `-s` / `-w` are absent from a `go build` command's -ldflags."""
    # Go's flag package uses the last -ldflags/--ldflags value when repeated.
    last_ldflags = ""
    idx = GO_BUILD_ARGS_OFFSET
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--":
            break
        if tok.startswith(LDFLAGS_PREFIX):
            last_ldflags = tok[len(LDFLAGS_PREFIX) :]
        elif tok.startswith(DOUBLE_DASH_LDFLAGS_PREFIX):
            last_ldflags = tok[len(DOUBLE_DASH_LDFLAGS_PREFIX) :]
        elif tok in (LDFLAGS_FLAG, DOUBLE_DASH_LDFLAGS_FLAG) and idx + 1 < len(argv):
            last_ldflags = argv[idx + 1]
            idx += 1
        idx += 1
    try:
        link_tokens = set(shlex.split(last_ldflags, comments=False, posix=True))
    except ValueError:
        return set(REQUIRED_STRIP_FLAGS)
    return set(REQUIRED_STRIP_FLAGS) - link_tokens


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
            cmds = _go_build_commands(path.read_text(encoding="utf-8"), source=rel)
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
        sample = """
        # go build -o /ignored .
        RUN CGO_ENABLED=0 go build -trimpath -o /out/a ./cmd/a \\
         && CGO_ENABLED=0 go build -trimpath -ldflags="-s" -o /out/b ./cmd/b \\
         && CGO_ENABLED=0 go build -trimpath --ldflags "-w -s -X main.v=1" -o /out/c ./cmd/c \\
         && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -ldflags="-s" -o /out/d ./cmd/d;go build -o /out/e .
        """
        cmds = _go_build_commands(sample)
        self.assertEqual(len(cmds), 5)
        self.assertEqual(_missing_strip_flags(cmds[0]), {"-s", "-w"})
        self.assertEqual(_missing_strip_flags(cmds[1]), {"-w"})
        self.assertEqual(_missing_strip_flags(cmds[2]), set())
        self.assertEqual(_missing_strip_flags(cmds[3]), {"-w"})
        self.assertEqual(_missing_strip_flags(cmds[4]), {"-s", "-w"})


if __name__ == "__main__":
    unittest.main()
