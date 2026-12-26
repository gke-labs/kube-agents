"""No image the repository builds carries the prototype agent SDK harness.

The worker image used to install @anthropic-ai/claude-agent-sdk and run its
native binary as the session and profile worker's harness. That harness was
removed (#6707), core-agent is the worker's harness, and a pod that names
claude-code is refused. These tests keep it out of every image: no Dockerfile installs any
@anthropic-ai package, runs Claude Code's install script, or copies a claude
binary or the vendored harness tree; the worker image ships no Claude Code
home (~/.claude, CLAUDE_CONFIG_DIR); and the package directory the worker
image installed it from is gone.
"""

from __future__ import annotations

import re
import shlex
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
# Any @anthropic-ai package.
_SDK_PACKAGE = re.compile(r"@anthropic-ai/")
# In a RUN: Claude Code's install script or its SDK or CLI package by name.
_CLAUDE_PACKAGE = re.compile(r"claude\.ai/install|claude[-_]agent[-_]sdk|claude[-_]code\b", re.IGNORECASE)
# An npm package argument that is Claude Code: claude itself, with or without
# a version.
_NPM_CLAUDE = re.compile(r"claude(@[\w.^~<>=-]+)?", re.IGNORECASE)
# A file name that is the claude binary or a release asset of it: claude
# itself, or claude- / claude. with a platform, an architecture or an archive
# in the name (claude-linux-x64, claude-${VER}-x64.tar.gz, claude.exe).
_CLAUDE_FILE = re.compile(
    r"claude(?:[-_.](?:[A-Za-z0-9${}]+[-_.])*?"
    r"(?:linux|darwin|macos|windows|win32|win64|x64|x86_64|amd64|arm64|aarch64|exe|tar\.gz|tgz|tar\.xz|zip)"
    r"(?:[-_.][\w.${}-]*)?)?",
    re.IGNORECASE,
)
_URL = re.compile(r"(https?://|\$\{?\w)", re.IGNORECASE)
# install(1)'s options that take the next word as their value.
# The options that take a file name, not a URL: curl's output (its -O takes
# no value: it names the file after the URL), and wget's output and log.
_OUTPUT_FLAGS = {"curl": {"-o", "--output"}, "wget": {"-O", "--output-document", "-o", "--output-file"}}
_INSTALL_VALUE_FLAGS = {"-m", "-o", "-g", "-t", "-S", "--mode", "--owner", "--group", "--target-directory", "--suffix"}
# Words before a command that run it: sudo, env and its NAME=value words.
_COMMAND_PREFIXES = {"sudo", "env", "exec", "command"}
_SHELL_OPERATORS = {";", "&&", "||", "|", "&", "(", ")"}
# The Claude Code home the worker image used to ship.
_CLAUDE_HOME = re.compile(r"\.claude\b|CLAUDE_CONFIG_DIR")
_REMOVED_DIR = _REPO_ROOT / "a2a" / "worker-harness"


def _instructions(text: str) -> list[str]:
    """The Dockerfile's instructions, one per entry: comments dropped, since they
    may name the removed harness, each continued line joined into one, and a
    heredoc's body (RUN <<EOF ... EOF) folded into its instruction as commands."""
    kept = [l for l in text.splitlines() if not l.lstrip().startswith("#")]
    lines = re.sub(r"\\\n", " ", "\n".join(kept)).splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line:
            continue
        heredoc = re.search(r"<<-?\s*[\"']?(\w+)[\"']?", line)
        if heredoc:
            body = []
            while i < len(lines) and lines[i].strip() != heredoc.group(1):
                body.append(lines[i].strip())
                i += 1
            i += 1
            line = line[: heredoc.start()] + " ; " + " ; ".join(body)
        out.append(line)
    return out


def _words(rest: str) -> list[str]:
    """An instruction's arguments: the JSON-array form's strings, or the shell
    form's words with quotes removed and shell operators as words of their own."""
    head = re.match(r"\s*((?:--\S+\s+)*)", rest)
    if rest[head.end():].startswith("["):
        return head.group(1).split() + re.findall(r'"((?:[^"\\]|\\.)*)"', rest[head.end():])
    lex = shlex.shlex(rest, posix=True, punctuation_chars=";&|()")
    lex.whitespace_split = True
    try:
        return list(lex)
    except ValueError:
        return [w.strip("\"'") for w in rest.split()]


def _is_claude_file(word: str) -> bool:
    """Whether a path or URL names the claude binary or a release asset of it.
    A path ending in / is a directory, not the file."""
    path = re.split(r"[?#]", word, maxsplit=1)[0]
    return not path.endswith("/") and _CLAUDE_FILE.fullmatch(path.rsplit("/", 1)[-1]) is not None


def _commands(words: list[str]) -> list[list[str]]:
    """A shell command line's simple commands, each with any sudo or env prefix
    and its NAME=value words dropped and the command named by its base name."""
    commands: list[list[str]] = [[]]
    for w in words:
        if w in _SHELL_OPERATORS:
            commands.append([])
        else:
            commands[-1].append(w)
    out = []
    for cmd in commands:
        while cmd and (cmd[0] in _COMMAND_PREFIXES or re.fullmatch(r"\w+=\S*", cmd[0])):
            cmd = cmd[1:]
        if cmd:
            out.append([cmd[0].rsplit("/", 1)[-1]] + cmd[1:])
    return out


def _fetched(name: str, args: list[str]) -> list[str]:
    """curl's or wget's arguments less the file names its options take
    (_OUTPUT_FLAGS), attached, bundled (-fsSLo) or the next word."""
    flags = _OUTPUT_FLAGS[name]
    letters = "".join(f[1] for f in flags if len(f) == 2)
    out, skip = [], False
    for w in args:
        if skip:
            skip = False
        elif w in flags or (re.fullmatch(r"-[A-Za-z]+", w) and w[-1] in letters):
            skip = True
        elif w.split("=", 1)[0] in flags or re.fullmatch(rf"-[A-Za-z]*[{letters}]\S+", w):
            continue
        else:
            out.append(w)
    return out


def _install_sources(args: list[str]) -> list[str]:
    """install(1)'s source operands: the words that aren't options or their
    values, less the destination (the last word, unless -t names it)."""
    operands, target_dir, skip = [], False, False
    for w in args:
        if skip:
            skip = False
            continue
        if w.startswith("--"):
            name = w.split("=", 1)[0]
            target_dir = target_dir or name == "--target-directory"
            skip = name in _INSTALL_VALUE_FLAGS and "=" not in w
        elif w.startswith("-") and len(w) > 1:
            # Short options bundle (-Dt, -Dm755): a value-taking letter takes
            # the rest of the word, or the next word when it ends the bundle.
            for i, letter in enumerate(w[1:], 1):
                if "-" + letter in _INSTALL_VALUE_FLAGS:
                    target_dir = target_dir or letter == "t"
                    skip = i == len(w) - 1
                    break
        else:
            operands.append(w)
    return operands if target_dir else operands[:-1]


def _installs_claude(text: str) -> bool:
    """Whether any instruction installs the claude binary: a COPY or ADD whose
    source is it, a curl or wget of a URL (plain or templated) that names it, an
    install(1) of it, or a RUN that installs Claude Code's npm package or runs
    its install script. A path that is only a destination, a directory or a
    value (COPY conf /etc/claude, install -d /var/lib/claude, curl -o
    /usr/local/bin/claude) is not an install."""
    for instruction in _instructions(text):
        verb, _, rest = instruction.partition(" ")
        verb = verb.upper()
        if verb in ("COPY", "ADD"):
            sources = [w for w in _words(rest) if not w.startswith("--")][:-1]
            if any(_is_claude_file(w) for w in sources):
                return True
        elif verb == "RUN":
            if _CLAUDE_PACKAGE.search(rest):
                return True
            words = _words(rest)
            while words and words[0].startswith("--"):
                words = words[1:]
            for cmd in _commands(words):
                name, args = cmd[0], cmd[1:]
                if name in ("curl", "wget") and any(_URL.match(w) and _is_claude_file(w) for w in _fetched(name, args)):
                    return True
                if name == "install" and not any(w == "-d" or w.startswith("--directory") for w in args):
                    if any(_is_claude_file(w) for w in _install_sources(args)):
                        return True
                if name == "npm" and args and args[0] in ("i", "install", "add"):
                    packages = [w for i, w in enumerate(args[1:], 1) if not w.startswith("-") and args[i - 1] != "--prefix"]
                    if any(_NPM_CLAUDE.fullmatch(w) for w in packages):
                        return True
    return False


def _dockerfiles() -> list[Path]:
    return sorted(
        p
        for p in _REPO_ROOT.rglob("Dockerfile*")
        if p.is_file() and "node_modules" not in p.parts and ".git" not in p.parts
    )


class NoImageCarriesTheSdkHarness(unittest.TestCase):
    def test_there_are_dockerfiles_to_check(self) -> None:
        self.assertIn(_REPO_ROOT / "a2a" / "Dockerfile.worker", _dockerfiles())

    def test_no_dockerfile_installs_the_sdk_or_copies_its_package_tree(self) -> None:
        for path in _dockerfiles():
            text = path.read_text(encoding="utf-8")
            with self.subTest(dockerfile=str(path.relative_to(_REPO_ROOT))):
                self.assertIsNone(_SDK_PACKAGE.search(text), "installs an @anthropic-ai package")
                self.assertFalse(_installs_claude(text), "installs or copies a claude binary")
                self.assertNotIn("worker-harness", text, "copies the removed harness package tree")

    def test_the_worker_image_ships_no_claude_code_home(self) -> None:
        worker = _REPO_ROOT / "a2a" / "Dockerfile.worker"
        for line in worker.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#"):
                continue
            with self.subTest(line=line.strip()):
                self.assertIsNone(_CLAUDE_HOME.search(line), "builds or ships a Claude Code home")

    def test_the_harness_package_directory_is_gone(self) -> None:
        self.assertFalse(_REMOVED_DIR.exists(), f"{_REMOVED_DIR.relative_to(_REPO_ROOT)} is back")


class TheInstallCheckReadsTheFormsAnImageWouldUse(unittest.TestCase):
    _CAUGHT = (
        'RUN curl -fsSL -o cc "https://x/claude"',
        "RUN curl -fsSL -o cc 'https://x/claude' && chmod +x cc",
        "RUN curl -fsSL https://x/claude-linux-x64 -o /usr/local/bin/cc",
        "RUN wget https://x/releases/claude.tar.gz",
        "RUN curl -fsSL -o /tmp/cc \\\n    https://downloads.example/claude",
        "RUN curl -fsSL https://claude.ai/install.sh | bash",
        "ADD --chmod=755 https://x/claude /usr/local/bin/",
        "COPY --from=dl /out/claude-linux-x64 /usr/local/bin/cc",
        "RUN npm install -g claude",
        "COPY --from=dl /out/claude /usr/local/bin/cc",
        "RUN curl -fsSL -o cc https://x/claude?v=1",
        'RUN curl -fsSL "${BASE}/claude-${VER}-linux-x64.tar.gz" -o c.tgz',
        "RUN install -m755 /tmp/claude /usr/local/bin/cc",
        'COPY ["/out/claude", "/usr/local/bin/cc"]',
        'COPY --from=dl "/out/claude" /usr/local/bin/cc',
        'RUN install -m755 "/tmp/claude" /usr/local/bin/cc',
        "COPY claude /usr/local/bin/",
        "RUN curl https://x/claude; chmod +x cc",
        "RUN curl -fsSL https://x/claude-x64 -o cc",
        "RUN curl -fsSL https://x/claude.exe -o cc",
        'RUN curl -fsSL "${BASE}/claude" -o cc',
        "RUN <<EOF\nset -e\ncurl -fsSL https://x/claude -o /usr/local/bin/cc\nEOF",
        "RUN install -t /usr/local/bin /tmp/claude",
        "RUN install --target-directory=/usr/local/bin /tmp/claude",
        "RUN sudo curl -fsSL https://x/claude -o cc",
        "RUN env X=1 /usr/bin/curl -fsSL https://x/claude -o cc",
        "RUN curl -fsSL -o cc HTTPS://x/claude",
        "RUN npm i -g claude@1.0.0",
        "RUN install -Dt /usr/local/bin /tmp/claude",
        "RUN install -t/usr/local/bin /tmp/claude",
        "RUN --mount=type=cache,target=/root/.cache curl -fsSL https://x/claude -o cc",
        'COPY --from=dl ["/out/claude", "/usr/local/bin/cc"]',
        'ADD --chmod=755 ["https://x/claude", "/usr/local/bin/cc"]',
        "RUN curl -fsSLo cc https://x/claude",
        "RUN curl -fsSLO https://x/claude",
    )
    _PASSED = (
        "RUN curl -fsSL https://x/core-agent-harness -o /usr/local/bin/core-agent-harness",
        "COPY --from=build /out/core-agent-harness /usr/local/bin/",
        "ENV A2A_MODEL=claude-opus-5",
        "# RUN curl https://x/claude",
        "RUN curl -fsSL https://x/claudette/tool -o t",
        "RUN curl -fsSL https://x/claude-docs/readme.txt -o readme.txt",
        "RUN curl -fsSL https://x/kubectl -o k \\\n    && mkdir -p /etc/claude-proxy",
        "RUN curl -fsSL https://x/models/claude-opus-5.json -o m.json",
        "ENV MODEL=claude.windows-default",
        # A claude path that is a destination, a directory or a value.
        "RUN mkdir -p $HOME/claude",
        "WORKDIR ${HOME}/claude",
        "ENV DOCS_URL=https://github.com/example/claude",
        "RUN install -d /var/lib/claude",
        "COPY conf /etc/claude",
        'RUN curl -o "/usr/local/bin/claude" https://x/core-agent',
        "RUN install -m 755 /tmp/core /usr/local/bin/claude",
        "RUN install -o claude -g claude /tmp/x /opt/x",
        "RUN install -t /usr/local/bin /tmp/core",
        "RUN ln -s /opt/x /usr/local/bin/claude",
        "COPY claude/ /opt/x/",
        "RUN curl -fsSL https://x/claude/ -o v",
        "RUN npm install --prefix /opt/claude express",
        "RUN npm install -g claude-cli-docs",
        'RUN curl -fsSL -o "$DEST/claude" https://x/core-agent',
        'RUN wget -O "${PREFIX}/bin/claude" https://x/core-agent',
        'RUN curl -fsSL --output="${PREFIX}/claude" https://x/core-agent',
        "RUN install -Dt /usr/local/bin /tmp/core",
        "RUN install -Dm755 -o claude /tmp/x /opt/x",
    )

    def test_each_install_form_is_caught(self) -> None:
        for text in self._CAUGHT:
            with self.subTest(text=text):
                self.assertTrue(_installs_claude(text))

    def test_lines_that_only_look_alike_pass(self) -> None:
        for text in self._PASSED:
            with self.subTest(text=text):
                self.assertFalse(_installs_claude(text))


if __name__ == "__main__":
    unittest.main()
