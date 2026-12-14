"""A test in a2a/ that skips under -race runs in a pass without it.

`a2a-test.yml` runs the module's tests with `go test -race ./...`. A test that
scans megabytes of text on one goroutine gives the race detector nothing to
find and costs ten to twenty times the CPU under it, so such a test skips in
a -race build (`largeInput` in a2a/lib/answerscrub/large_input_test.go) and
the workflow's `Run Tests` step runs its package a second time without -race.
The skip and the second pass are in different files. If the second pass left
the workflow, or a new package took the skip without one, those tests would
run nowhere and the job would still report green. This holds the two together.
"""

import pathlib
import re
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_MODULE = _REPO_ROOT / "a2a"
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "a2a-test.yml"
_TEST_STEP = "Run Tests"
#: A skip that a -race build takes: `t.Skip` inside `if raceEnabled {`.
_RACE_SKIP = re.compile(r"if raceEnabled \{\n\s*t\.Skip\(")
#: A `go test` command line, with its flags and package arguments.
_GO_TEST = re.compile(r"\bgo test\b([^\n]*)")
_RACE_FLAG = "-race"


def _packages_that_skip_under_race() -> set[str]:
    found = set()
    for path in _MODULE.rglob("*_test.go"):
        if _RACE_SKIP.search(path.read_text(encoding="utf-8")):
            found.add(path.parent.relative_to(_MODULE).as_posix())
    return found


def _packages_tested_without_race() -> set[str]:
    doc = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    runs = [
        str(step.get("run", ""))
        for job in doc["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == _TEST_STEP
    ]
    found = set()
    for run in runs:
        code = "\n".join(line for line in run.splitlines() if not line.lstrip().startswith("#"))
        for match in _GO_TEST.finditer(code):
            args = match.group(1).split()
            if _RACE_FLAG in args:
                continue
            found.update(arg.removeprefix("./").strip("/") for arg in args if arg.startswith("./"))
    return found


class A2ANoRacePassTest(unittest.TestCase):
    def test_the_sweep_finds_the_skip(self) -> None:
        self.assertIn(
            "lib/answerscrub",
            _packages_that_skip_under_race(),
            "no test in a2a/lib/answerscrub skips under -race; this test's pattern no longer matches the skip it guards",
        )

    def test_each_package_that_skips_under_race_runs_without_it(self) -> None:
        self.assertEqual(
            set(),
            _packages_that_skip_under_race() - _packages_tested_without_race(),
            f"these a2a packages skip tests under -race and {_WORKFLOW.name}'s {_TEST_STEP!r} step "
            "runs no `go test` without -race over them, so those tests run nowhere",
        )


if __name__ == "__main__":
    unittest.main()
