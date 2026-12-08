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
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
# Any @anthropic-ai package, Claude Code's install script, or a copied or
# downloaded `claude` binary.
_SDK_PACKAGE = re.compile(r"@anthropic-ai/")
_CLAUDE_INSTALL = re.compile(
    r"claude\.ai/install|/bin/claude\b|\bnpm\b[^\n]*\bclaude\b"
    r"|claude[-_]agent[-_]sdk|claude[-_]code\b"
    # A release asset: a claude- name with a platform in it (claude-linux-x64,
    # claude-${VER}-linux-x64.tar.gz), or a claude archive.
    r"|\bclaude[-_][\w.${}-]*(linux|darwin|macos|windows|win32|win64)|\bclaude\.(tar\.gz|tgz|tar\.xz|zip)\b"
    # A URL, plain or templated, whose path ends in the bare binary: quoted or
    # not, with or without a query.
    r"|(https?://|\$\{?\w+\}?)[^\s\"']*/claude(?=[\s\"'?#]|$)"
    # ADD with any flags naming claude; COPY or install of a file named claude.
    r"|^\s*ADD\b[^\n]*\bclaude\b|^\s*COPY\b[^\n]*/claude(?=[\s\"']|$)|\binstall\b[^\n]*\s\S*/claude(?=[\s\"']|$)",
    re.IGNORECASE | re.MULTILINE,
)
# The Claude Code home the worker image used to ship.
_CLAUDE_HOME = re.compile(r"\.claude\b|CLAUDE_CONFIG_DIR")
_REMOVED_DIR = _REPO_ROOT / "a2a" / "worker-harness"


def _instructions(text: str) -> str:
    """The Dockerfile's instructions: comments dropped, since they may name the
    removed harness, and each continued line joined into one instruction."""
    kept = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    return re.sub(r"\\\n", " ", kept)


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
                self.assertIsNone(_CLAUDE_INSTALL.search(_instructions(text)), "installs or copies a claude binary")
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


class TheInstallPatternReadsTheFormsAnImageWouldUse(unittest.TestCase):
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
    )

    def test_each_install_form_is_caught(self) -> None:
        for text in self._CAUGHT:
            with self.subTest(text=text):
                self.assertIsNotNone(_CLAUDE_INSTALL.search(_instructions(text)))

    def test_lines_that_only_look_alike_pass(self) -> None:
        for text in self._PASSED:
            with self.subTest(text=text):
                self.assertIsNone(_CLAUDE_INSTALL.search(_instructions(text)))


if __name__ == "__main__":
    unittest.main()
