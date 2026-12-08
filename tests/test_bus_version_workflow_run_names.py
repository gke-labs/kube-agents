"""Every test the bus version workflow names in a `-run` list exists.

`bus-nats-server-versions.yml` runs a chosen set of bus tests on the real
nats-server binary of the pin and each upgrade hop, one `go test -run
'^(A|B|...)$' <packages>` per module. `go test` treats a name that matches
nothing as nothing to run: it prints `ok ... [no tests to run]` and exits 0.
A renamed or deleted test, or a typo in the list, would drop out of the
real-binary run with every row still green (#8660). This reads each step's
list and packages, and fails on a name with no `func <Name>(t *testing.T)` in
a `_test.go` file of those packages.
"""

from __future__ import annotations

import pathlib
import re
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "bus-nats-server-versions.yml"

# go test -count=3 -run '^(TestA|TestB)$' \
#   ./pkg/ ./other/
_GO_TEST = re.compile(r"go test\b(?P<args>.*?)(?:\n\s*\n|\Z)", re.DOTALL)
_RUN_LIST = re.compile(r"-run\s+'\^\((?P<names>[^)]*)\)\$'")
_PACKAGE = re.compile(r"(?<!\S)(\./[\w./-]*)")
_TEST_NAME = re.compile(r"^Test\w+$")


def _steps() -> list[dict]:
    doc = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    return [s for job in doc["jobs"].values() for s in job.get("steps", [])]


def _run_lists() -> list[tuple[str, pathlib.Path, list[str], list[pathlib.Path]]]:
    """(step name, module dir, test names, package dirs) for each go test -run."""
    found = []
    for step in _steps():
        run = step.get("run", "")
        if "go test" not in run:
            continue
        module = _REPO_ROOT / step.get("working-directory", ".")
        for m in _GO_TEST.finditer(run):
            args = m.group("args").replace("\\\n", " ")
            names = _RUN_LIST.search(args)
            if names is None:
                continue
            packages = [module / p for p in _PACKAGE.findall(args[names.end() :])]
            found.append((step.get("name", "?"), module, names.group("names").split("|"), packages))
    return found


def _defined(name: str, packages: list[pathlib.Path]) -> bool:
    decl = re.compile(rf"^func {re.escape(name)}\(t \*testing\.T\) {{", re.MULTILINE)
    return any(decl.search(f.read_text(encoding="utf-8")) for pkg in packages for f in pkg.glob("*_test.go"))


class BusVersionWorkflowRunNamesTest(unittest.TestCase):
    def test_each_module_step_has_a_run_list(self):
        modules = {module.name for _, module, _, _ in _run_lists()}
        self.assertEqual(modules, {"k8s-operator", "a2a"}, "expected one -run list per module's step")

    def test_every_listed_package_exists(self):
        for step, _, _, packages in _run_lists():
            self.assertTrue(packages, f"{step}: no packages after the -run list")
            for pkg in packages:
                with self.subTest(step=step, package=str(pkg.relative_to(_REPO_ROOT))):
                    self.assertTrue(pkg.is_dir(), f"{step}: {pkg.relative_to(_REPO_ROOT)} is not a directory")

    def test_every_listed_test_exists(self):
        for step, _, names, packages in _run_lists():
            for name in names:
                with self.subTest(step=step, test=name):
                    self.assertRegex(name, _TEST_NAME, f"{step}: {name!r} is not a plain test name")
                    self.assertTrue(
                        _defined(name, packages),
                        f"{step}: no func {name}(t *testing.T) in {', '.join(str(p.relative_to(_REPO_ROOT)) for p in packages)}",
                    )

    def test_a_missing_name_is_caught(self):
        """The check itself: a made-up name is not found, a real one is."""
        _, _, names, packages = _run_lists()[0]
        self.assertTrue(_defined(names[0], packages))
        self.assertFalse(_defined(names[0] + "Typo", packages))


if __name__ == "__main__":
    unittest.main()
