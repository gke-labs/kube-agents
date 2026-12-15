"""A test in a2a/ that skips under -race runs in a pass without it.

`a2a-test.yml` runs the module's tests with `go test -race ./...`. A test that
is one CPU-heavy scan on one goroutine gives the race detector nothing to
find and costs ten to twenty times the CPU under it, so such a test skips in
a -race build (`largeInput` in a2a/lib/answerscrub/large_input_test.go) and
the workflow's `Run Tests` step runs its package a second time without -race.
The skip and the second pass are in different files. If the second pass left
the workflow, or a new package took the skip without one, those tests would
run nowhere and the job would still report green. This holds the two together.

The second pass is held as written. Reading a shell line for what it runs is
a guess: `|| true`, a `-run` filter, `GOFLAGS=-race` and `echo` in front all
leave a line that still names the package and runs none of its skipped tests.
So a package that skips under -race has one exact line here, and an edit to
that line in the workflow fails this test until the line here is changed too.
"""

import pathlib
import re
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_MODULE = _REPO_ROOT / "a2a"
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "a2a-test.yml"
_TEST_STEP = "Run Tests"
#: A skip that a -race build takes: `t.Skip`, `t.Skipf` or `t.SkipNow` inside `if raceEnabled {`.
_RACE_SKIP = re.compile(r"if raceEnabled \{\n\s*t\.Skip(f|Now)?\(")
#: The whole line that runs each such package without -race, by package.
_NO_RACE_PASS = {
    "lib/answerscrub": "go test -timeout 20m ./lib/answerscrub/",
}
#: go test reads flags from this too, so a -race there reaches the second pass.
_GOFLAGS = "GOFLAGS"


def _packages_that_skip_under_race() -> set[str]:
    found = set()
    for path in _MODULE.rglob("*_test.go"):
        if _RACE_SKIP.search(path.read_text(encoding="utf-8")):
            found.add(path.parent.relative_to(_MODULE).as_posix())
    return found


def _test_step_lines() -> list[str]:
    """Each line of the `Run Tests` step's script, stripped, comments left out."""
    doc = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    return [
        line.strip()
        for job in doc["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == _TEST_STEP
        for line in str(step.get("run", "")).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


class A2ANoRacePassTest(unittest.TestCase):
    def test_the_sweep_finds_the_skip(self) -> None:
        self.assertIn(
            "lib/answerscrub",
            _packages_that_skip_under_race(),
            "no test in a2a/lib/answerscrub skips under -race; this test's pattern no longer matches the skip it guards",
        )

    def test_each_package_that_skips_under_race_runs_without_it(self) -> None:
        lines = _test_step_lines()
        for package in sorted(_packages_that_skip_under_race()):
            with self.subTest(package=package):
                self.assertIn(package, _NO_RACE_PASS, f"a2a/{package} skips tests under -race and has no line in _NO_RACE_PASS")
                self.assertIn(
                    _NO_RACE_PASS[package],
                    lines,
                    f"{_WORKFLOW.name}'s {_TEST_STEP!r} step has no line that is exactly this one, "
                    f"so the tests a2a/{package} skips under -race may run nowhere",
                )

    def test_goflags_cannot_put_the_second_pass_under_race(self) -> None:
        self.assertNotIn(_GOFLAGS, _WORKFLOW.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
