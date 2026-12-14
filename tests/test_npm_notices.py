"""hack/licenses/npm_notices.py collects the license files of the npm packages an image ships, or fails.

The agent image's build runs the script over the bundle and the node_modules
tree of mcp-remote, and a package with no license text fails the build. These
tests run it against trees and bundles made here.

    python3 -m unittest tests/test_npm_notices.py
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "hack" / "licenses" / "npm_notices.py"


def _package(node_modules: pathlib.Path, name: str, version: str, files: dict[str, str]) -> pathlib.Path:
    directory = node_modules / name
    directory.mkdir(parents=True)
    (directory / "package.json").write_text(json.dumps({"name": name, "version": version, "license": "MIT"}))
    for relative, text in files.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return directory


class NpmNoticesTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = pathlib.Path(scratch.name)
        self.project = self.root / "project"
        self.tree = self.project / "node_modules"
        self.tree.mkdir(parents=True)
        self.out = self.root / "out"

    def run_save(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-B", str(SCRIPT), "save", str(self.out), *args], capture_output=True, text=True, check=False)

    def saved(self) -> list[str]:
        return sorted(path.relative_to(self.out).as_posix() for path in self.out.rglob("*") if path.is_file())

    def bundle(self, *modules: str) -> pathlib.Path:
        dist = self.project / "dist"
        dist.mkdir(exist_ok=True)
        path = dist / "chunk.js"
        path.write_text("import x from 'node:fs';\n" + "".join(f"\n// {module}\nvar a = 1;\n" for module in modules) + "\n// src/own.ts\nvar b = 2;\n")
        return path

    def test_a_tree_gives_every_package_at_any_depth(self):
        _package(self.tree, "plain", "1.0.0", {"LICENSE": "a", "index.js": "", "lib/LICENSE": "not the package's"})
        _package(self.tree, "@scope/scoped", "2.0.0", {"LICENCE.md": "b", "NOTICE": "c"})
        _package(self.tree / "plain" / "node_modules", "nested", "3.0.0", {"COPYING": "d"})
        _package(self.tree / "@scope" / "scoped" / "node_modules", "@other/deep", "4.0.0", {"license.txt": "e"})
        (self.tree / ".bin").mkdir()
        (self.tree / "@empty-scope").mkdir()
        result = self.run_save("--tree", str(self.tree))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("4 packages", result.stdout)
        self.assertEqual(
            self.saved(),
            [
                "@other/deep@4.0.0/license.txt",
                "@scope/scoped@2.0.0/LICENCE.md",
                "@scope/scoped@2.0.0/NOTICE",
                "README",
                "nested@3.0.0/COPYING",
                "plain@1.0.0/LICENSE",
            ],
        )

    def test_a_bundle_gives_the_packages_its_module_comments_name(self):
        _package(self.tree, "bundled", "1.0.0", {"LICENSE": "a"})
        _package(self.tree, "@scope/bundled", "2.0.0", {"LICENSE": "b"})
        _package(self.tree / "bundled" / "node_modules", "inner", "3.0.0", {"LICENSE": "c"})
        _package(self.tree, "not-bundled", "9.0.0", {})
        bundle = self.bundle(
            "node_modules/bundled/dist/index.js",
            "node_modules/bundled/dist/other.js",
            "node_modules/@scope/bundled/index.mjs",
            "node_modules/bundled/node_modules/inner/index.js",
        )
        result = self.run_save("--bundle", str(bundle))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved(), ["@scope/bundled@2.0.0/LICENSE", "README", "bundled@1.0.0/LICENSE", "inner@3.0.0/LICENSE"])

    def test_a_bundle_and_a_tree_go_to_one_directory_in_two_runs(self):
        _package(self.tree, "bundled", "1.0.0", {"LICENSE": "a"})
        bundle = self.bundle("node_modules/bundled/index.js")
        self.assertEqual(self.run_save("--bundle", str(bundle)).returncode, 0)
        # What the prune does: the bundled package leaves the tree.
        shutil.rmtree(self.tree / "bundled")
        _package(self.tree, "kept", "2.0.0", {"LICENSE": "b"})
        self.assertEqual(self.run_save("--tree", str(self.tree)).returncode, 0)
        self.assertEqual(self.saved(), ["README", "bundled@1.0.0/LICENSE", "kept@2.0.0/LICENSE"])

    def test_a_package_with_no_license_text_fails_and_writes_nothing(self):
        _package(self.tree, "has-one", "1.0.0", {"LICENSE": "a"})
        _package(self.tree, "bare", "1.0.0", {"README.md": "MIT"})
        _package(self.tree, "notice-only", "2.0.0", {"NOTICE": "n"})
        result = self.run_save("--tree", str(self.tree))
        self.assertEqual(result.returncode, 1)
        self.assertIn("bare@1.0.0 (", result.stderr)
        self.assertIn("notice-only@2.0.0 (", result.stderr)
        self.assertNotIn("has-one", result.stderr)
        self.assertFalse(self.out.exists())

    def test_an_exceptions_line_supplies_the_text(self):
        bare = _package(self.tree, "bare", "1.0.0", {"README.md": "the license, in full"})
        _package(self.tree, "lodash.merge", "1.0.0", {})
        _package(self.tree, "lodash-merge", "1.0.0", {"LICENSE": "its own"})
        _package(self.tree, "@scope/bare", "2.0.0", {})
        (self.root / "TEXT").write_text("vendored")
        (self.root / "EMPTY").write_text("")
        exceptions = self.root / "exceptions.txt"
        good = f"# its README holds the text\nbare@1.0.0 {bare / 'README.md'}\nlodash.merge@1.0.0 TEXT\n@scope/bare@2.0.0 TEXT\n"
        exceptions.write_text(good + "not-installed@1.0.0 TEXT\n")
        result = self.run_save("--tree", str(self.tree), "--exceptions", str(exceptions))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.saved(),
            ["@scope/bare@2.0.0/TEXT", "README", "bare@1.0.0/README.md", "lodash-merge@1.0.0/LICENSE", "lodash.merge@1.0.0/TEXT"],
        )
        strict = self.run_save("--tree", str(self.tree), "--exceptions", str(exceptions), "--strict")
        self.assertEqual(strict.returncode, 1)
        self.assertIn("has a line for not-installed, which is not installed", strict.stderr)
        exceptions.write_text(good)
        self.assertEqual(self.run_save("--tree", str(self.tree), "--exceptions", str(exceptions), "--strict").returncode, 0)
        for text, message in (
            (good.replace(f"{bare / 'README.md'}", "MISSING"), "is missing or empty"),
            (good.replace(f"{bare / 'README.md'}", "EMPTY"), "is missing or empty"),
            (good + "lodash-merge@1.0.0 TEXT\n", "lodash-merge@1.0.0 carries its own license text"),
            (good.replace("bare@1.0.0 ", "bare@0.9.0 "), "bare@1.0.0: its line in"),
            (good.replace("bare@1.0.0 ", "bare "), "expected `<name>@<version> <path of the file to ship>`"),
            (good.replace("@scope/bare@2.0.0 ", "@scope/bare "), ":4: expected `<name>@<version> <path of the file to ship>`"),
        ):
            with self.subTest(message):
                exceptions.write_text(text)
                result = self.run_save("--tree", str(self.tree), "--exceptions", str(exceptions))
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)

    def test_the_exceptions_list_is_read_by_name_and_version(self):
        """A node_modules tree often holds two versions of one package: each takes its own line."""
        _package(self.tree, "pkg", "1.0.0", {})
        _package(self.tree, "host", "1.0.0", {"LICENSE": "h"})
        _package(self.tree / "host" / "node_modules", "pkg", "2.0.0", {})
        (self.root / "ONE").write_text("one")
        (self.root / "TWO").write_text("two")
        exceptions = self.root / "exceptions.txt"
        both = ["README", "host@1.0.0/LICENSE", "pkg@1.0.0/ONE", "pkg@2.0.0/TWO"]
        cases = {
            "two versions, a line for each": ("pkg@1.0.0 ONE\npkg@2.0.0 TWO\n", None),
            "two versions, one line": ("pkg@1.0.0 ONE\n", "pkg@2.0.0 ("),
            "a line for another version of a package with no text": ("pkg@1.0.0 ONE\npkg@3.0.0 TWO\n", "pkg@2.0.0: its line in"),
            "a line left from a bump to a version with text": (
                "pkg@1.0.0 ONE\npkg@2.0.0 TWO\nhost@0.9.0 ONE\n",
                "has a line for host at version 0.9.0, which is not installed",
            ),
            "two lines for one version": ("pkg@1.0.0 ONE\npkg@1.0.0 TWO\n", "a second line for pkg@1.0.0"),
            "a list that is not there": (None, "the exceptions file is not there"),
        }
        for case, (text, message) in cases.items():
            with self.subTest(case):
                exceptions.unlink(missing_ok=True)
                if text is not None:
                    exceptions.write_text(text)
                # A line left from a bump is a fault with and without --strict.
                for strict in ((), ("--strict",)):
                    result = self.run_save("--tree", str(self.tree), "--exceptions", str(exceptions), *strict)
                    self.assertNotIn("Traceback", result.stderr)
                    if message is None:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(self.saved(), both)
                    else:
                        self.assertEqual(result.returncode, 1)
                        self.assertIn(message, result.stderr)

    def test_one_version_with_text_and_one_without_takes_one_line(self):
        _package(self.tree, "pkg", "1.0.0", {})
        _package(self.tree, "host", "1.0.0", {"LICENSE": "h"})
        _package(self.tree / "host" / "node_modules", "pkg", "2.0.0", {"LICENSE": "own"})
        (self.root / "ONE").write_text("one")
        exceptions = self.root / "exceptions.txt"
        exceptions.write_text("pkg@1.0.0 ONE\n")
        result = self.run_save("--tree", str(self.tree), "--exceptions", str(exceptions), "--strict")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved(), ["README", "host@1.0.0/LICENSE", "pkg@1.0.0/ONE", "pkg@2.0.0/LICENSE"])

    def test_a_file_that_cannot_be_written_fails_without_a_traceback(self):
        _package(self.tree, "has-one", "1.0.0", {"LICENSE": "a"})
        self.out.write_text("a file where the directory goes")
        result = self.run_save("--tree", str(self.tree))
        self.assertEqual(result.returncode, 1)
        self.assertIn("npm_notices.py: ", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_a_file_with_a_license_name_is_a_text_only_with_a_text_extension_and_something_in_it(self):
        for file_name, counts in (
            ("LICENSE", True),
            ("LICENSE-MIT", True),
            ("license.md", True),
            ("LICENCE.TXT", True),
            ("COPYING.markdown", True),
            ("LICENSE.APACHE2", True),
            ("LICENSE.rst", True),
            ("COPYING.LESSER", True),
            ("LICENSE.BSD-3-Clause", True),
            ("license.js", False),
            ("LICENSE.json", False),
            ("licenses.json", False),
            ("LICENSE.MJS", False),
            ("licenses.d.ts", False),
            ("copyright.html", False),
        ):
            with self.subTest(file_name):
                with tempfile.TemporaryDirectory() as scratch:
                    tree = pathlib.Path(scratch) / "node_modules"
                    _package(tree, "one", "1.0.0", {file_name: "text"})
                    out = pathlib.Path(scratch) / "out"
                    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "save", str(out), "--tree", str(tree)], capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode == 0, counts, result.stderr)
                    self.assertEqual((out / "one@1.0.0" / file_name).is_file(), counts)
        _package(self.tree, "hollow", "1.0.0", {"LICENSE": ""})
        _package(self.tree, "blank", "1.0.0", {"LICENSE": " \n\t\n"})
        _package(self.tree, "full", "1.0.0", {"LICENSE": "text", "LICENSE.APACHE2": "more", "NOTICE": "\n"})
        result = self.run_save("--tree", str(self.tree))
        self.assertEqual(result.returncode, 1)
        self.assertIn("hollow@1.0.0 (", result.stderr)
        self.assertIn("blank@1.0.0 (", result.stderr)
        self.assertNotIn("full@", result.stderr)
        shutil.rmtree(self.tree / "hollow")
        shutil.rmtree(self.tree / "blank")
        self.assertEqual(self.run_save("--tree", str(self.tree)).returncode, 0)
        # A second license file beside LICENSE is collected, and a blank file is not.
        self.assertEqual(self.saved(), ["README", "full@1.0.0/LICENSE", "full@1.0.0/LICENSE.APACHE2"])

    def test_a_hidden_entry_of_a_tree_is_no_package(self):
        _package(self.tree, "plain", "1.0.0", {"LICENSE": "a"})
        (self.tree / ".bin").mkdir()
        (self.tree / ".bin" / "plain").write_text("#!/usr/bin/env node\n")
        (self.tree / ".package-lock.json").write_text("{}")
        # A hidden directory with a package.json and no node_modules: a cache, and no package.
        _package(self.tree, ".cache/kept", "9.0.0", {})
        (self.tree / "@scope").mkdir()
        (self.tree / "@scope" / ".hidden").mkdir()
        (self.tree / "@scope" / "a-file").write_text("")
        result = self.run_save("--tree", str(self.tree))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved(), ["README", "plain@1.0.0/LICENSE"])

    def test_a_tree_the_script_cannot_read_in_full_fails(self):
        cases = {
            "a directory with no package.json": ("stray/index.js", "stray: a package directory with no package.json"),
            "an empty directory": ("stray/", "stray: a package directory with no package.json"),
            "a scoped directory with no package.json": ("@scope/stray/index.js", "stray: a package directory with no package.json"),
            "a nested directory with no package.json": ("plain/node_modules/stray/index.js", "stray: a package directory with no package.json"),
            "a pnpm store": (".pnpm/node_modules/inner/package.json", ".pnpm: a hidden directory that holds a node_modules"),
            "a pnpm store, deeper": (".pnpm/inner@1.0.0/node_modules/inner/package.json", ".pnpm: a hidden directory that holds a node_modules"),
            "a hidden directory of a scope": ("@scope/.store/node_modules/inner/package.json", ".store: a hidden directory that holds a node_modules"),
        }
        for case, (relative, message) in cases.items():
            with self.subTest(case):
                with tempfile.TemporaryDirectory() as scratch:
                    tree = pathlib.Path(scratch) / "node_modules"
                    _package(tree, "plain", "1.0.0", {"LICENSE": "a"})
                    path = tree / relative
                    if relative.endswith("/"):
                        path.mkdir(parents=True)
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(json.dumps({"name": "inner", "version": "1.0.0"}))
                    out = pathlib.Path(scratch) / "out"
                    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "save", str(out), "--tree", str(tree)], capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertFalse(out.exists())

    def test_a_package_kept_outside_node_modules_is_not_seen(self):
        """The limit the script's docstring states: only `node_modules` directories are read."""
        _package(self.tree, "good", "1.0.0", {"LICENSE": "a"})
        _package(self.tree / "good" / "vendor", "inner", "2.0.0", {})
        _package(self.tree / "good" / "deps" / "node_modules", "deep", "3.0.0", {})
        result = self.run_save("--tree", str(self.tree))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved(), ["README", "good@1.0.0/LICENSE"])
        self.assertIn("`vendor/inner/package.json`, `deps/node_modules/deep`) is\nnot seen", SCRIPT.read_text())

    def test_text_the_script_cannot_use_fails_without_a_traceback(self):
        package = _package(self.tree, "plain", "1.0.0", {"LICENSE": "a"})
        exceptions = self.root / "exceptions.txt"
        exceptions.write_bytes(b"# caf\xe9\n")
        result = self.run_save("--tree", str(self.tree), "--exceptions", str(exceptions))
        self.assertEqual(result.returncode, 1)
        self.assertIn("npm_notices.py: a name, a version or the exceptions file is not text the script can use: ", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        for field in ("name", "version"):
            with self.subTest(field):
                manifest = {"name": "plain", "version": "1.0.0"}
                manifest[field] += "\u0000"
                (package / "package.json").write_text(json.dumps(manifest))
                result = self.run_save("--tree", str(self.tree))
                self.assertEqual(result.returncode, 1)
                self.assertIn("npm_notices.py: a name, a version or the exceptions file is not text the script can use: ", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(self.out.exists())

    def test_a_name_or_a_version_that_leaves_the_output_directory_fails_and_writes_nothing(self):
        cases = {
            "a version that climbs": ("fine", "1.0.0/../../../escaped", "the version"),
            "a version with a separator": ("fine", "1.0.0/sub", "the version"),
            "a name that climbs": ("../escaped", "1.0.0", "the name"),
            "a scope that climbs": ("@../escaped", "1.0.0", "the name"),
            "a name of three parts": ("@a/b/c", "1.0.0", "the name"),
            "a name of two parts with no scope": ("a/b", "1.0.0", "the name"),
            "a name with a backslash": ("a\\b", "1.0.0", "the name"),
        }
        for case, (name, version, message) in cases.items():
            with self.subTest(case):
                with tempfile.TemporaryDirectory() as scratch:
                    directory = pathlib.Path(scratch) / "node_modules" / "disguise"
                    directory.mkdir(parents=True)
                    (directory / "package.json").write_text(json.dumps({"name": name, "version": version}))
                    (directory / "LICENSE").write_text("text")
                    out = pathlib.Path(scratch) / "deep" / "out"
                    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "save", str(out), "--tree", str(directory.parent)], capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual([path.name for path in pathlib.Path(scratch).rglob("*") if path.name in ("escaped", "out")], [])

    def test_two_copies_of_one_version_must_agree_on_a_file(self):
        _package(self.tree, "twice", "1.0.0", {"LICENSE": "a"})
        _package(self.tree / "other" / "node_modules", "twice", "1.0.0", {"LICENSE": "a", "NOTICE": "n"})
        (self.tree / "other" / "package.json").write_text(json.dumps({"name": "other", "version": "1.0.0"}))
        (self.tree / "other" / "LICENSE").write_text("o")
        result = self.run_save("--tree", str(self.tree))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved(), ["README", "other@1.0.0/LICENSE", "twice@1.0.0/LICENSE", "twice@1.0.0/NOTICE"])
        (self.tree / "other" / "node_modules" / "twice" / "LICENSE").write_text("another text")
        result = self.run_save("--tree", str(self.tree))
        self.assertEqual(result.returncode, 1)
        self.assertIn("two copies of twice@1.0.0 carry a different LICENSE", result.stderr)

    def test_one_bundle_of_several_may_name_no_package(self):
        _package(self.tree, "bundled", "1.0.0", {"LICENSE": "a"})
        entry = self.project / "dist" / "entry.js"
        chunk = self.bundle("node_modules/bundled/index.js")
        entry.write_text("import './chunk.js';\n")
        result = self.run_save("--bundle", str(entry), "--bundle", str(chunk))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved(), ["README", "bundled@1.0.0/LICENSE"])

    def test_a_bundle_the_script_cannot_read_fails(self):
        _package(self.tree, "present", "1.0.0", {"LICENSE": "a"})
        cases = {
            "no module comment": ((), "no `// node_modules/...` comment"),
            "a package that was pruned": (("node_modules/present/index.js", "node_modules/pruned/index.js"), "node_modules/pruned, which is not on disk"),
            "a comment that ends at node_modules": (("node_modules/present/index.js", "node_modules/present/node_modules"), "`// node_modules/present/node_modules` names no file of a package"),
            "a comment that ends at a package": (("node_modules/present",), "`// node_modules/present` names no file of a package"),
            "a comment that ends at a scope": (("node_modules/@scope/present",), "`// node_modules/@scope/present` names no file of a package"),
        }
        for name, (modules, message) in cases.items():
            with self.subTest(name):
                result = self.run_save("--bundle", str(self.bundle(*modules)))
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_wrong_arguments_fail(self):
        self.assertEqual(self.run_save().returncode, 2)
        self.assertEqual(self.run_save("--tree", str(self.tree), "--strict").returncode, 2)
        result = self.run_save("--tree", str(self.root / "absent"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a directory", result.stderr)
        result = self.run_save("--tree", str(self.tree))
        self.assertEqual(result.returncode, 1)
        self.assertIn("no package in", result.stderr)
        (self.tree / "broken").mkdir()
        for manifest in ({}, {"name": "broken"}, {"version": "1.0.0"}, {"name": "broken", "version": ""}, ["broken", "1.0.0"]):
            with self.subTest(manifest=manifest):
                (self.tree / "broken" / "package.json").write_text(json.dumps(manifest))
                result = self.run_save("--tree", str(self.tree))
                self.assertEqual(result.returncode, 1)
                self.assertIn("package.json: no name or version", result.stderr)


if __name__ == "__main__":
    unittest.main()
