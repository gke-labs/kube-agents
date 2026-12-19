"""The minty the installer runs is the minty the image is built from.

The GitHub token minter image is minty compiled from the source of one
upstream tag (`MINTY_UPSTREAM_TAG` in deploy/github-token-minter/Dockerfile).
The installer and the manual procedures clone the same upstream repository to
run `minty tools import-pk`, which imports the GitHub App private key into the
Cloud KMS key the server then signs with. A procedure that clones another tag
imports with one version of minty for a server of another.

Every place that clones upstream names the tag of the Dockerfile:

- `MINTY_CLI_GIT_TAG` in install.sh, which the installer clones and prints;
- each `git clone` of the upstream repository in the documents and scripts
  below, which must name a tag.

Each clone (`git clone`, with or without options before `clone` such as
`-C <dir>`, and `gh repo clone`) is read by its words: continued lines joined,
quotes and `#` comments as the shell has them, the arguments in any order, the
tag from `--branch <tag>`, `-b <tag>`, `-b<tag>` or `--branch=<tag>`. The
address is upstream's over https or ssh, or install.sh's variable. A clone of
upstream with no tag is reported. Shell expansions (`$(cat tag)`) are not
read, so a tag written that way is reported as wrong.

A file that stops cloning upstream fails here too: take it off the list in the
change that removes the clone.
"""

from __future__ import annotations

import re
import shlex
import time
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DOCKERFILE = _REPO_ROOT / "deploy" / "github-token-minter" / "Dockerfile"
_INSTALLER = _REPO_ROOT / "install.sh"

_TAG_ARG = re.compile(r"^ARG MINTY_UPSTREAM_TAG=(\S+)$", re.MULTILINE)
_INSTALLER_TAG = re.compile(r'^MINTY_CLI_GIT_TAG="([^"]+)"$', re.MULTILINE)
# A line that a backslash continues, with the indent of the next line.
_CONTINUATION = re.compile(r"\\\n[ \t]*")
# `git clone`, with git's own options before `clone` (`-C <dir>`, `--no-pager`), or `gh repo clone`. The value of
# `-C` or `-c` does not start with `-`, so no word can be read both as that value and as an option: the pattern
# has one way to read a run of options and takes linear time (CodeQL, code-scanning alert 5652).
_CLONE_START = re.compile(
    r"\b(?:git(?:\s+(?:-[Cc]\s+[^\s-]\S*|--?[A-Za-z][\w-]*(?:=\S+)?))*\s+clone|gh\s+repo\s+clone)\b"
)
# Where the command of a clone ends: the next command, a pipe, the line, or the
# end of a Markdown code span.
_COMMAND_END = re.compile(r"&&|\|\||[;|\n`]")
# Upstream's repository, over https, ssh or as gh names it, and not a fork whose name starts the same.
_HOST = r"(?<![\w.-])(?:www\.)?github\.com(?::\d+)?[:/]"
_UPSTREAM = re.compile(rf"(?i)(?:^|{_HOST})abcxyz/github-token-minter(?:\.git)?/?$")
# Upstream's address, or install.sh's variable, anywhere on a line that clones: each must be in a clone read
# above, or the line is a clone this test cannot read, and is reported.
_ADDRESS_ANYWHERE = re.compile(rf"(?i){_HOST}abcxyz/github-token-minter(?![\w-])|\$\{{?MINTY_CLI_REPO_URL\b")
_CLONE_LINE = re.compile(r"\b(?:git|gh)\b.*\bclone\b")
# install.sh clones by a variable, not an address written out.
_REPO_VARIABLE = re.compile(r"\$\{?MINTY_CLI_REPO_URL\}?")
# `-b`, with other short options before it (`-qb`), its value next or attached (`-bv2.7.0`).
_SHORT_BRANCH = re.compile(r"-[A-Za-z]*b(.*)")
_UPSTREAM_CLONE = "upstream"
_VARIABLE_CLONE = "variable"
# The files that clone upstream at a tag written out in the file.
_CLONING_FILES = (
    "INSTALL.md",
    "docs/site/src/content/docs/deploy/token-minter.md",
    "scripts/provision_ci_pool_project.sh",
    "terraform/examples/ci-pool-minter/outputs.tf",
    "terraform/examples/ci-pool-minter/README.md",
)
# install.sh clones with two variables: `${NAME}` in the commands it prints,
# `"$NAME"` in the one it runs (quotes taken off as the shell does).
_INSTALLER_CLONE_TAGS = ("${MINTY_CLI_GIT_TAG}", "$MINTY_CLI_GIT_TAG")
# Directories the scan of the tree leaves out, by a part of the path below the root.
_SKIPPED_DIRS = ("node_modules", ".git", ".claude", ".terraform")
# The clones of install.sh: two it prints for a person, one it runs.
_INSTALLER_CLONE_COUNT = 3


def _dockerfile_tag(text: str) -> str:
    tags = _TAG_ARG.findall(text)
    if len(tags) != 1:
        raise AssertionError(f"{_DOCKERFILE} has {len(tags)} MINTY_UPSTREAM_TAG defaults, not one")
    return tags[0]


def clones(text: str) -> list[tuple[str, str | None]]:
    """(What each clone of upstream names, its tag or None) for each `git clone` in text: `_UPSTREAM_CLONE` for the
    address written out, `_VARIABLE_CLONE` for install.sh's variable. A line that clones and names upstream outside
    any clone read here (a form this test does not know) counts as a clone with no tag, so it is reported."""
    joined = _CONTINUATION.sub(" ", text)
    found: list[tuple[str, str | None]] = []
    read: list[tuple[int, int]] = []
    for start in _CLONE_START.finditer(joined):
        rest = joined[start.end() :]
        end = _COMMAND_END.search(rest)
        command = rest[: end.start()] if end else rest
        try:
            args = shlex.split(command, comments=True)
        except ValueError:
            args = command.split("#", 1)[0].split()
        # git reads options until `--`; gh passes what follows `--` to git, so there the options are git's.
        gh = start.group(0).startswith("gh")
        options_from = args.index("--") + 1 if gh and "--" in args else (len(args) if gh else 0)
        options_to = len(args) if gh or "--" not in args else args.index("--")
        tag, target, index = None, None, 0
        while index < len(args):
            arg = args[index]
            is_option = options_from <= index < options_to
            short = _SHORT_BRANCH.fullmatch(arg) if is_option else None
            if is_option and (arg == "--branch" or (short and not short.group(1))) and index + 1 < len(args):
                tag, index = args[index + 1], index + 2
                continue
            if is_option and arg.startswith("--branch="):
                tag = arg.split("=", 1)[1]
            elif short:
                tag = short.group(1)
            elif _UPSTREAM.search(arg.strip("'\"")):
                target = _UPSTREAM_CLONE
            elif _REPO_VARIABLE.fullmatch(arg.strip("'\"")):
                target = _VARIABLE_CLONE
            index += 1
        if target:
            # Quotes the fallback split of an unbalanced command keeps (`--branch='v2.7.1'`).
            found.append((target, tag.strip("'\"") if tag else tag))
            read.append((start.start(), start.end() + len(command)))
    offset = 0
    for line in joined.splitlines(keepends=True):
        if _CLONE_LINE.search(line):
            for address in _ADDRESS_ANYWHERE.finditer(line):
                at = offset + address.start()
                if not any(begin <= at < end for begin, end in read):
                    kind = _VARIABLE_CLONE if address.group(0).startswith("$") else _UPSTREAM_CLONE
                    found.append((kind, None))
        offset += len(line)
    return found


def clone_tags(text: str) -> list[str | None]:
    """The tag of each clone of the upstream address written out; None for a clone with no tag."""
    return [tag for target, tag in clones(text) if target == _UPSTREAM_CLONE]


def installer_clone_tags(text: str) -> list[str | None]:
    return [tag for target, tag in clones(text) if target == _VARIABLE_CLONE]


class MintyCliTagTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tag = _dockerfile_tag(_DOCKERFILE.read_text())

    def test_the_installer_clones_the_tag_of_the_image(self) -> None:
        text = _INSTALLER.read_text()
        self.assertEqual(_INSTALLER_TAG.findall(text), [self.tag])
        self.assertEqual(clone_tags(text), [], "install.sh clones upstream at an address written out")
        tags = installer_clone_tags(text)
        self.assertEqual(len(tags), _INSTALLER_CLONE_COUNT, tags)
        for tag in tags:
            self.assertIn(tag, _INSTALLER_CLONE_TAGS)

    def test_an_installer_clone_of_a_tag_written_out_is_seen(self) -> None:
        self.assertEqual(installer_clone_tags("git clone --branch v2.6.0 ${MINTY_CLI_REPO_URL} dir"), ["v2.6.0"])
        wrapped = 'git clone --quiet --branch v2.6.0 \\\n      "$MINTY_CLI_REPO_URL" "$minty_dir"'
        self.assertEqual(installer_clone_tags(wrapped), ["v2.6.0"])
        self.assertEqual(installer_clone_tags('git clone "$MINTY_CLI_REPO_URL" dir'), [None])

    def test_each_written_clone_names_the_tag_of_the_image(self) -> None:
        for name in _CLONING_FILES:
            with self.subTest(file=name):
                tags = clone_tags((_REPO_ROOT / name).read_text())
                self.assertTrue(tags, f"{name} no longer clones upstream; take it off _CLONING_FILES")
                self.assertNotIn(None, tags, f"{name} clones upstream with no tag")
                self.assertEqual(set(tags), {self.tag})

    def test_no_other_markdown_shell_terraform_yaml_make_or_docker_file_clones_upstream(self) -> None:
        """A new procedure that clones upstream joins the list, so it is held too.

        The scan reads Markdown and MDX, shell scripts, Terraform, YAML, Makefiles and Dockerfiles: the kinds a
        procedure is written in. Other files (Python, JSON, templates) are not read; the tests here carry example
        clones of their own."""
        known = {*_CLONING_FILES, "install.sh"}
        others = []
        for pattern in ("*.md", "*.mdx", "*.sh", "*.tf", "*.yaml", "*.yml", "Makefile", "Dockerfile*"):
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
        self.assertEqual(clone_tags("git clone --branch v1 https://github.com/example/other.git"), [])
        self.assertEqual(clone_tags("git clone --branch v1 https://github.com/abcxyz/github-token-minter-fork.git"), [])
        self.assertEqual(clone_tags("git clone --branch v1 https://evilgithub.com/abcxyz/github-token-minter.git"), [])
        self.assertEqual(clone_tags("git clone --branch v1 https://evilwww.github.com/abcxyz/github-token-minter.git"), [])

    def test_the_clone_pattern_takes_linear_time(self) -> None:
        """A long run of options that is not a clone: the pattern before the fix took about four times longer for each
        two more `-C -A`, and minutes for this one."""
        text = "git " + "-C -A " * 200 + "x"
        started = time.process_time()
        self.assertEqual(clones(text), [])
        self.assertLess(time.process_time() - started, 1.0)

    def test_a_clone_is_read_in_any_form(self) -> None:
        url = "https://github.com/abcxyz/github-token-minter.git"
        for text, tag in (
            (f"git clone {url}", None),  # no tag: reported by the tests above
            (f"git clone -b v2.7.0 {url}", "v2.7.0"),
            (f"git clone --branch=v2.7.0 {url}", "v2.7.0"),
            (f"git clone {url} --branch v2.7.0 dir", "v2.7.0"),
            (f"git clone --depth 1 \\\n  --branch v2.7.0 {url}", "v2.7.0"),
            (f'git clone --branch "v2.7.0" {url}', "v2.7.0"),
            (f"git clone --branch='v2.7.0' {url} && cd dir", "v2.7.0"),
            (f"`git clone -b v2.7.0 {url}` in prose", "v2.7.0"),
            (f"git -C /tmp clone -b v2.7.0 {url}", "v2.7.0"),
            (f"git --no-pager  clone -b v2.7.0 {url}", "v2.7.0"),
            ("git clone -b v2.7.0 git@github.com:abcxyz/github-token-minter.git", "v2.7.0"),
            ("gh repo clone abcxyz/github-token-minter -- --branch v2.7.0", "v2.7.0"),
            ("gh repo clone abcxyz/github-token-minter", None),
            (f"git clone -bv2.7.0 {url}", "v2.7.0"),
            (f"git clone {url}  # use --branch v9", None),
            (f"git clone --branch \"v2.7.0\" {url} # don't", "v2.7.0"),
            (f"git clone {url} dir -- -b v9", None),
            (f"git clone -qb v2.7.0 {url}", "v2.7.0"),
            (f"echo \"git clone --branch='v2.7.0' {url} dir\"", "v2.7.0"),  # an outer quote: the fallback split
            (f"echo \"git clone -b'v2.7.0' {url} dir\"", "v2.7.0"),
            ("git clone -b v2.7.0 ssh://git@github.com:22/abcxyz/github-token-minter.git", "v2.7.0"),
            ("git clone -b v2.7.0 https://GitHub.com/abcxyz/github-token-minter", "v2.7.0"),
            ("git clone -b v2.7.0 https://www.github.com/abcxyz/github-token-minter.git", "v2.7.0"),
            # Forms this test does not read: the address is still on a line that clones, so it counts with no tag.
            (f'git clone --branch "$(cat tag | tr -d x)" {url}', None),
            (f'git -C "/tmp/my dir" clone -b v2.7.0 {url}', None),
            (f"git --git-dir /tmp/foo clone -b v2.7.0 {url}", None),
        ):
            with self.subTest(text=text):
                self.assertEqual(clone_tags(text), [tag])


if __name__ == "__main__":
    unittest.main()
