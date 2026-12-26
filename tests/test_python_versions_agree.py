#!/usr/bin/env python3
"""CI's Python is the Python inside the platform agent image.

`.python-version` is what the required Python sweep and most workflows run on.
`.agent-python-version` is the Python the agent image inherits from its base,
where the agent's scripts and plugins execute. While the two agree, one sweep
answers for both. When the image's Python moves, this test fails: move
`.python-version` with it, or give the sweep a second job on the image's
Python (`python-tests.yml` had one until the files agreed).
"""

import pathlib
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CI_VERSION_FILE = REPO_ROOT / ".python-version"
AGENT_VERSION_FILE = REPO_ROOT / ".agent-python-version"


def _version(path):
    return path.read_text(encoding="utf-8").strip()


class PythonVersionsAgreeTest(unittest.TestCase):
    def test_ci_runs_the_python_of_the_agent_image(self):
        self.assertEqual(
            _version(CI_VERSION_FILE),
            _version(AGENT_VERSION_FILE),
            f"{CI_VERSION_FILE.name} and {AGENT_VERSION_FILE.name} differ: the required sweep "
            "no longer runs on the Python the agent executes on. Move the first to match, or "
            "add a sweep job on the second.",
        )

    def test_both_files_name_a_version(self):
        for path in (CI_VERSION_FILE, AGENT_VERSION_FILE):
            with self.subTest(path=path.name):
                self.assertTrue(_version(path), f"{path.name} is empty")


if __name__ == "__main__":
    unittest.main()
