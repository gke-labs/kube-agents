"""gosec scans every Go module in the check that tests it, and runs nowhere else.

The Go modules in this tree are k8s-operator/, k8s-api-proxy/, kube-proxy/, a2a/,
mocks/fleet/, hack/ghes-proxy/, hack/chart-release-size/ and examples/inference-replay/replay-proxy/. The scan runs as a step of each module's own test workflow,
under the gate its test step runs under (three filter in a step; ghes-proxy-test.yml,
kube-proxy-test.yml, mock-fleet-test.yml, chart-release-size-test.yml and replay-proxy-test.yml at the trigger), built from hack/gosec/go.mod's pin, the one gosec this
repository declares, so that go.mod and go.sum are inputs of every scan: a pin
bump runs it where its new findings would land. `make gosec` runs the same
scan over every module locally.

Why the step sits inside each module's check and not in a workflow of its own:
`main`'s required checks are the `main-merge-queue` ruleset on GitHub, not a
file here (docs/pull-request-workflow.md, "How a change merges"), and `Security
Scanning` is not in it. When its gosec job went red on a merge on 2026-11-10,
the merge queue merged anyway and every pull request rebased onto `main` carried
the red for four and a half hours (gke-labs/kube-agents#5228, #5345). Held here:
the step leaving a module's workflow, a gate or `continue-on-error` of its own
(a red that fails nothing), a pin input missing from the trigger, a second pin,
a Go module `make gosec` does not reach, an operator `-exclude=` list that
differs between the Makefile and the workflow that scans the operator, and a
gosec step in any other workflow, which is the shape that misled the reader of
#5228's checks. A pool copy of a module check is the one exception.
"""

import re
import unittest

import yaml

from tests._run_make import run_make
from tests.test_workflow_pins_and_fork_guards import REPO_ROOT, WORKFLOWS_DIR, _load, _workflow_files

#: The scanner, as a `run:` command or as the action upstream documents.
_GOSEC_MARKERS = ("github.com/securego/gosec", "securego/gosec@")
#: Workflows that copy a module check's job onto the self-hosted runner pool as a
#: check that is not required. A copy runs its hosted job's steps, the scan
#: among them, with no condition or `continue-on-error` of its own on the job
#: or the step (tests/test_go_tests_pool_copy.py holds that), so a red scan
#: there is red in the module check too, which is the one that blocks.
_POOL_COPY_WORKFLOWS = frozenset({"go-tests-pool.yml"})
#: The one tool-only module that pins gosec; every scan builds from it (`go -C <here>`).
_PIN_MODULE = "hack/gosec"
#: The operator module, which needs the short-symlink workaround and `-exclude=` list.
_OPERATOR_MODULE = "k8s-operator"
#: gosec's module path, as a `require` line in a go.mod names it.
_GOSEC_MODULE_PATH = "github.com/securego/gosec"
#: The files a pin bump changes, which must therefore trigger each scan.
_PIN_INPUTS = (f"{_PIN_MODULE}/go.mod", f"{_PIN_MODULE}/go.sum")
#: Go module -> (its test workflow, the step that runs its tests, where the
#: workflow gates: the `paths-filter` step's output key, or None when the
#: trigger's `paths:` lists gate it and the steps carry no `if:`). Every module
#: builds the scanner from `_PIN_MODULE` first and runs that binary inside its
#: own directory.
_MODULE_CHECKS = {
    "k8s-operator": ("k8s-operator-test.yml", "Run Tests", "operator"),
    "k8s-api-proxy": ("k8sapiproxy-test.yml", "Test", "k8sapiproxy"),
    "a2a": ("a2a-test.yml", "Run Tests", "a2a"),
    "hack/ghes-proxy": ("ghes-proxy-test.yml", "Test", None),
    "kube-proxy": ("kube-proxy-test.yml", "Test", None),
    "hack/chart-release-size": ("chart-release-size-test.yml", "Test", None),
    "mocks/fleet": ("mock-fleet-test.yml", "Test", None),
    "examples/inference-replay/replay-proxy": ("replay-proxy-test.yml", "Test", None),
}
#: How the operator step invokes the built scanner binary: a line of its script.
_OPERATOR_RUN = re.compile(r'^"\$RUNNER_TEMP/gosec" -exclude=', re.MULTILINE)
#: The operator's step runs gosec from a short symlink to the module, not the
#: checkout's own path: go/packages type-checks a file list over 16383 bytes in
#: separate chunks, and internal/controller's absolute paths on the runner's
#: long checkout path come to that (#10485). The link points at the module, and
#: the step runs from it.
_OPERATOR_LINK = re.compile(r'^ln -s "\$GITHUB_WORKSPACE/k8s-operator" "\$link"$', re.MULTILINE)
_OPERATOR_CD = re.compile(r'^cd "\$link"$', re.MULTILINE)
#: Its output goes through sed, so pipefail keeps gosec's exit status as the step's.
_OPERATOR_PIPEFAIL = re.compile(r"^set -o pipefail$", re.MULTILINE)
#: The glob that covers the pin inputs if listed as a directory glob.
_PIN_MODULE_GLOB = f"{_PIN_MODULE}/**"
_CONTINUE_ON_ERROR = "continue-on-error"
#: Directories a go.mod under them is not a module of this tree.
_FOREIGN_MODULE_DIRS = ("node_modules", ".claude", "testdata")
#: Modules that only pin a build tool and hold no code of their own, so there
#: is nothing for gosec to scan: hack/gosec pins gosec for every module's scan,
#: hack/licenses pins go-licenses for the image builds' and the release archives'
#: notices (hack/licenses/notices.sh), and deploy/github-token-minter pins the
#: modules the GitHub token minter image is built with (the source is upstream's,
#: from the Go module proxy).
_TOOL_PIN_MODULES = (_PIN_MODULE, "hack/licenses", "deploy/github-token-minter")
_MAKEFILE = REPO_ROOT / "Makefile"
#: The Makefile lines the gosec target's module list is read from.
_MAKE_TARGET = "gosec:"
_MAKE_MODULES_LINE = re.compile(r'^modules="([^"]*)"', re.MULTILINE)
_MAKE_PIN_MODULE = re.compile(r"^GOSEC_PIN_MODULE\s*:=\s*(\S+)\s*$", re.MULTILINE)
_MAKE_OPERATOR_MODULE = re.compile(r"^GOSEC_OPERATOR_MODULE\s*:=\s*(\S+)\s*$", re.MULTILINE)
_MAKE_OPERATOR_EXCLUDE = re.compile(r"^GOSEC_OPERATOR_EXCLUDE\s*:=\s*(\S+)\s*$", re.MULTILINE)
#: A gosec invocation's exclusion list, wherever a workflow runs one.
_EXCLUDE_FLAG = re.compile(r"-exclude=(\S+)")


def _steps(doc: dict) -> list[dict]:
    jobs = (doc or {}).get("jobs") or {}
    return [step for job in jobs.values() for step in ((job or {}).get("steps") or [])]


def _is_gosec(step: dict) -> bool:
    text = f"{step.get('run', '')} {step.get('uses', '')}"
    return any(marker in text for marker in _GOSEC_MARKERS)


def _trigger_paths(doc: dict) -> dict[str, list[str]]:
    on = doc.get("on") or doc.get(True) or {}
    out = {}
    for event, spec in (on or {}).items():
        if isinstance(spec, dict) and isinstance(spec.get("paths"), list):
            out[event] = spec["paths"]
    return out


def _filter_paths(steps: list[dict], key: str) -> list[str]:
    for step in steps:
        if "paths-filter" in str(step.get("uses", "")):
            filters = yaml.safe_load((step.get("with") or {}).get("filters") or "") or {}
            return filters.get(key) or []
    return []


def _go_modules() -> set[str]:
    found = set()
    for path in REPO_ROOT.rglob("go.mod"):
        rel = path.relative_to(REPO_ROOT).parent
        if any(part in _FOREIGN_MODULE_DIRS for part in rel.parts) or rel.as_posix() in _TOOL_PIN_MODULES:
            continue
        found.add(rel.as_posix())
    return found


class GosecInModuleChecksTest(unittest.TestCase):
    def test_each_module_runs_gosec_under_its_tests_gate(self) -> None:
        for module, (name, test_step, _key) in _MODULE_CHECKS.items():
            with self.subTest(module=module, workflow=name):
                _text, doc = _load(WORKFLOWS_DIR / name)
                steps = _steps(doc)
                gosec = [s for s in steps if _is_gosec(s)]
                self.assertEqual(1, len(gosec), f"{name}: expected one gosec step, found {len(gosec)}")
                tests = [s for s in steps if s.get("name") == test_step]
                self.assertEqual(1, len(tests), f"{name}: expected one step named {test_step!r}")
                self.assertEqual(
                    tests[0].get("if"),
                    gosec[0].get("if"),
                    f"{name}: the gosec step's `if:` differs from the {test_step!r} step's",
                )
                self.assertNotIn(
                    _CONTINUE_ON_ERROR,
                    gosec[0],
                    f"{name}: a gosec step with {_CONTINUE_ON_ERROR} is a red that fails nothing",
                )
                run = str(gosec[0].get("run", ""))
                self.assertRegex(
                    run,
                    rf"go -C (\.\./)*{re.escape(_PIN_MODULE)} build ",
                    f"{name}: the scanner is not built from {_PIN_MODULE}/go.mod's pin",
                )
                if module == _OPERATOR_MODULE:
                    self.assertRegex(run, _OPERATOR_RUN, f"{name}: the operator step does not invoke the built gosec binary with -exclude=")
                    self.assertRegex(run, _OPERATOR_LINK, f"{name}: the operator step does not link {_OPERATOR_MODULE}/ to a short path (#10485)")
                    self.assertRegex(run, _OPERATOR_CD, f"{name}: the operator step does not run from its short link to {_OPERATOR_MODULE}/")
                    self.assertRegex(run, _OPERATOR_PIPEFAIL, f"{name}: the operator step pipes gosec without pipefail, so its exit status is lost")

    def test_a_pin_bump_runs_each_scan(self) -> None:
        for module, (name, _test_step, key) in _MODULE_CHECKS.items():
            with self.subTest(module=module, workflow=name):
                _text, doc = _load(WORKFLOWS_DIR / name)
                lists = dict(_trigger_paths(doc))
                self.assertTrue(lists, f"{name}: no trigger carries a `paths:` list")
                if key is not None:
                    lists["paths-filter"] = _filter_paths(_steps(doc), key)
                for where, paths in lists.items():
                    for pin_input in _PIN_INPUTS:
                        self.assertTrue(
                            pin_input in paths or _PIN_MODULE_GLOB in paths,
                            f"{name}: {where} lists neither {pin_input} nor {_PIN_MODULE_GLOB}; a gosec "
                            "bump there would not run this scan, and the next pull request would "
                            "inherit its findings",
                        )

    def test_gosec_runs_in_no_other_workflow(self) -> None:
        module_workflows = {name for name, _step, _key in _MODULE_CHECKS.values()}
        for path in _workflow_files(WORKFLOWS_DIR):
            if path.name in module_workflows or path.name in _POOL_COPY_WORKFLOWS:
                continue
            with self.subTest(workflow=path.name):
                _text, doc = _load(path)
                self.assertEqual(
                    [],
                    [s.get("name") for s in _steps(doc) if _is_gosec(s)],
                    f"{path.name}: runs gosec outside the module checks, where a red may block no merge",
                )

    def test_every_go_module_has_a_row(self) -> None:
        self.assertEqual(_go_modules(), set(_MODULE_CHECKS), "a Go module in the tree has no scanning workflow listed here")

    def test_make_gosec_reaches_every_go_module(self) -> None:
        text = _MAKEFILE.read_text(encoding="utf-8")
        self.assertIn(_MAKE_TARGET, text, "Makefile: no gosec target")
        pin = _MAKE_PIN_MODULE.search(text)
        self.assertIsNotNone(pin, "Makefile: GOSEC_PIN_MODULE is not declared")
        operator = _MAKE_OPERATOR_MODULE.search(text)
        self.assertIsNotNone(operator, "Makefile: GOSEC_OPERATOR_MODULE is not declared")
        self.assertEqual(_PIN_MODULE, pin.group(1))
        self.assertEqual(_OPERATOR_MODULE, operator.group(1))
        gosec_dry = run_make(["--no-print-directory", "-n", "gosec"], timeout=30)
        self.assertEqual(0, gosec_dry.returncode, gosec_dry.stderr)
        unexcluded = _MAKE_MODULES_LINE.search(gosec_dry.stdout)
        self.assertIsNotNone(unexcluded, "Makefile: `make -n gosec` did not expand GOSEC_UNEXCLUDED_MODULES")
        self.assertEqual(
            _go_modules(),
            set(unexcluded.group(1).split()) | {operator.group(1)},
            "Makefile: `make gosec` and the Go modules in the tree differ",
        )
        self.assertIn(f'echo "==> gosec ({_OPERATOR_MODULE})"', gosec_dry.stdout)
        self.assertIn("for m in $modules; do", gosec_dry.stdout)
        verify_dry = run_make(["--no-print-directory", "-n", "verify"], timeout=30)
        self.assertEqual(0, verify_dry.returncode, verify_dry.stderr)
        self.assertIn(f'modules="{unexcluded.group(1)}"', verify_dry.stdout)
        self.assertIn(f"for m in {_OPERATOR_MODULE} $modules; do", verify_dry.stdout)
        self.assertIn("go build -o /dev/null ./...", verify_dry.stdout)
        self.assertIn(
            _GOSEC_MODULE_PATH,
            (REPO_ROOT / _PIN_MODULE / "go.mod").read_text(encoding="utf-8"),
            f"{_PIN_MODULE}/go.mod does not pin gosec",
        )
        for module in _go_modules():
            with self.subTest(module=module):
                self.assertNotIn(
                    _GOSEC_MODULE_PATH,
                    (REPO_ROOT / module / "go.mod").read_text(encoding="utf-8"),
                    f"{module}/go.mod pins gosec too; {_PIN_MODULE}/go.mod is the one pin every scan builds from",
                )

    def test_make_gosec_excludes_what_the_operator_scan_excludes(self) -> None:
        text = _MAKEFILE.read_text(encoding="utf-8")
        make_exclude = _MAKE_OPERATOR_EXCLUDE.search(text)
        self.assertIsNotNone(make_exclude, "Makefile: GOSEC_OPERATOR_EXCLUDE is not declared")
        excludes = {}
        for path in _workflow_files(WORKFLOWS_DIR):
            _text, doc = _load(path)
            for step in _steps(doc):
                if _is_gosec(step):
                    for found in _EXCLUDE_FLAG.findall(str(step.get("run", ""))):
                        excludes[f"{path.name}: {step.get('name')}"] = found
        self.assertTrue(excludes, "no workflow runs gosec with an -exclude= list; the Makefile's has nothing to match")
        for where, found in excludes.items():
            with self.subTest(step=where):
                self.assertEqual(
                    make_exclude.group(1),
                    found,
                    f"{where}: -exclude={found} differs from the Makefile's GOSEC_OPERATOR_EXCLUDE; "
                    "`make gosec` would pass or fail differently from the check it stands in for",
                )


if __name__ == "__main__":
    unittest.main()
