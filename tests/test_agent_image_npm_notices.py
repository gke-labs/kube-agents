"""The agent image ships the license files of the npm packages mcp-remote runs.

mcp-remote is the one npm tree the image keeps. Its build bundles some
packages into dist/ and then prunes them from node_modules, and keeps the rest
in node_modules, so deploy/docker/Dockerfile runs hack/licenses/npm_notices.py
twice (tests/test_npm_notices.py covers the script). Held here: the bundle is
read before the prune and the tree after it, both runs write one directory,
the tree's run takes the exceptions list and refuses a stale line of it,
a save that fails stops the RUN, no package install follows the tree's save,
agent-base copies that directory to the place the docs name, and the
exceptions lists name a version and a file that exists, for an npm package
its README or a license file. Each check of the
Dockerfile also runs against a changed copy that breaks it.

The limit: these tests read the Dockerfile's text. They do not run the build.

    python3 -m unittest tests/test_agent_image_npm_notices.py
"""

from __future__ import annotations

import hashlib
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "deploy" / "docker" / "Dockerfile"
DOCS_PAGE = REPO_ROOT / "docs" / "site" / "src" / "content" / "docs" / "reference" / "third-party-software.md"
LICENSES = REPO_ROOT / "hack" / "licenses"
SAVE = "/opt/hermes/.venv/bin/python3 -B /tmp/licenses/npm_notices.py save /out/npm-notices"
BUNDLE_SAVE = SAVE + " $(printf ' --bundle %s' dist/*.js)"
EXCEPTIONS = " --exceptions /tmp/licenses/npm-notice-exceptions.txt"
STRICT = " --strict"
TREE_SAVE = SAVE + EXCEPTIONS + STRICT + " --tree node_modules"
PRUNE = "npm prune --production"
MOUNT = "--mount=type=bind,source=hack/licenses,target=/tmp/licenses"
COPY = "COPY --from=mcp-remote-builder /out/npm-notices/ /usr/share/licenses/npm-packages/"
BUILDER = "FROM hermes-cleaned AS mcp-remote-builder"
SHA256_COMMENT = re.compile(r"^# sha256 ([0-9a-f]{64})$")
#: A version as npm or PyPI writes one: a pre-release (`1.0.0-beta.1`, `0.66b3`) is a version too.
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*(?:[-+.]?[0-9A-Za-z]+)*")
#: What follows a save whose failure fails the build: `&&`, or the end of the RUN. After `||` or `;` the RUN goes on.
THEN_OR_END = re.compile(r"[ \t]*(?:&&|\\?\n?$)")
#: A command that changes node_modules: after the tree's save, the notices would miss what it brings.
NPM_INSTALL = re.compile(r"\b(?:npm|pnpm)\s+(?:-\S+\s+)*(?:install|ci|i|add|update|up|upgrade|link|dedupe)\b|\byarn\s+(?:-\S+\s+)*(?:install|add|up|upgrade|link|dedupe)\b|\byarn\s*(?:&&|;|$)")
#: The file an npm exceptions line may name: a README, or a file with a license name. Not the package's code or its package.json.
STATEMENT_FILE = re.compile(r"(?i)^(?:readme|(?:un)?licen[cs]e|copying|copyright)[^/]*$")
#: How a block of the npm list starts: a README that holds a license in full is a text; one that only names a license is a statement.
WHAT_THE_FILE_IS = re.compile(r"^# (License text|License statement, not a license text)\. ")
#: Where the mcp-remote build has its packages; an npm exceptions line names a file of one.
NPM_TREE = "/opt/mcp-remote/node_modules"


def faults(text: str) -> list[str]:
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    try:
        start = lines.index(BUILDER)
    except ValueError:
        return ["no mcp-remote-builder stage"]
    stage = lines[start + 1 :]
    stage = stage[: next((index for index, line in enumerate(stage) if line.startswith("FROM ")), len(stage))]
    run = "\n".join(stage)
    found = []
    if MOUNT not in run:
        found.append("the stage does not mount hack/licenses")
    positions = [run.find(BUNDLE_SAVE), run.find(PRUNE), run.find(TREE_SAVE)]
    if -1 in positions:
        found.append("the stage does not run the bundle save, the prune and the tree save")
    elif positions != sorted(positions):
        found.append("the order is not: bundle save, prune, tree save")
    if run.count("npm_notices.py save") != 2:
        found.append("npm_notices.py does not run exactly twice")
    for save in (BUNDLE_SAVE, TREE_SAVE):
        if save in run and not THEN_OR_END.match(run, run.find(save) + len(save)):
            found.append("a save is not a whole command that `&&` follows, so its failure does not fail the RUN")
    installs = [match.group() for line in run[max(run.find(TREE_SAVE), 0) :].splitlines() for match in NPM_INSTALL.finditer(line)]
    if installs:
        found.append(f"a package install comes after the tree save: {installs}")
    if lines.count(COPY) != 1:
        found.append("agent-base does not copy /out/npm-notices to /usr/share/licenses/npm-packages")
    return found


def entries(name: str, separator: str) -> list[tuple[str, str, str, list[str]]]:
    """Each `<name><separator><version> <path>` line of an exceptions list, with the comment lines of its block (blank lines part blocks)."""
    found, comment = [], []
    for line in (LICENSES / name).read_text().splitlines():
        if line.startswith("#"):
            comment.append(line)
        elif line.strip():
            label, path = line.split()
            package, _, version = label.rpartition(separator)
            found.append((package, version, path, comment))
        else:
            comment = []
    return found


class AgentImageNpmNoticesTest(unittest.TestCase):
    def test_the_build_collects_the_bundle_before_the_prune_and_the_tree_after(self):
        text = DOCKERFILE.read_text()
        self.assertEqual(faults(text), [])
        broken = {
            "no bundle save": text.replace(f"    {BUNDLE_SAVE} && \\\n", ""),
            "no tree save": text.replace(f"    {TREE_SAVE} && \\\n", ""),
            "the bundle is read after the prune": text.replace(f"    {BUNDLE_SAVE} && \\\n    {PRUNE} && \\\n", f"    {PRUNE} && \\\n    {BUNDLE_SAVE} && \\\n"),
            "no exceptions list": text.replace(EXCEPTIONS + STRICT + " --tree", " --tree"),
            "a stale line of the list passes": text.replace(EXCEPTIONS + STRICT + " --tree", EXCEPTIONS + " --tree"),
            "a bundle save whose failure passes": text.replace(f"    {BUNDLE_SAVE} && \\\n", f"    {BUNDLE_SAVE} || true && \\\n"),
            "a tree save whose failure passes": text.replace(f"    {TREE_SAVE} && \\\n", f"    {TREE_SAVE} || true && \\\n"),
            "a tree save the RUN does not wait for": text.replace(f"    {TREE_SAVE} && \\\n", f"    {TREE_SAVE}; \\\n"),
            "a tree save of another directory": text.replace(f"    {TREE_SAVE} && \\\n", f"    {TREE_SAVE}/sub && \\\n"),
            **{
                f"`{install}` after the tree save": text.replace(f"    {TREE_SAVE} && \\\n", f"    {TREE_SAVE} && \\\n    {install} && \\\n")
                for install in (
                    "npm install --no-save left-pad",
                    "npm ci",
                    "npm i left-pad",
                    "npm add left-pad",
                    "npm --no-audit install left-pad",
                    "pnpm add left-pad",
                    "pnpm install",
                    "yarn add left-pad",
                    "yarn install",
                    "yarn",
                )
            },
            "no mount": text.replace(f"    {MOUNT} \\\n", ""),
            "no copy": text.replace(COPY + "\n", ""),
        }
        for name, changed in broken.items():
            with self.subTest(name):
                self.assertNotEqual(changed, text)
                self.assertNotEqual(faults(changed), [])

    def test_the_docs_name_the_directory(self):
        self.assertIn("`/usr/share/licenses/npm-packages/<package>@<version>/`", DOCS_PAGE.read_text())

    def test_each_vendored_python_text_is_the_file_its_line_cites(self):
        found = entries("python-notice-exceptions.txt", "==")
        self.assertTrue(found)
        for package, version, path, comment in found:
            with self.subTest(package=package):
                self.assertTrue(package and VERSION.fullmatch(version), "the line names no version")
                self.assertTrue([line for line in comment if version in line], "the source above the line is not for the line's version")
                text = LICENSES / path
                self.assertTrue(text.is_file(), f"{path} is missing")
                digests = [match.group(1) for line in comment if (match := SHA256_COMMENT.match(line))]
                self.assertEqual(digests, [hashlib.sha256(text.read_bytes()).hexdigest()], "the text is not the file the comment cites")
                self.assertTrue([line for line in comment if "https://" in line], "no source above the line")

    def test_each_npm_exception_names_a_file_of_its_own_package(self):
        found = entries("npm-notice-exceptions.txt", "@")
        self.assertTrue(found)
        for package, version, path, comment in found:
            with self.subTest(package=package):
                self.assertTrue(package and VERSION.fullmatch(version), "the line names no version")
                self.assertRegex(comment[0], WHAT_THE_FILE_IS, "the block does not start with what the file is")
                self.assertTrue(path.startswith(f"{NPM_TREE}/{package}/"), "the text is not a file of the package itself")
                self.assertRegex(pathlib.PurePosixPath(path).name, STATEMENT_FILE, "the file is not a README or a license file of the package")
                self.assertTrue(comment, "no reason above the line")

    def test_an_exception_names_a_readme_or_a_license_file(self):
        for name in ("README.md", "Readme.md", "readme", "LICENSE", "LICENCE.txt", "license-mit", "UNLICENSE", "COPYING.LESSER", "COPYRIGHT"):
            with self.subTest(name):
                self.assertRegex(name, STATEMENT_FILE)
        for name in ("package.json", "index.js", "NOTICE", "AUTHORS", "CHANGELOG.md", "my-license.js"):
            with self.subTest(name):
                self.assertNotRegex(name, STATEMENT_FILE)

    def test_a_pre_release_is_a_version(self):
        for version in ("1.0.7", "4", "0.66b3", "1.0.0-beta.1", "2.0.0rc1", "1.2.3+build.5", "1.0.0-alpha"):
            with self.subTest(version):
                self.assertTrue(VERSION.fullmatch(version))
        for version in ("", "latest", "v1.0.0", "1.0.0 ", "1..0", "1.0.0-", "^1.0.0"):
            with self.subTest(version):
                self.assertFalse(VERSION.fullmatch(version))

    def test_the_reader_sees_an_install_and_no_other_use_of_npm(self):
        for command in ("npm install", "npm ci", "npm i x", "npm add x", "npm --no-audit install x", "pnpm add x", "pnpm i", "yarn add x", "yarn install", "yarn", "yarn && true"):
            with self.subTest(command):
                self.assertTrue(NPM_INSTALL.search(command))
        for command in (
            "npm prune --production",
            "npm run build",
            "npm pkg set devDependencies.x=1",
            "python3 -B /tmp/licenses/npm_notices.py save /out/npm-notices --tree node_modules",
            "rm -rf package-lock.json pnpm-lock.yaml node_modules/.package-lock.json",
            "find /opt/mcp-remote -name npm-shrinkwrap.json -o -name yarn.lock -path '*/node_modules/npm'",
        ):
            with self.subTest(command):
                self.assertFalse(NPM_INSTALL.search(command))


if __name__ == "__main__":
    unittest.main()
