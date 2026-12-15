"""Hold the paths in the root `.wiz` ignore file to the tree.

An entry in `.wiz` names one file. When that file moves, the entry stops
matching and the scanner reports the finding again, with nothing to say why.
"""

import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WIZ_FILE = REPO_ROOT / ".wiz"
REASON_KEY = "reason"


def _entries() -> list[tuple[str, str, dict]]:
    document = yaml.safe_load(WIZ_FILE.read_text(encoding="utf-8"))
    return [
        (rule, path, body)
        for rule, paths in document["ignore"]["secrets"].items()
        for path, body in paths.items()
    ]


class WizIgnorePathsTest(unittest.TestCase):
    def test_the_file_has_entries(self) -> None:
        self.assertTrue(_entries())

    def test_every_ignored_path_is_a_file_in_the_tree(self) -> None:
        for rule, path, _ in _entries():
            with self.subTest(rule=rule, path=path):
                self.assertFalse(path.startswith("/"), "paths are relative to the repository root")
                self.assertTrue((REPO_ROOT / path).is_file())

    def test_every_entry_gives_a_reason(self) -> None:
        for rule, path, body in _entries():
            with self.subTest(rule=rule, path=path):
                self.assertTrue(body.get(REASON_KEY))


if __name__ == "__main__":
    unittest.main()
