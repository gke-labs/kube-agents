"""hack/licenses/python_notices.py collects each installed distribution's license files, or fails.

The image builds run the script against the interpreter they ship, and a
distribution with no license text fails the build. These tests run it against
site-packages directories made here: each kind of place a license file sits
in, each fault, and the exceptions list.

    python3 -m unittest tests/test_python_notices.py
"""

from __future__ import annotations

import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "hack" / "licenses" / "python_notices.py"
#: Build contexts that cannot reach hack/licenses carry a copy of the script.
SCRIPT_COPIES = ("examples/inference-replay/replay-proxy/python_notices.py",)


def _distribution(site: pathlib.Path, name: str, version: str, files: dict[str, str], declared: tuple[str, ...] = (), suffix: str = ".dist-info") -> pathlib.Path:
    directory = site / f"{name}-{version}{suffix}"
    directory.mkdir(parents=True)
    metadata = f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n" + "".join(f"License-File: {path}\n" for path in declared)
    (directory / ("METADATA" if suffix == ".dist-info" else "PKG-INFO")).write_text(metadata + "\nA description.\nName: not-a-header\n")
    for relative, text in files.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return directory


class PythonNoticesTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = pathlib.Path(scratch.name)
        self.site = self.root / "site-packages"
        self.site.mkdir()
        self.out = self.root / "out"

    def run_save(self, *extra: str, site: pathlib.Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "save", str(self.out), "--site-packages", str(site or self.site), *extra],
            capture_output=True,
            text=True,
            check=False,
        )

    def saved(self) -> list[str]:
        return sorted(path.relative_to(self.out).as_posix() for path in self.out.rglob("*") if path.is_file())

    def test_each_place_a_license_file_sits_in_is_collected(self):
        _distribution(self.site, "Pep_639.Pkg", "1.0", {"licenses/LICENSE": "a", "licenses/vendored/COPYING.txt": "b"}, declared=("LICENSE", "vendored/COPYING.txt"))
        _distribution(self.site, "older-wheel", "2.0", {"LICENSE.rst": "c", "NOTICE": "d", "AUTHORS.md": "e", "RECORD": "f"}, declared=("LICENSE.rst",))
        _distribution(self.site, "declared-only", "3.0", {"APACHE-2.0.txt": "g"}, declared=("APACHE-2.0.txt",))
        _distribution(self.site, "an_egg", "4.0", {"COPYING": "h"}, suffix=".egg-info")
        (self.site / "a_module.py").write_text("")
        result = self.run_save()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("4 distributions", result.stdout)
        self.assertEqual(
            self.saved(),
            [
                "README",
                "an-egg-4.0/COPYING",
                "declared-only-3.0/APACHE-2.0.txt",
                "older-wheel-2.0/AUTHORS.md",
                "older-wheel-2.0/LICENSE.rst",
                "older-wheel-2.0/NOTICE",
                "pep-639-pkg-1.0/LICENSE",
                "pep-639-pkg-1.0/vendored/COPYING.txt",
            ],
        )
        self.assertEqual((self.out / "older-wheel-2.0" / "LICENSE.rst").read_text(), "c")

    def test_the_files_are_readable_by_any_user_and_writable_by_the_owner_only(self):
        directory = _distribution(self.site, "pkg", "1.0", {"licenses/sub/LICENSE": "a"})
        (directory / "licenses" / "sub" / "LICENSE").chmod(0o600)
        self.assertEqual(self.run_save().returncode, 0)
        for path in [self.out, *self.out.rglob("*")]:
            with self.subTest(path=path):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755 if path.is_dir() else 0o644)

    def test_a_distribution_with_no_license_text_fails_and_writes_nothing(self):
        _distribution(self.site, "has-one", "1.0", {"LICENSE": "a"})
        _distribution(self.site, "bare", "1.0", {"RECORD": "x"})
        _distribution(self.site, "notice-only", "2.0", {"NOTICE.txt": "x", "AUTHORS": "y"})
        _distribution(self.site, "names-a-missing-file", "3.0", {}, declared=("LICENSE",))
        result = self.run_save()
        self.assertEqual(result.returncode, 1)
        for label in ("bare-1.0", "notice-only-2.0", "names-a-missing-file-3.0"):
            self.assertIn(f"{label} (", result.stderr)
        self.assertNotIn("has-one", result.stderr)
        self.assertFalse(self.out.exists())

    def test_an_egg_info_file_has_no_license_text(self):
        (self.site / "flat-1.0.egg-info").write_text("Metadata-Version: 1.1\nName: flat\nVersion: 1.0\n")
        result = self.run_save()
        self.assertEqual(result.returncode, 1)
        self.assertIn("flat-1.0 (", result.stderr)

    def test_a_license_file_line_cannot_take_a_file_from_outside_the_metadata(self):
        (self.site / "LICENSE").write_text("another package's")
        _distribution(self.site, "climber", "1.0", {}, declared=("../LICENSE",))
        result = self.run_save()
        self.assertEqual(result.returncode, 1)
        self.assertIn("climber-1.0 (", result.stderr)

    def test_an_exceptions_line_supplies_the_text(self):
        _distribution(self.site, "Bare_Pkg", "1.0", {})
        _distribution(self.site, "in-image", "2.0", {"NOTICE": "n"})
        texts = self.root / "list"
        (texts / "python-texts" / "bare-pkg").mkdir(parents=True)
        (texts / "python-texts" / "bare-pkg" / "LICENSE").write_text("vendored")
        (self.root / "IMAGE-LICENSE").write_text("of the image")
        exceptions = texts / "exceptions.txt"
        exceptions.write_text(
            "# why, and where the text is from\n"
            "bare.pkg==1.0 python-texts/bare-pkg/LICENSE\n"
            "\n"
            f"in-image==2.0 {self.root / 'IMAGE-LICENSE'}\n"
            "not-installed==9 python-texts/none/LICENSE\n"
        )
        result = self.run_save("--exceptions", str(exceptions))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved(), ["README", "bare-pkg-1.0/LICENSE", "in-image-2.0/IMAGE-LICENSE", "in-image-2.0/NOTICE"])
        self.assertEqual((self.out / "bare-pkg-1.0" / "LICENSE").read_text(), "vendored")

    def test_a_wrong_exceptions_list_fails(self):
        _distribution(self.site, "bare", "1.0", {})
        _distribution(self.site, "has-one", "1.0", {"LICENSE": "a"})
        (self.root / "TEXT").write_text("t")
        (self.root / "EMPTY").write_text("")
        cases = {
            "a line nothing needs": ("bare==1.0 TEXT\nhas-one==1.0 TEXT\n", "has-one-1.0 carries its own license text"),
            "a text that is missing": ("bare==1.0 MISSING\n", "is missing or empty"),
            "a text that is empty": ("bare==1.0 EMPTY\n", "is missing or empty"),
            "a line for another version": ("bare==0.9 TEXT\n", "bare-1.0: its line in"),
            "a line with one field": ("bare==1.0\n", "expected `<name>==<version> <path"),
            "a line with no version": ("bare TEXT\n", "expected `<name>==<version> <path"),
            "two lines for one distribution": ("bare==1.0 TEXT\nBare==1.0 TEXT\n", "a second line for bare"),
        }
        for name, (text, message) in cases.items():
            with self.subTest(name):
                exceptions = self.root / "exceptions.txt"
                exceptions.write_text(text)
                result = self.run_save("--exceptions", str(exceptions))
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.out.exists())

    def test_a_directory_with_no_distribution_fails(self):
        result = self.run_save()
        self.assertEqual(result.returncode, 1)
        self.assertIn("no package in", result.stderr)
        result = self.run_save(site=self.root / "absent")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a directory", result.stderr)

    def test_two_copies_of_one_distribution_give_one_directory(self):
        other = self.root / "other-site"
        _distribution(self.site, "twice", "1.0", {"LICENSE": "a"})
        _distribution(other, "twice", "1.0", {"LICENSE": "a", "COPYING": "b"})
        result = self.run_save("--site-packages", str(other))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved(), ["README", "twice-1.0/COPYING", "twice-1.0/LICENSE"])

    def test_two_copies_of_one_distribution_must_agree_on_a_file(self):
        other = self.root / "other-site"
        _distribution(self.site, "twice", "1.0", {"LICENSE": "a"})
        _distribution(other, "twice", "1.0", {"LICENSE": "another text"})
        result = self.run_save("--site-packages", str(other))
        self.assertEqual(result.returncode, 1)
        self.assertIn("two copies of twice-1.0 carry a different LICENSE", result.stderr)
        self.assertFalse(self.out.exists())

    def test_a_vendored_distribution_is_collected(self):
        _distribution(self.site, "outer", "1.0", {"LICENSE": "a"})
        _distribution(self.site / "outer" / "_vendor", "inner", "2.0", {"LICENSE": "b"})
        _distribution(self.site / "outer" / "_vendor" / "inner-2.0.dist-info", "not-a-distribution", "3.0", {})
        result = self.run_save()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.saved(), ["README", "inner-2.0/LICENSE", "outer-1.0/LICENSE"])

    def test_a_vendored_distribution_with_no_license_text_fails(self):
        _distribution(self.site, "outer", "1.0", {"LICENSE": "a"})
        _distribution(self.site / "outer" / "_vendor", "inner", "2.0", {})
        result = self.run_save()
        self.assertEqual(result.returncode, 1)
        self.assertIn("inner-2.0 (", result.stderr)

    def test_an_empty_file_is_no_license_text(self):
        _distribution(self.site, "empty", "1.0", {"LICENSE": "", "licenses/COPYING": ""}, declared=("COPYING",))
        result = self.run_save()
        self.assertEqual(result.returncode, 1)
        self.assertIn("empty-1.0 (", result.stderr)
        _distribution(self.site, "half", "1.0", {"LICENSE": "", "COPYING": "a"})
        (self.site / "empty-1.0.dist-info" / "LICENSE").write_text("a")
        self.assertEqual(self.run_save().returncode, 0)
        self.assertEqual(self.saved(), ["README", "empty-1.0/LICENSE", "half-1.0/COPYING"])

    def test_a_name_or_version_cannot_leave_the_output_directory(self):
        cases = {
            "a version that climbs": ("pkg", "x/../../../escaped"),
            "a version with a separator": ("pkg", "1/2"),
            "a version with a backslash": ("pkg", "1\\2"),
            "a version that is the parent": ("pkg", ".."),
            "a name that climbs": ("../../escaped", "1.0"),
        }
        for index, (name, (dist_name, version)) in enumerate(cases.items()):
            with self.subTest(name):
                site = self.root / f"site-{index}"
                directory = site / "bad-1.0.dist-info"
                (directory / "licenses").mkdir(parents=True)
                (directory / "METADATA").write_text(f"Metadata-Version: 2.4\nName: {dist_name}\nVersion: {version}\n")
                (directory / "licenses" / "LICENSE").write_text("a")
                result = self.run_save(site=site)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertRegex(result.stderr, r"holds a path separator|holds `\.\.`")
                self.assertFalse(self.out.exists())
                self.assertEqual([path.name for path in self.root.iterdir() if "escaped" in path.name], [])

    def test_a_license_file_line_that_climbs_inside_the_metadata_is_not_followed(self):
        _distribution(self.site, "climber", "1.0", {"licenses/LICENSE": "a", "RECORD": "r"}, declared=("../RECORD", "sub/../LICENSE"))
        self.assertEqual(self.run_save().returncode, 0)
        self.assertEqual(self.saved(), ["README", "climber-1.0/LICENSE"])

    def test_a_metadata_directory_with_no_metadata_file_fails_with_its_path(self):
        (self.site / "broken-1.0.dist-info").mkdir()
        result = self.run_save()
        self.assertEqual(result.returncode, 1)
        self.assertIn("broken-1.0.dist-info: no METADATA file", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_strict_fails_on_a_line_for_a_distribution_that_is_not_installed(self):
        _distribution(self.site, "bare", "1.0", {})
        (self.root / "TEXT").write_text("t")
        exceptions = self.root / "exceptions.txt"
        exceptions.write_text("bare==1.0 TEXT\nnot-installed==2.0 TEXT\n")
        self.assertEqual(self.run_save("--exceptions", str(exceptions)).returncode, 0)
        result = self.run_save("--exceptions", str(exceptions), "--strict")
        self.assertEqual(result.returncode, 1)
        self.assertIn("has a line for not-installed, which is not installed", result.stderr)
        exceptions.write_text("bare==1.0 TEXT\n")
        self.assertEqual(self.run_save("--exceptions", str(exceptions), "--strict").returncode, 0)
        self.assertEqual(self.run_save("--strict").returncode, 2)

    def test_the_named_constants_hold_the_literals(self):
        """No field name, encoding or sysconfig key is a literal below the constants (core_engineering.md)."""
        body = SCRIPT.read_text().split("class NoticesError", 1)[1]
        for literal in ('"Name"', '"Version"', '"License-File"', '"utf-8"', '"replace"', '"purelib"', '"platlib"'):
            with self.subTest(literal=literal):
                self.assertNotIn(literal, body)

    def test_the_default_is_the_running_interpreter(self):
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "save", str(self.out)], capture_output=True, text=True, check=False)
        self.assertIn("python_notices.py: ", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_the_copies_match_the_script(self):
        for rel in SCRIPT_COPIES:
            with self.subTest(copy=rel):
                self.assertEqual((REPO_ROOT / rel).read_bytes(), SCRIPT.read_bytes(), f"{rel} differs from hack/licenses/python_notices.py; copy it again")


if __name__ == "__main__":
    unittest.main()
