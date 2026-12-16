"""The minty the installer runs is the minty the image is built from.

The GitHub token minter image is minty compiled from the source of one
upstream tag (`MINTY_UPSTREAM_TAG` in deploy/github-token-minter/Dockerfile).
The installer and the manual procedures clone the same upstream repository to
run `minty tools import-pk`, which imports the GitHub App private key into the
Cloud KMS key the server then signs with. A procedure that clones another tag
imports with one version of minty for a server of another.

Every place that clones upstream names the tag of the Dockerfile:

- `MINTY_CLI_GIT_TAG` in install.sh, which the installer clones and prints;
- each `git clone --branch <tag>` of the upstream repository in the documents
  and scripts below.

A file that stops cloning upstream fails here too: take it off the list in the
change that removes the clone.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DOCKERFILE = _REPO_ROOT / "deploy" / "github-token-minter" / "Dockerfile"
_INSTALLER = _REPO_ROOT / "install.sh"

_TAG_ARG = re.compile(r"^ARG MINTY_UPSTREAM_TAG=(\S+)$", re.MULTILINE)
_INSTALLER_TAG = re.compile(r'^MINTY_CLI_GIT_TAG="([^"]+)"$', re.MULTILINE)
# A clone of the upstream repository at a tag. The address is on the same line
# or, where the command is wrapped, on the next one.
_CLONE = re.compile(r"git clone\b[^\n]*?--branch (\S+)(?: \\\n)?[^\n]*?github\.com/abcxyz/github-token-minter")
# The files that clone upstream at a tag written out in the file.
_CLONING_FILES = (
    "INSTALL.md",
    "docs/site/src/content/docs/deploy/token-minter.md",
    "scripts/provision_ci_pool_project.sh",
    "terraform/examples/ci-pool-minter/outputs.tf",
    "terraform/examples/ci-pool-minter/README.md",
)
# install.sh clones with two variables, not with an address and a tag written
# out: `${NAME}` in the commands it prints, `"$NAME"` in the one it runs.
_INSTALLER_CLONE = re.compile(
    r"git clone\b[^\n]*?--branch (\S+)(?: \\\n)?[^\n]*?\$\{?MINTY_CLI_REPO_URL\b"
)
_INSTALLER_CLONE_TAGS = ("${MINTY_CLI_GIT_TAG}", '"$MINTY_CLI_GIT_TAG"')
# Directories the scan of the tree leaves out, by a part of the path below the root.
_SKIPPED_DIRS = ("node_modules", ".git", ".claude", ".terraform")
# The clones of install.sh: two it prints for a person, one it runs.
_INSTALLER_CLONE_COUNT = 3


def _dockerfile_tag(text: str) -> str:
    tags = _TAG_ARG.findall(text)
    if len(tags) != 1:
        raise AssertionError(f"{_DOCKERFILE} has {len(tags)} MINTY_UPSTREAM_TAG defaults, not one")
    return tags[0]


def clone_tags(text: str) -> list[str]:
    return _CLONE.findall(text)


class MintyCliTagTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tag = _dockerfile_tag(_DOCKERFILE.read_text())

    def test_the_installer_clones_the_tag_of_the_image(self) -> None:
        text = _INSTALLER.read_text()
        self.assertEqual(_INSTALLER_TAG.findall(text), [self.tag])
        self.assertEqual(clone_tags(text), [], "install.sh clones upstream at an address written out")
        tags = _INSTALLER_CLONE.findall(text)
        self.assertEqual(len(tags), _INSTALLER_CLONE_COUNT, tags)
        for tag in tags:
            self.assertIn(tag, _INSTALLER_CLONE_TAGS)

    def test_an_installer_clone_of_a_tag_written_out_is_seen(self) -> None:
        self.assertEqual(_INSTALLER_CLONE.findall("git clone --branch v2.6.0 ${MINTY_CLI_REPO_URL} dir"), ["v2.6.0"])
        wrapped = 'git clone --quiet --branch v2.6.0 \\\n      "$MINTY_CLI_REPO_URL" "$minty_dir"'
        self.assertEqual(_INSTALLER_CLONE.findall(wrapped), ["v2.6.0"])

    def test_each_written_clone_names_the_tag_of_the_image(self) -> None:
        for name in _CLONING_FILES:
            with self.subTest(file=name):
                tags = clone_tags((_REPO_ROOT / name).read_text())
                self.assertTrue(tags, f"{name} no longer clones upstream at a tag; take it off _CLONING_FILES")
                self.assertEqual(set(tags), {self.tag})

    def test_no_other_tracked_text_file_clones_upstream_at_a_tag(self) -> None:
        """A new procedure that clones upstream joins the list, so it is held too."""
        known = {*_CLONING_FILES, "install.sh"}
        others = []
        for pattern in ("*.md", "*.mdx", "*.sh", "*.tf"):
            for path in _REPO_ROOT.rglob(pattern):
                rel = path.relative_to(_REPO_ROOT).as_posix()
                if rel in known or any(part in _SKIPPED_DIRS for part in path.relative_to(_REPO_ROOT).parts):
                    continue
                if clone_tags(path.read_text(errors="replace")):
                    others.append(rel)
        self.assertEqual(others, [])

    def test_a_clone_of_another_tag_is_seen(self) -> None:
        self.assertEqual(clone_tags("git clone --depth 1 --branch v2.7.0 https://github.com/abcxyz/github-token-minter.git ~/minty"), ["v2.7.0"])
        wrapped = "git clone --depth 1 --branch v2.6.0 \\\n  https://github.com/abcxyz/github-token-minter.git"
        self.assertEqual(clone_tags(wrapped), ["v2.6.0"])
        self.assertEqual(clone_tags("git clone https://github.com/abcxyz/github-token-minter.git"), [])
        self.assertEqual(clone_tags("git clone --branch v1 https://github.com/example/other.git"), [])


if __name__ == "__main__":
    unittest.main()
