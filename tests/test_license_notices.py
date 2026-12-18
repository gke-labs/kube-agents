"""The license notices the images ship stay on one go-licenses, one allowlist and one LICENSE.

Images built from the repository root run hack/licenses/notices.sh, which
builds go-licenses from hack/licenses/go.mod and reads
hack/licenses/allowed-licenses.txt. Images built from a module root cannot
reach that directory, so each installs go-licenses at `ARG GO_LICENSES_VERSION`
in its own build stage, checks its binaries against `ARG GO_LICENSES_ALLOWED`,
and copies its module's LICENSE into the image. Held here: every such ARG
default is what hack/licenses holds, each of those images still runs the step
(found by glob, so a new one is covered), installs go-licenses only through the
ARG, and each module's LICENSE is the root LICENSE byte for byte.

The release archives (scripts/release/build_release_binaries.sh) run
notices.sh too, for platforms other than linux and with a README of their own.
NoticesScriptTest runs the script with a mock go-licenses and holds what an
image build gets from it unchanged, and that the script saves each license and
notice file beside a license file that go-licenses saved. The images built from
a module root run go-licenses alone, so they have the one license file and the
NOTICE that go-licenses saves.
"""
import pathlib
import re
import subprocess
import tempfile
import unittest

from tests.testing.common import create_minimal_tools_bin, get_isolated_test_env
from tests.testing.release import (
    GO_LICENSES_PACKAGE,
    MOCK_DEPENDENCY_LICENSE_FILES,
    MOCK_DEPENDENCY_MODULE,
    MOCK_DEPENDENCY_OTHER_FILES,
    MOCK_DEPENDENCY_SOURCE,
    MOCK_GO_LICENSES_LOG,
    MOCK_GO_LIST_ENV,
    MOCK_LIBRARY_ENV,
    MOCK_NESTED_LICENSE_TEXT,
    MOCK_NESTED_MODULE,
    MOCK_NESTED_PATENTS_TEXT,
    MOCK_SOURCE_LICENSE_ENV,
    create_mock_go_binary,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_TOOL_DIR = REPO_ROOT / "hack" / "licenses"
_PIN = re.compile(r"^\s*github\.com/google/go-licenses/v2\s+(v\S+)", re.MULTILINE)
# The lowest version of each module the go-licenses binary may link: govulncheck
# reported GO-2026-5970 (golang.org/x/text, reachable) and module-level
# vulnerabilities in golang.org/x/net and golang.org/x/mod below these. A later
# dependency update may raise a requirement and must not lower one.
_VULNERABILITY_FLOORS = {
    "golang.org/x/mod": (0, 43, 0),
    "golang.org/x/net": (0, 64, 0),
    "golang.org/x/text": (0, 44, 0),
}
_REQUIREMENT = re.compile(r"^\s*(\S+)\s+v(\d+)\.(\d+)\.(\d+)(?:\s|$)", re.MULTILINE)
_ARG_VERSION = re.compile(r"^ARG GO_LICENSES_VERSION=(\S+)\s*$", re.MULTILINE)
_ARG_ALLOWED = re.compile(r"^ARG GO_LICENSES_ALLOWED=(\S+)\s*$", re.MULTILINE)
_INSTALL = "go install github.com/google/go-licenses/v2@${GO_LICENSES_VERSION}"
_ANY_INSTALL = re.compile(r"github\.com/google/go-licenses/v2@\S+")
def _package(target: str) -> str:
    """A `go build` target as a package path: `cmd/main.go` (the operator's) is `./cmd`."""
    if target.endswith(".go"):
        target = target.rsplit("/", 1)[0]
    return target if target.startswith("./") else "./" + target


#: The package a `go build` line compiles, and the packages go-licenses checks
#: and saves, so the three lists can be compared.
_BUILT = re.compile(r"go build\b[^\n]*?\s(\.?/?cmd/[^\s;]+)")
_CHECKED = re.compile(r"go-licenses check((?:\s+\./cmd(?:/\S+)?)+)")
_SAVED = re.compile(r"go-licenses save((?:\s+\./cmd(?:/\S+)?)+)")
#: The docs page each image's licenses README points at for its OS packages.
_SOURCE_PAGE = "https://gke-labs.github.io/kube-agents/reference/third-party-software/"
_LICENSES_COPY = re.compile(r"COPY --from=\w+ /out/licenses/ /usr/share/licenses/kube-agents/")
#: A Go build stage, with or without FROM's flags (`--platform=$BUILDPLATFORM`).
_GO_BUILDER = re.compile(r"^FROM\s+(?:--\S+\s+)*\$\{GOLANG_IMAGE\}", re.MULTILINE)
#: The images built from a2a/ today, each of which the glob must find.
_KNOWN_A2A_IMAGES = ("authcallout", "dispatcher", "gateway", "hermes-bridge", "teams-inbound", "tools", "verifier", "web-console")
#: Built from the repository root, so it runs hack/licenses/notices.sh instead.
_ROOT_CONTEXT = ("a2a/Dockerfile.worker",)
#: Copies of the root LICENSE that a build context without the root needs.
_LICENSE_COPIES = ("a2a/LICENSE", "k8s-operator/LICENSE")
#: Images built from a module root outside a2a/, which the glob doesn't reach.
_OTHER_MODULE_CONTEXT = ("k8s-operator/Dockerfile",)
#: The agent and credential-proxy images: each stage that takes a binary from a
#: Go build stage of this file takes that stage's notices to this directory too.
_AGENT_DOCKERFILE = "deploy/docker/Dockerfile"
_AGENT_GO_BUILDERS = {"watcher-builder": "k8s-operator", "a2a-builder": "a2a"}
#: For each shipped stage and builder: the notices directory of the builder that
#: the stage takes, and the packages that directory is collected for. They are
#: the binaries the stage takes from the builder, so the README beside the
#: notices names what the image has.
_AGENT_SHIPPED_STAGES = {
    "agent-base": {
        "watcher-builder": ("/workspace/licenses", ("./cmd/k8s-event-watcher", "./cmd/drift-detector")),
        "a2a-builder": ("/workspace/licenses", ("./cmd/a2a", "./cmd/curator")),
    },
    "proxy-tools": {
        "watcher-builder": ("/workspace/licenses", ("./cmd/k8s-event-watcher", "./cmd/drift-detector")),
        "a2a-builder": ("/workspace/licenses-a2a", ("./cmd/a2a",)),
    },
}
_BINARY_COPY = re.compile(r"(?m)^COPY --from=(\S+) --chmod=0755 ((?:/workspace/\S+ )+)\S+$")
_STAGE = re.compile(r"^FROM\s+.*\s+AS\s+(\S+)\s*$", re.MULTILINE)


#: What notices.sh exits with on a call it cannot read.
_USAGE_EXIT = 2
_OS_PACKAGES_LINE = "Operating system packages"
#: What notices.sh exits with when it cannot save the notices.
_FAILURE_EXIT = 1
#: The name go-licenses gives a library whose one package is below the license file.
_PACKAGE_LIBRARY = f"{MOCK_DEPENDENCY_MODULE}/internal/pkg"
#: A library name that starts like the mock module's path and is not under it.
_OTHER_MODULE_LIBRARY = f"{MOCK_DEPENDENCY_MODULE}-two"
#: A library name that a package path of the mock module starts with, and is not under.
_PART_OF_A_PATH_LIBRARY = f"{MOCK_DEPENDENCY_MODULE}/nest"
#: A library whose saved directory has the name of a license file of the module.
_LIBRARY_NAMED_AS_A_FILE = f"{MOCK_DEPENDENCY_MODULE}/AUTHORS"


def _module_context_dockerfiles() -> list[str]:
    """Every a2a/ image with a Go build stage, but the one built from the repository root, and the operator."""
    found = []
    for path in sorted((REPO_ROOT / "a2a").glob("Dockerfile.*")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in _ROOT_CONTEXT or not path.is_file() or not _GO_BUILDER.search(path.read_text()):
            continue
        found.append(rel)
    return found + list(_OTHER_MODULE_CONTEXT)


def _pinned_version() -> str:
    match = _PIN.search((_TOOL_DIR / "go.mod").read_text())
    if not match:
        raise AssertionError("hack/licenses/go.mod pins no github.com/google/go-licenses/v2")
    return match.group(1)


def _required_versions(go_mod: str) -> dict[str, tuple[int, ...]]:
    return {name: tuple(int(part) for part in parts) for name, *parts in _REQUIREMENT.findall(go_mod)}


def _allowed() -> str:
    lines = (_TOOL_DIR / "allowed-licenses.txt").read_text().splitlines()
    return ",".join(line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#"))


class LicenseNoticesTest(unittest.TestCase):
    def test_the_glob_finds_the_images_built_from_a2a(self):
        found = _module_context_dockerfiles()
        for name in _KNOWN_A2A_IMAGES:
            self.assertIn(f"a2a/Dockerfile.{name}", found)
        self.assertNotIn("a2a/Dockerfile.persona-cluster", found)

    def test_each_image_built_from_a_module_root_ships_checked_notices(self):
        pinned, allowed = _pinned_version(), _allowed()
        for rel in _module_context_dockerfiles():
            with self.subTest(dockerfile=rel):
                text = (REPO_ROOT / rel).read_text()
                self.assertEqual(_ARG_VERSION.findall(text), [pinned], "ARG GO_LICENSES_VERSION is not hack/licenses/go.mod's version")
                self.assertEqual(_ARG_ALLOWED.findall(text), [allowed], "ARG GO_LICENSES_ALLOWED is not hack/licenses/allowed-licenses.txt")
                self.assertIn(_INSTALL, text)
                self.assertEqual(
                    _ANY_INSTALL.findall(text),
                    ["github.com/google/go-licenses/v2@${GO_LICENSES_VERSION}"],
                    "go-licenses installed other than through ARG GO_LICENSES_VERSION",
                )
                self.assertIn("go-licenses check", text)
                self.assertIn('--allowed_licenses="$GO_LICENSES_ALLOWED"', text)
                self.assertIn("go-licenses save", text)
                self.assertRegex(text, _LICENSES_COPY)
                self.assertRegex(text, r'"[^"\n]*' + re.escape(_SOURCE_PAGE) + r'"', "the image's README lines don't point at the third-party software page")
                built = {_package(target) for target in _BUILT.findall(text)}
                self.assertTrue(built, "no ./cmd/... package in a go build line")
                for name, pattern in (("check", _CHECKED), ("save", _SAVED)):
                    named = {pkg for match in pattern.findall(text) for pkg in match.split()}
                    self.assertEqual(named, built, f"go-licenses {name} names other packages than the image builds")

    def test_each_stage_that_ships_a_binary_of_a_builder_ships_its_notices(self):
        text = (REPO_ROOT / _AGENT_DOCKERFILE).read_text()
        bounds = [(match.group(1), match.end()) for match in _STAGE.finditer(text)]
        stages = {name: text[start : bounds[index + 1][1] if index + 1 < len(bounds) else len(text)] for index, (name, start) in enumerate(bounds)}
        for stage, builders in _AGENT_SHIPPED_STAGES.items():
            for builder, (source, packages) in builders.items():
                with self.subTest(stage=stage, builder=builder):
                    body = stages[stage]
                    binaries = {
                        pathlib.PurePosixPath(path).name
                        for match in _BINARY_COPY.finditer(body)
                        if match.group(1) == builder
                        for path in match.group(2).split()
                    }
                    self.assertEqual(binaries, {pathlib.PurePosixPath(package).name for package in packages}, "the notices are not for the binaries the stage takes")
                    notices = f"COPY --from={builder} {source}/ /usr/share/licenses/kube-agents/{_AGENT_GO_BUILDERS[builder]}/\n"
                    self.assertEqual(body.count(notices), 1, f"{stage} ships a binary of {builder} without its license notices")
                    self.assertEqual(body.count(f"COPY --from={builder} /workspace/licenses"), 1, f"{stage} takes a second set of notices from {builder}")
                    save = f"/licenses/notices.sh save . {source} {' '.join(packages)}"
                    self.assertRegex(stages[builder], rf"{re.escape(save)}(?: && \\)?\n", f"{builder} does not collect {source} for these binaries")

    def test_the_shared_script_points_at_the_source_page(self):
        text = (_TOOL_DIR / "notices.sh").read_text()
        self.assertIn(_SOURCE_PAGE, text)
        self.assertIn("$SOURCE_PAGE", text)

    def test_the_tool_module_stays_at_or_above_the_fixed_versions(self):
        required = _required_versions((_TOOL_DIR / "go.mod").read_text())
        for module, floor in _VULNERABILITY_FLOORS.items():
            with self.subTest(module=module):
                self.assertIn(module, required, f"hack/licenses/go.mod does not require {module}")
                self.assertGreaterEqual(required[module], floor, f"{module} is below the version that has the fix")

    def test_license_copies_match_the_root_license(self):
        root = (REPO_ROOT / "LICENSE").read_bytes()
        for rel in _LICENSE_COPIES:
            with self.subTest(copy=rel):
                self.assertEqual((REPO_ROOT / rel).read_bytes(), root, f"{rel} differs from the root LICENSE")



_RELEASE_BUILD = REPO_ROOT / "scripts" / "release" / "build_release_binaries.sh"
_LICENSE_CHECK = REPO_ROOT / ".github" / "workflows" / "license-check.yml"
_RELEASE_SPEC = re.compile(r'^\s*"[\w-]+\|([\w/-]+)\|(\./cmd/[\w-]+)\|[^"]*\|([^"|]*)"\s*$', re.MULTILINE)
# The step up to the end of its loops: the targets, the two architectures the
# release archives darwin for, the check itself, and the status it sets.
_DARWIN_TARGETS = re.compile(
    r"GOOS: darwin\n\s+run: \|\n\s+status=0\n\s+for target in ((?:\"[^\"]+\"\s*)+); do\n"
    r"(?:(?!\n\s+done\n\s+done\n).)*?"
    r"\n\s+for arch in ([\w ]+); do\n"
    r"(?:(?!\n\s+done\n).)*?"
    r"\n\s+if ! GOARCH=\"\$arch\" hack/licenses/notices\.sh check \"\$mod\" \"\$package\"; then\n"
    r"(?:(?!\n\s+fi\n).)*?"
    r"\n\s+status=1\n\s+fi\n"
    r"(?:(?!\n\s+done\n).)*?"
    r"\n\s+done\n\s+done\n\s+exit \$status\n",
    re.DOTALL,
)
# One entry of RELEASE_BINARY_SPECS, whatever its fields hold.
_RELEASE_SPEC_BLOCK = re.compile(r"^readonly RELEASE_BINARY_SPECS=\(\n(.*?)^\)", re.MULTILINE | re.DOTALL)
_RELEASE_SPEC_ENTRY = re.compile(r'^\s*"', re.MULTILINE)
_DARWIN = "darwin/"


class DarwinLicenseGateTest(unittest.TestCase):
    """The pull-request gate checks, for darwin, each binary the release archives for darwin."""

    def test_the_gate_checks_each_binary_archived_for_darwin(self) -> None:
        build = _RELEASE_BUILD.read_text()
        specs = _RELEASE_SPEC.findall(build)
        block = _RELEASE_SPEC_BLOCK.search(build)
        self.assertIsNotNone(block, "build_release_binaries.sh has no RELEASE_BINARY_SPECS block")
        # A spec the reader does not match would leave the gate without its binary.
        self.assertEqual(len(_RELEASE_SPEC_ENTRY.findall(block.group(1))), len(specs), "a spec is in a form this test does not read")
        archived = {f"{module} {package}" for module, package, platforms in specs if _DARWIN in platforms}
        self.assertTrue(archived, "no release binary is archived for darwin; the spec format changed")
        architectures = {
            platform.removeprefix(_DARWIN)
            for _, _, platforms in specs
            for platform in platforms.split()
            if platform.startswith(_DARWIN)
        }
        targets = _DARWIN_TARGETS.search(_LICENSE_CHECK.read_text())
        self.assertIsNotNone(targets, "license-check.yml has no darwin step in the form this test reads")
        self.assertEqual(archived, set(re.findall(r'"([^"]+)"', targets.group(1))))
        self.assertEqual(architectures, set(targets.group(2).split()))

    def test_a_change_to_the_release_build_runs_the_gate(self) -> None:
        self.assertEqual(2, _LICENSE_CHECK.read_text().count('- "scripts/release/build_release_binaries.sh"'))


class NoticesScriptTest(unittest.TestCase):
    """hack/licenses/notices.sh, run with the mock go-licenses the mock go builds."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = pathlib.Path(temp.name)
        self.bin_dir = create_minimal_tools_bin(self.base)
        create_mock_go_binary(self.bin_dir)
        self.module = self.base / "module"
        self.module.mkdir()
        self.out = self.base / "out"

    def _save(self, env=None):
        return subprocess.run(
            ["sh", str(_TOOL_DIR / "notices.sh"), "save", str(self.module), str(self.out), "./cmd/example"],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(
                overrides={"PATH": str(self.bin_dir), "GO_LICENSES_BIN": str(self.bin_dir / "mock-go-licenses"), **(env or {})},
                absent=("GOOS", "GOARCH", "NOTICES_FOR", "LICENSE_FILE"),
            ),
            cwd=self.base,
        )

    def _calls(self):
        return (self.bin_dir / MOCK_GO_LICENSES_LOG).read_text().splitlines()

    def test_a_cdpath_and_a_relative_out_dir_save_the_same_notices(self):
        """With CDPATH set, cd prints the directory it reached; a relative out-dir is found through it. That
        output must not become part of the out-dir the script writes to."""
        proc = subprocess.run(
            ["sh", str(_TOOL_DIR / "notices.sh"), "save", str(self.module), "out", "./cmd/example"],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(
                overrides={"PATH": str(self.bin_dir), "GO_LICENSES_BIN": str(self.bin_dir / "mock-go-licenses"), "CDPATH": "."},
                absent=("GOOS", "GOARCH", "NOTICES_FOR", "LICENSE_FILE"),
            ),
            cwd=self.base,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.out / "README").is_file())
        self.assertTrue((self.out / "third_party" / MOCK_DEPENDENCY_MODULE / "LICENSE").is_file())

    def test_an_image_build_gets_linux_and_the_operating_system_packages_line(self):
        proc = self._save()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self._calls()
        self.assertEqual(len(calls), 2, calls)
        for line in calls:
            self.assertTrue(line.startswith("GOOS=linux GOARCH= CGO_ENABLED=0 "), line)
        readme = (self.out / "README").read_text()
        self.assertIn("software in this image built from", readme)
        self.assertIn(f"{_OS_PACKAGES_LINE}, their licenses and their source: {_SOURCE_PAGE}", readme)
        self.assertEqual((self.out / "LICENSE").read_bytes(), (REPO_ROOT / "LICENSE").read_bytes())
        self.assertTrue((self.out / "third_party" / MOCK_DEPENDENCY_MODULE / "LICENSE").is_file())

    def test_a_named_platform_is_the_one_checked_and_saved(self):
        proc = self._save(env={"GOOS": "darwin", "GOARCH": "arm64"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self._calls()
        self.assertEqual(len(calls), 2, calls)
        for line in calls:
            self.assertTrue(line.startswith("GOOS=darwin GOARCH=arm64 CGO_ENABLED=0 "), line)
        self.assertEqual(
            (self.out / "third_party" / MOCK_DEPENDENCY_MODULE / "LICENSE").read_text(),
            "license of a darwin/arm64 dependency\n",
        )

    def test_the_tool_is_built_for_the_host_whatever_platform_is_named(self):
        proc = self._save(env={"GOOS": "darwin", "GOARCH": "arm64", "GO_LICENSES_BIN": ""})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        builds = [line for line in (self.bin_dir / "go.log").read_text().splitlines() if GO_LICENSES_PACKAGE in line]
        self.assertEqual(len(builds), 1, builds)
        self.assertTrue(builds[0].startswith("GOOS= GOARCH= "), builds[0])
        for line in self._calls():
            self.assertTrue(line.startswith("GOOS=darwin GOARCH=arm64 CGO_ENABLED=0 "), line)

    def test_an_archive_readme_names_no_operating_system_packages(self):
        proc = self._save(env={"NOTICES_FOR": "archive"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        readme = (self.out / "README").read_text()
        self.assertIn("software in this archive built from", readme)
        self.assertIn("compiled into example\n", readme)
        self.assertNotIn(_OS_PACKAGES_LINE, readme)
        self.assertNotIn(_SOURCE_PAGE, readme)

    def test_an_unknown_notices_for_is_refused_before_anything_is_written(self):
        proc = self._save(env={"NOTICES_FOR": "tarball"})
        self.assertEqual(proc.returncode, _USAGE_EXIT, proc.stderr)
        self.assertIn("NOTICES_FOR is 'tarball'", proc.stderr)
        self.assertFalse(self.out.exists())
        self.assertFalse((self.bin_dir / MOCK_GO_LICENSES_LOG).exists())

    def _saved(self, library=MOCK_DEPENDENCY_MODULE):
        directory = self.out / "third_party" / library
        return {path.name: path.read_text() for path in directory.iterdir() if path.is_file()}

    def test_each_license_and_notice_file_beside_a_saved_license_is_saved(self):
        proc = self._save()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._saved(), {"LICENSE": "license of a linux/ dependency\n", **MOCK_DEPENDENCY_LICENSE_FILES})
        self.assertIn("LICENSE.libyaml", self._saved())

    def test_a_file_that_is_code_or_data_or_has_another_name_is_not_saved(self):
        source = self.bin_dir / MOCK_DEPENDENCY_SOURCE
        (source / "licenses").mkdir()
        (source / "licenses" / "LICENSE-other").write_text("in a directory\n")
        proc = self._save()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name in (*MOCK_DEPENDENCY_OTHER_FILES, "licenses"):
            with self.subTest(name=name):
                self.assertTrue((source / name).exists(), "the mock module's source does not have it")
                self.assertFalse((self.out / "third_party" / MOCK_DEPENDENCY_MODULE / name).exists())

    def test_a_license_name_in_lower_case_is_saved(self):
        (self.bin_dir / MOCK_DEPENDENCY_SOURCE / "license-mit.txt").write_text("lower case\n")
        proc = self._save()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._saved()["license-mit.txt"], "lower case\n")

    def test_a_license_saved_for_a_package_gets_the_files_of_the_directory_it_came_from(self):
        proc = self._save(env={MOCK_LIBRARY_ENV: _PACKAGE_LIBRARY})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._saved(_PACKAGE_LIBRARY), {"LICENSE": "license of a linux/ dependency\n", **MOCK_DEPENDENCY_LICENSE_FILES})

    def test_a_license_file_of_the_package_directory_is_saved_and_not_the_one_above(self):
        package = self.bin_dir / MOCK_DEPENDENCY_SOURCE / "internal" / "pkg"
        package.mkdir(parents=True)
        (package / "LICENSE").write_text("license of a linux/ dependency\n")
        (package / "PATENTS").write_text("of the package\n")
        proc = self._save(env={MOCK_LIBRARY_ENV: _PACKAGE_LIBRARY})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._saved(_PACKAGE_LIBRARY), {"LICENSE": "license of a linux/ dependency\n", "PATENTS": "of the package\n"})

    def test_a_license_of_a_nested_module_gets_the_files_of_that_module(self):
        # A package of the mock module is under the nested module's path too:
        # its directory holds another LICENSE, so it is not where the file came from.
        proc = self._save(env={MOCK_LIBRARY_ENV: f"{MOCK_DEPENDENCY_MODULE} {MOCK_NESTED_MODULE}"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._saved(MOCK_NESTED_MODULE), {"LICENSE": MOCK_NESTED_LICENSE_TEXT, "PATENTS": MOCK_NESTED_PATENTS_TEXT})
        self.assertEqual(self._saved(), {"LICENSE": "license of a linux/ dependency\n", **MOCK_DEPENDENCY_LICENSE_FILES})

    def test_an_error_of_grep_in_the_name_filter_stops_the_save(self):
        real = (self.bin_dir / "grep").resolve()
        # The two calls of the name filter have -i; the second has -v too.
        for label, pattern in (("names", '*" -v "*) ;; *" -i "*) exit 2 ;;'), ("extensions", '*" -v -i "*) exit 2 ;;')):
            with self.subTest(grep=label):
                (self.bin_dir / "grep").unlink()
                (self.bin_dir / "grep").write_text(f'#!/bin/sh\ncase " $* " in {pattern} esac\nexec "{real}" "$@"\n')
                (self.bin_dir / "grep").chmod(0o755)
                self.out = self.base / label
                proc = self._save()
                self.assertEqual(proc.returncode, _FAILURE_EXIT, proc.stderr)
                self.assertTrue((self.out / "third_party" / MOCK_DEPENDENCY_MODULE / "LICENSE").is_file(), "the failure is before the name filter")
                self.assertFalse((self.out / "README").exists())

    def test_two_runs_save_the_same_files(self):
        self.assertEqual(self._save().returncode, 0)
        first = sorted((path.relative_to(self.out).as_posix(), path.read_bytes()) for path in self.out.rglob("*") if path.is_file())
        self.out = self.base / "again"
        self.assertEqual(self._save().returncode, 0)
        again = sorted((path.relative_to(self.out).as_posix(), path.read_bytes()) for path in self.out.rglob("*") if path.is_file())
        self.assertEqual(first, again)

    def test_a_binary_without_a_dependency_gets_the_notices_of_go_and_the_readme(self):
        # A blank value: the mock go-licenses saves no library and makes no directory.
        proc = self._save(env={MOCK_LIBRARY_ENV: " "})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(path.name for path in (self.out / "third_party").iterdir()), ["go"])
        self.assertTrue((self.out / "README").is_file())

    def _assert_not_saved(self, proc, message):
        self.assertEqual(proc.returncode, _FAILURE_EXIT, proc.stderr)
        self.assertIn(message, proc.stderr)
        # The README is written last: a tree without it is not a complete set.
        self.assertFalse((self.out / "README").exists())

    def test_a_saved_license_of_no_module_of_the_build_fails(self):
        for library in ("example.org/other", _OTHER_MODULE_LIBRARY, _PART_OF_A_PATH_LIBRARY):
            with self.subTest(library=library):
                self.out = self.base / library.replace("/", "-")
                proc = self._save(env={MOCK_LIBRARY_ENV: library})
                self._assert_not_saved(proc, f"no package of the build has the directory of {library} in its module")

    def test_a_directory_outside_the_module_of_the_package_is_not_the_source(self):
        # The one package under the library's name is the root of a module in
        # elsewhere/b. The directory above it holds the saved LICENSE and is no
        # part of that module.
        library = "example.org/outer"
        outside = self.base / "elsewhere"
        (outside / "b").mkdir(parents=True)
        (outside / "LICENSE").write_text("license of a linux/ dependency\n")
        (outside / "PATENTS").write_text("outside the module\n")
        listed = f"{library}/b\t{outside / 'b'}\t{outside / 'b'}"
        proc = self._save(env={MOCK_LIBRARY_ENV: library, MOCK_GO_LIST_ENV: listed})
        self._assert_not_saved(proc, f"no package of the build has the directory of {library} in its module")
        self.assertFalse((self.out / "third_party" / library / "PATENTS").exists())

    def test_a_saved_license_that_the_module_source_does_not_hold_fails(self):
        proc = self._save(env={MOCK_SOURCE_LICENSE_ENV: "another text"})
        self._assert_not_saved(proc, f"not found in the source of a package at or under {MOCK_DEPENDENCY_MODULE},")

    def test_a_license_file_with_the_name_of_a_saved_directory_fails(self):
        proc = self._save(env={MOCK_LIBRARY_ENV: f"{MOCK_DEPENDENCY_MODULE} {_LIBRARY_NAMED_AS_A_FILE}"})
        self._assert_not_saved(proc, "is the directory of other notices")

    def test_a_go_list_that_fails_stops_the_save(self):
        go = self.bin_dir / "go"
        go.write_text(go.read_text().replace('if [ "$1" = "list" ]; then', 'if [ "$1" = "list" ]; then\n  exit 1'))
        proc = self._save()
        self.assertEqual(proc.returncode, _FAILURE_EXIT, proc.stderr)
        # The failure is the one of go list, not one that an empty list causes later.
        self.assertNotIn("no package of the build", proc.stderr)
        self.assertFalse((self.out / "third_party" / MOCK_DEPENDENCY_MODULE / "LICENSE.libyaml").exists())
        self.assertFalse((self.out / "README").exists())


if __name__ == "__main__":
    unittest.main()
