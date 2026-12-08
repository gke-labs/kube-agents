"""The operator's and a2a's copies of the bus test helper stay the same.

k8s-operator/internal/bustest and a2a/internal/bustest are one package kept
twice, since neither Go module imports the other (#8505). They hold the same
files, and each file matches its twin byte for byte once its `package` line is
set aside, so a fix, or even a comment, made to one copy and not the other
fails here.
"""

from __future__ import annotations

import pathlib
import re
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_COPIES = (
    _REPO_ROOT / "k8s-operator" / "internal" / "bustest",
    _REPO_ROOT / "a2a" / "internal" / "bustest",
)
_PACKAGE_LINE = re.compile(r"^package [A-Za-z_][A-Za-z0-9_]*$", re.MULTILINE)


def _normalised(path: pathlib.Path) -> str:
    """The file with its package line replaced by a marker, and nothing else."""
    return _PACKAGE_LINE.sub("package <bustest>", path.read_text(encoding="utf-8"), count=1)


def _files(copy: pathlib.Path) -> set[str]:
    return {p.name for p in copy.iterdir() if p.is_file()}


class BustestCopiesMatchTest(unittest.TestCase):
    def test_both_copies_hold_the_same_files(self):
        first, second = (_files(c) for c in _COPIES)
        self.assertTrue(first, f"{_COPIES[0]} is empty")
        self.assertEqual(first, second, "add or remove a file in both copies")

    def test_each_file_matches_its_twin(self):
        first, second = _COPIES
        for name in sorted(_files(first) & _files(second)):
            with self.subTest(file=name):
                self.assertEqual(
                    _normalised(first / name),
                    _normalised(second / name),
                    f"{name} differs between {first.relative_to(_REPO_ROOT)} and {second.relative_to(_REPO_ROOT)}: change both",
                )

    def test_only_the_package_line_is_set_aside(self):
        """A comment edit must still fail: the normalisation touches nothing
        but the first package line."""
        text = "// doc\npackage bustest\n\n// a comment\nfunc f() {}\n"
        edited = text.replace("a comment", "another comment")
        self.assertNotEqual(
            _PACKAGE_LINE.sub("package <bustest>", text, count=1),
            _PACKAGE_LINE.sub("package <bustest>", edited, count=1),
        )
        self.assertEqual(
            _PACKAGE_LINE.sub("package <bustest>", text, count=1),
            _PACKAGE_LINE.sub("package <bustest>", text.replace("package bustest", "package other"), count=1),
        )


if __name__ == "__main__":
    unittest.main()
