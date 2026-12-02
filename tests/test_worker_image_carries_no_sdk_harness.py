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
    # ADD with any flags, or curl/wget, fetching a URL that ends in a claude binary.
    r"|^\s*ADD\b[^\n]*\bclaude\b|\b(curl|wget)\b[^\n]*/claude(\s|$)",
    re.IGNORECASE | re.MULTILINE,
)
# The Claude Code home the worker image used to ship.
_CLAUDE_HOME = re.compile(r"\.claude\b|CLAUDE_CONFIG_DIR")
_REMOVED_DIR = _REPO_ROOT / "a2a" / "worker-harness"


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
                # Comments may name the removed harness; instructions may not.
                instructions = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
                self.assertIsNone(_CLAUDE_INSTALL.search(instructions), "installs or copies a claude binary")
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


if __name__ == "__main__":
    unittest.main()
