"""Every test the bus version workflow names in a `-run` list exists.

`bus-nats-server-versions.yml` runs a chosen set of bus tests on the real
nats-server binary of the pin and each upgrade hop, one `go test -run
'^(A|B|...)$' <packages>` per module. `go test` treats a name that matches
nothing as nothing to run: it prints `ok ... [no tests to run]` and exits 0.
A renamed or deleted test, or a typo in the list, would drop out of the
real-binary run with every row still green (#8660). This reads each step's
list and packages, and fails on a name with no `func <Name>(t *testing.T)` in
a `_test.go` file of those packages that a Linux runner builds, and on a
`-run` it can't read.

The operator step runs a second list only on a row whose version is at or
above the operator's one-to-three floor (`GROW_FLOOR`, the operator's
a2aBusGrowFloor): the one-to-three restore tests, whose restore-then-raise can
crash a server below it, and which the operator refuses there. This also
checks which tests each matrix row runs: every row runs the floor's own
real-server test, a row below the floor runs no restore-then-raise test, and
a row at or above it runs them all.
"""

from __future__ import annotations

import json
import pathlib
import re
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "bus-nats-server-versions.yml"
_IMAGES = _REPO_ROOT / "images.json"
_OPERATOR_STEP = "Run the operator's bus tests"
_FLOOR_GO = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_a2a_bus_grow_floor.go"
_PIN_GO = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_a2a_manifests.go"
# The tests that restore a stream at one replica and raise it to three on a
# real server, and the floor's own real-server test that stands in for them
# below the floor.
_GROW_RESTORE_TESTS = {"TestOneToThreeKeepsTheBus", "TestARestoreRunAgainOverAStreamTheServerTrimmedEndsWhereTheFirstRunDid"}
_GROW_FLOOR_TEST = "TestTheGrowFloorReadsRealServersAtTheirVersion"
_GO_FLOOR = re.compile(r"a2aBusGrowFloor = a2aBusServerVersion\{Major: (\d+), Minor: (\d+), Patch: (\d+)\}")
_GO_PIN = re.compile(r'^\s*defaultA2ANATSImage\s*=\s*"[^":]+:(\d+\.\d+\.\d+)', re.MULTILINE)
_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)")

# go test -count=3 -run '^(TestA|TestB)$' \
#   ./pkg/ ./other/
_RUN_LIST = re.compile(r"-run\s+'\^\((?P<names>[^)]*)\)\$'")
_PACKAGE = re.compile(r"(?<!\S)(\./[\w./-]*)")
_TEST_NAME = re.compile(r"^Test\w+$")
_BUILD_LINE = re.compile(r"^//go:build[ \t]+(?P<expr>.+)$", re.MULTILINE)
_PACKAGE_CLAUSE = re.compile(r"^package\s", re.MULTILINE)
# Go's filename constraints: name_GOOS, name_GOARCH or name_GOOS_GOARCH, before _test.go.
_KNOWN_OS = {"aix", "android", "darwin", "dragonfly", "freebsd", "hurd", "illumos", "ios", "js", "linux", "netbsd", "openbsd", "plan9", "solaris", "wasip1", "windows", "zos"}
_KNOWN_ARCH = {"386", "amd64", "arm", "arm64", "loong64", "mips", "mipsle", "mips64", "mips64le", "ppc64", "ppc64le", "riscv64", "s390x", "wasm"}
_BUILD_TAG = re.compile(r"[A-Za-z0-9_.]+")
# The tags a plain `go test` on the workflow's ubuntu-latest runner satisfies;
# every other tag (another system, a custom tag like integration) is unset.
_RUNNER_TAGS = {"linux", "unix", "amd64", "gc", "cgo"}


def _steps() -> list[dict]:
    doc = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    return [s for job in doc["jobs"].values() for s in job.get("steps", [])]


def _go_test_commands(run: str) -> list[str]:
    """Each go test command in a run block, its backslash continuations joined
    and nothing after its last line."""
    commands, current = [], None
    for line in run.splitlines():
        if current is None and "go test" in line:
            current = line[line.index("go test") :]
        elif current is not None:
            current += " " + line.strip()
        if current is not None and not line.rstrip().endswith("\\"):
            commands.append(current.replace("\\", " "))
            current = None
    if current is not None:
        commands.append(current.replace("\\", " "))
    return commands


def _run_lists() -> list[tuple[str, pathlib.Path, list[str], list[pathlib.Path]]]:
    """(step name, module dir, test names, package dirs) for each go test -run.
    A go test with a -run this can't read fails, rather than going unchecked."""
    found = []
    for step in _steps():
        module = _REPO_ROOT / step.get("working-directory", ".")
        for cmd in _go_test_commands(step.get("run", "")):
            if "-run" not in cmd:
                continue
            names = _RUN_LIST.search(cmd)
            if names is None:
                raise AssertionError(f"{step.get('name', '?')}: write -run as '^(Name|Name)$' so its names can be checked: {cmd}")
            packages = [module / p for p in _PACKAGE.findall(cmd[names.end() :])]
            found.append((step.get("name", "?"), module, names.group("names").split("|"), packages))
    return found


def _operator_step() -> dict:
    for step in _steps():
        if step.get("name") == _OPERATOR_STEP:
            return step
    raise AssertionError(f"no step named {_OPERATOR_STEP!r}")


def _operator_lists() -> tuple[set[str], set[str]]:
    """(the list every row runs, the list only a row at or above the floor
    runs). The second is the go test inside the step's floor comparison."""
    run = _operator_step()["run"]
    gated_at = run.find("$GROW_FLOOR")
    if gated_at < 0:
        raise AssertionError(f"{_OPERATOR_STEP}: no comparison against $GROW_FLOOR")
    always, gated = set(), set()
    for cmd in _go_test_commands(run[:gated_at]):
        always |= set(_RUN_LIST.search(cmd).group("names").split("|"))
    for cmd in _go_test_commands(run[gated_at:]):
        gated |= set(_RUN_LIST.search(cmd).group("names").split("|"))
    return always, gated


def _version(v: str) -> tuple[int, int, int]:
    m = _VERSION.match(v)
    if m is None:
        raise AssertionError(f"{v!r} is not a version")
    return tuple(int(g) for g in m.groups())


def _workflow_floor() -> tuple[int, int, int]:
    return _version(str(_operator_step()["env"]["GROW_FLOOR"]))


def _matrix_versions() -> set[tuple[int, int, int]]:
    """The versions hack/nats-server-bin.sh --matrix lists: the pin and each
    A2A_NATS_HOP_IMAGES entry in images.json."""
    pin = _GO_PIN.search(_PIN_GO.read_text(encoding="utf-8"))
    if pin is None:
        raise AssertionError(f"no defaultA2ANATSImage with a version tag in {_PIN_GO.relative_to(_REPO_ROOT)}")
    versions = {_version(pin.group(1))}
    for image in json.loads(_IMAGES.read_text(encoding="utf-8"))["images"]:
        if image.get("override") == "A2A_NATS_HOP_IMAGES":
            versions.add(_version(image["tag"]))
    return versions


def _runs_on(version: tuple[int, int, int]) -> set[str]:
    always, gated = _operator_lists()
    return always | gated if version >= _workflow_floor() else always


def _name_builds_on_linux(filename: str) -> bool:
    """Whether a _test.go file's name keeps it in a linux/amd64 build: Go reads
    a trailing _GOOS, _GOARCH or _GOOS_GOARCH in the name as a constraint."""
    parts = filename.removesuffix("_test.go").split("_")
    tail = parts[1:][-2:]
    if len(tail) == 2 and tail[0] in _KNOWN_OS and tail[1] in _KNOWN_ARCH:
        return tail == ["linux", "amd64"]
    if tail and tail[-1] in _KNOWN_OS:
        return tail[-1] == "linux"
    if tail and tail[-1] in _KNOWN_ARCH:
        return tail[-1] == "amd64"
    return True


def _builds_on_linux(text: str) -> bool:
    """Whether a file's //go:build line, if any, holds on the workflow's runner
    under a plain go test: _RUNNER_TAGS and go1.N tags are set, nothing else.
    Only the header counts, the lines before the package clause."""
    clause = _PACKAGE_CLAUSE.search(text)
    m = _BUILD_LINE.search(text[: clause.start()] if clause else text)
    if m is None:
        return True

    def tag(t: re.Match) -> str:
        name = t.group(0)
        return "True" if name in _RUNNER_TAGS or name.startswith("go1.") else "False"

    expr = _BUILD_TAG.sub(tag, m.group("expr"))
    expr = expr.replace("&&", " and ").replace("||", " or ").replace("!", " not ")
    return bool(eval(expr, {"__builtins__": {}}))  # noqa: S307 -- only True/False/and/or/not/parens remain


def _defined(name: str, packages: list[pathlib.Path]) -> bool:
    decl = re.compile(rf"^func {re.escape(name)}\(t \*testing\.T\) {{", re.MULTILINE)
    for pkg in packages:
        for f in pkg.glob("*_test.go"):
            text = f.read_text(encoding="utf-8")
            if decl.search(text) and _name_builds_on_linux(f.name) and _builds_on_linux(text):
                return True
    return False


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

    def test_the_workflow_floor_is_the_operators(self):
        m = _GO_FLOOR.search(_FLOOR_GO.read_text(encoding="utf-8"))
        self.assertIsNotNone(m, f"no a2aBusGrowFloor in {_FLOOR_GO.relative_to(_REPO_ROOT)}")
        self.assertEqual(_workflow_floor(), tuple(int(g) for g in m.groups()))

    def test_the_operator_step_splits_its_list_at_the_floor(self):
        always, gated = _operator_lists()
        self.assertEqual(gated, _GROW_RESTORE_TESTS, "the floor-gated list holds exactly the restore-then-raise tests")
        self.assertFalse(always & _GROW_RESTORE_TESTS, "a restore-then-raise test runs on every row, below the floor too")
        self.assertIn(_GROW_FLOOR_TEST, always)

    def test_each_matrix_row_runs_its_own_list(self):
        floor = _workflow_floor()
        versions = _matrix_versions()
        self.assertTrue(any(v < floor for v in versions), "no row below the floor: the floor-gated list is never skipped")
        self.assertTrue(any(v >= floor for v in versions), "no row at or above the floor: the restore tests never run")
        for v in sorted(versions):
            names = _runs_on(v)
            with self.subTest(version=".".join(map(str, v))):
                self.assertIn(_GROW_FLOOR_TEST, names)
                if v < floor:
                    self.assertFalse(names & _GROW_RESTORE_TESTS, "a row below the floor runs a restore-then-raise test")
                else:
                    self.assertLessEqual(_GROW_RESTORE_TESTS, names, "a row at or above the floor misses a restore-then-raise test")
        self.assertFalse(_runs_on((2, 11, 17)) & _GROW_RESTORE_TESTS)
        self.assertLessEqual(_GROW_RESTORE_TESTS, _runs_on((2, 12, 15)))

    def test_a_missing_gated_name_is_caught(self):
        """The check reaches the floor-gated list: each of its names is
        found, and a made-up one is not."""
        packages = _run_lists()[0][3]
        _, gated = _operator_lists()
        for name in gated:
            self.assertTrue(_defined(name, packages), name)
            self.assertFalse(_defined(name + "Typo", packages))

    def test_a_file_built_off_linux_does_not_count(self):
        self.assertFalse(_builds_on_linux("//go:build !linux\n\npackage gateway\n"))
        self.assertFalse(_builds_on_linux("//go:build darwin || windows\n\npackage gateway\n"))
        self.assertTrue(_builds_on_linux("//go:build linux && amd64\n\npackage gateway\n"))
        self.assertFalse(_builds_on_linux("//go:build integration\n\npackage gateway\n"))
        self.assertTrue(_builds_on_linux("//go:build !windows && (linux || darwin)\n\npackage gateway\n"))
        self.assertTrue(_builds_on_linux("package gateway\n"))

    def test_a_file_named_for_another_system_does_not_count(self):
        self.assertFalse(_name_builds_on_linux("probe_darwin_test.go"))
        self.assertFalse(_name_builds_on_linux("probe_windows_amd64_test.go"))
        self.assertFalse(_name_builds_on_linux("probe_arm64_test.go"))
        self.assertTrue(_name_builds_on_linux("probe_linux_test.go"))
        self.assertTrue(_name_builds_on_linux("probe_linux_amd64_test.go"))
        self.assertTrue(_name_builds_on_linux("thread_cpu_other_test.go"))
        self.assertTrue(_name_builds_on_linux("people_restart_test.go"))
        # A bare GOOS name is not a constraint: Go reads the suffix only after an underscore.
        self.assertTrue(_name_builds_on_linux("windows_test.go"))

    def test_only_the_header_constrains_a_file(self):
        body = "package gateway\n\nconst probe = `\n//go:build !linux\n`\n"
        self.assertTrue(_builds_on_linux(body))
        self.assertFalse(_builds_on_linux("//go:build\t!linux\n\npackage gateway\n"))

    def test_a_command_ends_at_its_last_continued_line(self):
        run = "go test -run '^(TestA)$' \\\n  ./a/\necho ./b/\n"
        self.assertEqual([c.split()[-1] for c in _go_test_commands(run)], ["./a/"])


if __name__ == "__main__":
    unittest.main()
