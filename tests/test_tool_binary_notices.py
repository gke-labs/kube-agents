"""The license notices of a third-party Go program that an image compiles come from the binary's own module list.

deploy/sandbox/Dockerfile compiles yq, helm, leeway and tofu, and runs
hack/licenses/binary_notices.sh on each binary. The script reads the modules
out of the binary (`go version -m`), writes a Go module that requires each at
its version with a go.sum of the binary's sums, and runs
hack/licenses/notices.sh with NOTICES_FOR=tool on it. Held here, with a `go`
and a `go-licenses` that the test writes:

- the module the script writes requires each module of the binary, replaces a
  replaced one, and has the binary's sum for each;
- it stops when the modules Go lists for the package are not the modules of
  the binary, when the binary names no version, was built with cgo or with
  another Go, when a module of the binary gets no license file outside the
  directories of the modules nested below it, and when go-licenses reports a
  library it saved no directory for;
- the licenses are checked against hack/licenses/allowed-licenses-tools.txt,
  and for an image or an archive of this repository notices.sh still reads
  hack/licenses/allowed-licenses.txt: a module with a license that only the
  list for tools has is refused there;
- the README names each replaced module with its replacement;
- of a module whose source go-licenses copies, the license and notice files
  stay and the source goes;
- the save writes a README of the program and no LICENSE of this repository;
- a module on hack/licenses/go-notice-exceptions.txt is one go-licenses does
  not look at, its license files are saved, and a line that does not hold
  (another version, another file, a license that is not allowed) stops the
  save;
- with --source the zip file of the program's module is saved under source/
  and the README names it, and a zip file whose sum is not the binary's stops
  the save.

tests/test_image_tool_notices.py holds how the Dockerfile runs the script, and
tests/test_license_notices.py what notices.sh gives an image and an archive.

    python3 -m unittest tests/test_tool_binary_notices.py
"""

from __future__ import annotations

import hashlib
import pathlib
import shutil
import subprocess
import tempfile
import unittest

from tests.testing.common import create_minimal_tools_bin, get_isolated_test_env

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
TOOL_DIR = REPO_ROOT / "hack" / "licenses"
SCRIPTS = ("notices.sh", "binary_notices.sh", "allowed-licenses.txt", "allowed-licenses-tools.txt")
EXCEPTIONS = "go-notice-exceptions.txt"
#: The tools the two scripts run that the shared minimal bin does not have.
MORE_TOOLS = ("comm", "rmdir", "diff", "wc")
FAILURE_EXIT = 1
USAGE_EXIT = 2

GO_VERSION = "go1.99.0"
PROGRAM = "example.org/program"
PROGRAM_VERSION = "v1.2.3"
PACKAGE = f"{PROGRAM}/cmd/program"
#: A module with a license that has no source condition.
PLAIN = "example.org/plain"
PLAIN_VERSION = "v0.4.0"
#: A module whose license makes go-licenses copy its source.
SOURCE_COPIED = "example.org/reciprocal"
SOURCE_COPIED_VERSION = "v2.0.0"
#: A module that the build replaces, and the module that replaces it.
REPLACED = "example.org/replaced"
REPLACED_VERSION = "v1.0.0"
REPLACEMENT = "example.org/fork"
REPLACEMENT_VERSION = "v1.0.1"
#: A module whose license go-licenses cannot identify: it saves nothing for it.
UNIDENTIFIED = "example.org/unidentified"
UNIDENTIFIED_VERSION = "v0.4.0"
UNIDENTIFIED_LICENSE = "a short license notice\n"
# A file with a license in it whose name is not a license name.
UNNAMED_LICENSE_FILE = "README.md"
#: The zip file of the program's module, as the fake go names it.
ZIP_BYTES = b"the zip file of the program's module\n"
SOURCE_FILE = f"source/program-{PROGRAM_VERSION}.zip"
#: The copy of the go.mod and go.sum of the module the build compiled the program in.
BUILD_MODULE_FILE = "source/build-module.tar.gz"
BUILD_MODULE_OPTION = "--build-module"
#: A module that the build's go.mod requires and the binary links no package of.
NOT_LINKED = "example.org/notlinked v0.1.0"
#: A program whose module path names a repository on github.com, and the address of the tag of its version.
HOSTED_PROGRAM = "github.com/example/program"
HOSTED_TAG = f"https://{HOSTED_PROGRAM}/tree/{PROGRAM_VERSION}"
# A module path of a major version, and versions that name no tag.
MAJOR_PROGRAM = f"{PROGRAM}/v4"
NOT_TAGS = ("v0.0.0-20260102030405-0123456789ab", "v1.2.4-0.20260102030405-0123456789ab", f"{PROGRAM_VERSION}+incompatible")
USAGE = "binary_notices.sh [--source [--build-module <archive>]] <binary> <out-dir>"
ALLOWED_SPDX = "Apache-2.0"
SOURCE_CONDITION_SPDX = "MPL-2.0"


def _sum(module: str) -> str:
    return f"h1:sum-of-{module.rsplit('/', 1)[1]}="


def _build_info(go: str = GO_VERSION, version: str = PROGRAM_VERSION, cgo: str = "0", modules: tuple[tuple[str, str], ...] = ()) -> str:
    lines = [f"/a/binary: {go}", f"\tpath\t{PACKAGE}", f"\tmod\t{PROGRAM}\t{version}\t{_sum(PROGRAM)}"]
    lines += [f"\tdep\t{module}\t{module_version}\t{_sum(module)}" for module, module_version in ((PLAIN, PLAIN_VERSION), (SOURCE_COPIED, SOURCE_COPIED_VERSION), *modules)]
    lines += [f"\tdep\t{REPLACED}\t{REPLACED_VERSION}", f"\t=>\t{REPLACEMENT}\t{REPLACEMENT_VERSION}\t{_sum(REPLACEMENT)}"]
    lines += ["\tbuild\t-trimpath=true", f"\tbuild\tCGO_ENABLED={cgo}", "\tbuild\tGOARCH=arm64", "\tbuild\tGOOS=linux"]
    return "\n".join(lines) + "\n"


FAKE_GO = """#!/bin/sh
# A `go` for the two scripts: each answer is a file of the fixture directory.
fixture="{fixture}"
dir=.
if [ "$1" = "-C" ]; then dir=$2; in_module=yes; shift 2; fi
case "$1 $2" in
  "version -m") cat "$fixture/buildinfo" ;;
  "env GOVERSION") echo "{go_version}" ;;
  "env GOROOT") echo "$fixture/goroot" ;;
  "mod init") echo "module $3" > "$dir/go.mod" ;;
  "mod edit") echo "$3" >> "$dir/go.mod" ;;
  "mod download") cat "$fixture/download" ;;
  "list -deps")
    echo "GOOS=$GOOS GOARCH=$GOARCH CGO_ENABLED=$CGO_ENABLED GOFLAGS=$GOFLAGS" >> "$fixture/list.log"
    # The module of each package for binary_notices.sh, which runs go -C; the packages for notices.sh.
    if [ -n "$in_module" ]; then cat "$fixture/listed"; else cat "$fixture/packages"; fi ;;
  "list -m")
    awk -F '\\t' -v module="$5" '$1 == module {{ print $2 "\\t" $3; found = 1 }} END {{ exit !found }}' "$fixture/versions" ;;
  *) echo "fake go: no answer for $*" >&2; exit 1 ;;
esac
"""

FAKE_GO_LICENSES = """#!/bin/sh
# A go-licenses: `save` copies the fixture's tree, `report` prints its report.
fixture="{fixture}"
echo "$*" >> "$fixture/go-licenses.log"
case "$1" in
  check)
    # As go-licenses: a license of the build that is not on the list it was given is refused.
    license=$(cat "$fixture/license")
    case ",$(printf '%s\n' "$@" | sed -n 's/^--allowed_licenses=//p')," in
      *",$license,"*) exit 0 ;;
    esac
    echo "Not allowed license '$license' found for library '{source_copied}'." >&2
    exit 1 ;;
  report) cat "$fixture/report" ;;
  save)
    while [ $# -gt 0 ]; do
      if [ "$1" = "--save_path" ]; then save_path=$2; fi
      shift
    done
    mkdir -p "$(dirname "$save_path")" && cp -R "$fixture/saved" "$save_path" ;;
esac
"""


class ToolBinaryNoticesTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = pathlib.Path(temp.name)
        self.bin_dir = create_minimal_tools_bin(self.base)
        for tool in MORE_TOOLS:
            (self.bin_dir / tool).symlink_to(shutil.which(tool))
        # A copy of the scripts, so a test can write the list of exceptions.
        self.tools = self.base / "licenses"
        self.tools.mkdir()
        for name in SCRIPTS:
            shutil.copy(TOOL_DIR / name, self.tools / name)
        (self.tools / EXCEPTIONS).write_text("# no line\n")
        self.fixture = self.base / "fixture"
        (self.fixture / "goroot").mkdir(parents=True)
        (self.fixture / "goroot" / "LICENSE").write_text("license of Go\n")
        (self.fixture / "goroot" / "PATENTS").write_text("patents of Go\n")
        self.sources = self.fixture / "src"
        self.modules = {PROGRAM: PROGRAM_VERSION, PLAIN: PLAIN_VERSION, SOURCE_COPIED: SOURCE_COPIED_VERSION, REPLACED: REPLACED_VERSION}
        for module in self.modules:
            self._add_source(module)
        (self.sources / PLAIN / "NOTICE").write_text("notice of plain\n")
        (self.sources / SOURCE_COPIED / "deep" / "er").mkdir(parents=True)
        (self.sources / SOURCE_COPIED / "deep" / "er" / "code.go").write_text("package er\n")
        (self.sources / SOURCE_COPIED / "deep" / "LICENSE").write_text("of a directory that is no library\n")
        # What go-licenses saves: the license file of each library, and the whole source of the one.
        for module in (PROGRAM, PLAIN, REPLACED):
            (self.fixture / "saved" / module).mkdir(parents=True)
            shutil.copy(self.sources / module / "LICENSE", self.fixture / "saved" / module / "LICENSE")
        shutil.copytree(self.sources / SOURCE_COPIED, self.fixture / "saved" / SOURCE_COPIED)
        self._write_answers()
        (self.bin_dir / "go").write_text(FAKE_GO.format(fixture=self.fixture, go_version=GO_VERSION))
        (self.bin_dir / "go").chmod(0o755)
        self.go_licenses = self.bin_dir / "fake-go-licenses"
        self.go_licenses.write_text(FAKE_GO_LICENSES.format(fixture=self.fixture, source_copied=SOURCE_COPIED))
        # The license go-licenses finds in the build: the one that only the list for tools has.
        (self.fixture / "license").write_text(SOURCE_CONDITION_SPDX + "\n")
        self.go_licenses.chmod(0o755)
        (self.fixture / "buildinfo").write_text(_build_info())
        (self.fixture / "module.zip").write_bytes(ZIP_BYTES)
        self._write_download(_sum(PROGRAM))
        self.binary = self.base / "program"
        self.binary.write_text("not run\n")
        self.out = self.base / "out"

    def _add_source(self, module: str) -> None:
        (self.sources / module).mkdir(parents=True)
        (self.sources / module / "LICENSE").write_text(f"license of {module}\n")
        (self.sources / module / "code.go").write_text("package code\n")

    def _write_answers(self) -> None:
        """The answers of the fake go and the report of the fake go-licenses, for self.modules."""
        (self.fixture / "listed").write_text("\n" + "".join(f"{module}\t{version}\n" for module, version in self.modules.items()))
        (self.fixture / "versions").write_text("".join(f"{module}\t{version}\t{self.sources / module}\n" for module, version in self.modules.items()))
        (self.fixture / "packages").write_text("\n" + "".join(f"{module}/pkg\t{self.sources / module / 'pkg'}\t{self.sources / module}\n" for module in self.modules))
        saved = sorted(path.relative_to(self.fixture / "saved").as_posix() for path in (self.fixture / "saved").glob("example.org/*"))
        (self.fixture / "report").write_text("".join(f"{library}\t{self.sources / library / 'LICENSE'}\n" for library in saved))

    def _write_download(self, zip_sum: str, zip_file: str = "module.zip") -> None:
        """What the fake go prints for `go mod download -json` of the program's module."""
        (self.fixture / "download").write_text(f'{{\n\t"Path": "{PROGRAM}",\n\t"Version": "{PROGRAM_VERSION}",\n\t"Zip": "{self.fixture / zip_file}",\n\t"Sum": "{zip_sum}",\n\t"GoModSum": "h1:other="\n}}\n')

    def _add_unidentified(self) -> None:
        """A module of the build that go-licenses saves nothing for."""
        self.modules[UNIDENTIFIED] = UNIDENTIFIED_VERSION
        self._add_source(UNIDENTIFIED)
        (self.sources / UNIDENTIFIED / "LICENSE").write_text(UNIDENTIFIED_LICENSE)
        self._write_answers()
        (self.fixture / "buildinfo").write_text(_build_info(modules=((UNIDENTIFIED, UNIDENTIFIED_VERSION),)))

    def _except(self, version: str = UNIDENTIFIED_VERSION, spdx: str = ALLOWED_SPDX, text: str = UNIDENTIFIED_LICENSE, module: str = UNIDENTIFIED, file: str = "LICENSE") -> None:
        digest = hashlib.sha256(text.encode()).hexdigest()
        (self.tools / EXCEPTIONS).write_text(f"# a comment\n\n{module}@{version} {spdx} {digest} {file}\n")

    def _run(self, *options: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", str(self.tools / "binary_notices.sh"), *options, str(self.binary), str(self.out)],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(overrides={"PATH": str(self.bin_dir), "GO_LICENSES_BIN": str(self.go_licenses)}, absent=("GOOS", "GOARCH", "GOFLAGS", "NOTICES_FOR", "LICENSE_FILE")),
            cwd=self.base,
        )

    def _build_module(self, requires: dict[str, str] | None = None, files: tuple[str, ...] = ("go.mod", "go.sum")) -> pathlib.Path:
        """An archive as a builder stage writes it: the go.mod of the module the build compiled in, and its go.sum."""
        requires = dict(self.modules) if requires is None else requires
        directory = pathlib.Path(tempfile.mkdtemp(dir=self.base))
        first, *rest = requires.items()
        block = "".join(f"\t{module} {version} // indirect\n" for module, version in rest)
        (directory / "go.mod").write_text(f"module build\n\ngo 1.99.0\n\nrequire {first[0]} {first[1]}\n\nrequire (\n{block}\t{NOT_LINKED}\n)\n\nreplace {REPLACED} => {REPLACEMENT} {REPLACEMENT_VERSION}\n")
        for name in files:
            if name != "go.mod":
                (directory / name).write_text("a line\n")
        archive = directory / "archive.tar.gz"
        subprocess.run(["tar", "-czf", str(archive), "-C", str(directory), *files], check=True)
        return archive

    def _host_the_program(self, module: str = HOSTED_PROGRAM, version: str = PROGRAM_VERSION) -> None:
        """The same fixture for a program whose module is `module` at `version`."""
        for tree in (self.sources, self.fixture / "saved"):
            moved = tree / "moved"
            (tree / PROGRAM).rename(moved)
            (tree / module).parent.mkdir(parents=True, exist_ok=True)
            moved.rename(tree / module)
        for name in ("buildinfo", "listed", "versions", "packages", "report", "download"):
            (self.fixture / name).write_text((self.fixture / name).read_text().replace(PROGRAM, module).replace(PROGRAM_VERSION, version))

    def _calls(self) -> list[str]:
        return (self.fixture / "go-licenses.log").read_text().splitlines()

    def _files(self, library: str) -> list[str]:
        directory = self.out / "third_party" / library
        return sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file())

    def _assert_stops(self, message: str, *options: str) -> None:
        proc = self._run(*options)
        self.assertEqual(proc.returncode, FAILURE_EXIT, proc.stderr)
        self.assertIn(message, proc.stderr)
        self.assertFalse((self.out / "README").exists(), "a tree with a README is a complete set")

    def test_the_notices_are_of_the_modules_the_binary_names(self) -> None:
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # The module that go-licenses read, as the fake go wrote it: found by the name the script gives it.
        check = next(line for line in self._calls() if line.startswith("check "))
        self.assertIn(f"check {PACKAGE} ", check)
        self.assertEqual((self.fixture / "list.log").read_text().splitlines()[0], "GOOS=linux GOARCH=arm64 CGO_ENABLED=0 GOFLAGS=-mod=mod")
        for module in self.modules:
            with self.subTest(module=module):
                self.assertIn("LICENSE", self._files(module))
        self.assertEqual(self._files("go"), ["LICENSE", "PATENTS"])
        readme = (self.out / "README").read_text()
        self.assertIn(f"the Go module {PROGRAM} at {PROGRAM_VERSION}", readme)
        self.assertIn("go version -m", readme)
        self.assertFalse((self.out / "LICENSE").exists(), "the license of this repository is not the program's")

    def test_the_module_requires_each_version_and_carries_the_sums_of_the_binary(self) -> None:
        # The module is in a temporary directory that the script removes: the fake go keeps a copy.
        go = self.bin_dir / "go"
        go.write_text(go.read_text().replace('if [ -n "$in_module" ]; then cat', 'if [ -n "$in_module" ]; then cp "$dir/go.mod" "$dir/go.sum" "$fixture/"; cat'))
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        go_mod = (self.fixture / "go.mod").read_text().splitlines()
        for module, version in self.modules.items():
            self.assertIn(f"-require={module}@{version}", go_mod)
        self.assertIn(f"-replace={REPLACED}@{REPLACED_VERSION}={REPLACEMENT}@{REPLACEMENT_VERSION}", go_mod)
        self.assertEqual(
            sorted((self.fixture / "go.sum").read_text().splitlines()),
            sorted(
                [
                    f"{PROGRAM} {PROGRAM_VERSION} {_sum(PROGRAM)}",
                    f"{PLAIN} {PLAIN_VERSION} {_sum(PLAIN)}",
                    f"{SOURCE_COPIED} {SOURCE_COPIED_VERSION} {_sum(SOURCE_COPIED)}",
                    f"{REPLACEMENT} {REPLACEMENT_VERSION} {_sum(REPLACEMENT)}",
                ]
            ),
        )

    def test_the_licenses_are_checked_against_the_list_for_tools(self) -> None:
        self.assertEqual(self._run().returncode, 0)
        check = next(line for line in self._calls() if line.startswith("check "))
        allowed = next(word for word in check.split() if word.startswith("--allowed_licenses=")).split("=", 1)[1].split(",")
        listed = [line for line in (TOOL_DIR / "allowed-licenses-tools.txt").read_text().splitlines() if line and not line.startswith("#")]
        self.assertEqual(allowed, listed)
        self.assertIn(SOURCE_CONDITION_SPDX, allowed)

    def _save_for(self, notices_for: str | None) -> subprocess.CompletedProcess:
        """notices.sh save, as an image build or the release archive build of this repository runs it."""
        overrides = {"PATH": str(self.bin_dir), "GO_LICENSES_BIN": str(self.go_licenses), "LICENSE_FILE": str(REPO_ROOT / "LICENSE")}
        if notices_for is not None:
            overrides["NOTICES_FOR"] = notices_for
        return subprocess.run(
            ["sh", str(self.tools / "notices.sh"), "save", str(self.base), str(self.base / f"out-{notices_for}"), PACKAGE],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(overrides=overrides, absent=("GOOS", "GOARCH", "GOFLAGS", "NOTICES_FOR")),
            cwd=self.base,
        )

    def test_an_image_or_an_archive_of_this_repository_is_checked_against_its_own_list(self) -> None:
        own = [line for line in (TOOL_DIR / "allowed-licenses.txt").read_text().splitlines() if line and not line.startswith("#")]
        self.assertNotIn(SOURCE_CONDITION_SPDX, own)
        for notices_for in (None, "image", "archive"):
            with self.subTest(notices_for=notices_for):
                (self.fixture / "go-licenses.log").unlink(missing_ok=True)
                proc = self._save_for(notices_for)
                self.assertEqual(proc.returncode, FAILURE_EXIT, proc.stderr)
                self.assertIn(f"Not allowed license '{SOURCE_CONDITION_SPDX}'", proc.stderr)
                check = next(line for line in self._calls() if line.startswith("check "))
                allowed = next(word for word in check.split() if word.startswith("--allowed_licenses=")).split("=", 1)[1].split(",")
                self.assertEqual(allowed, own)
                self.assertFalse((self.base / f"out-{notices_for}" / "third_party").exists(), "a refused build saved notices")
        # The same build is accepted for a tool, and a license on neither list is refused there too.
        proc = self._save_for("tool")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (self.fixture / "license").write_text("GPL-3.0-only\n")
        self._assert_stops("Not allowed license 'GPL-3.0-only'")

    def test_the_readme_names_each_replaced_module_with_its_replacement(self) -> None:
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        readme = (self.out / "README").read_text()
        self.assertIn("The source of each is its replacement:\n", readme)
        self.assertIn(f"    {REPLACED} {REPLACED_VERSION} => {REPLACEMENT} {REPLACEMENT_VERSION}\n", readme)
        self.assertEqual(readme.count(" => "), 1)
        # A binary without a replacement has no such list.
        (self.fixture / "buildinfo").write_text(_build_info().replace(f"\tdep\t{REPLACED}\t{REPLACED_VERSION}\n\t=>\t{REPLACEMENT}\t{REPLACEMENT_VERSION}\t{_sum(REPLACEMENT)}\n", f"\tdep\t{REPLACED}\t{REPLACED_VERSION}\t{_sum(REPLACED)}\n"))
        self.out = self.base / "out-no-replacement"
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("replace", (self.out / "README").read_text())

    def test_the_source_that_go_licenses_copied_does_not_stay(self) -> None:
        self.assertIn("deep/er/code.go", [path.relative_to(self.fixture / "saved" / SOURCE_COPIED).as_posix() for path in (self.fixture / "saved" / SOURCE_COPIED).rglob("*.go")])
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._files(SOURCE_COPIED), ["LICENSE"])
        # A module without a source condition keeps its license and gets the notice file beside it.
        self.assertEqual(self._files(PLAIN), ["LICENSE", "NOTICE"])

    def test_modules_that_are_not_the_modules_of_the_binary_stop_the_save(self) -> None:
        for name, change in {
            "a module at another version": lambda text: text.replace(f"{PLAIN}\t{PLAIN_VERSION}", f"{PLAIN}\tv0.5.0"),
            "a module the binary does not have": lambda text: text + "example.org/more\tv1.0.0\n",
            "a module of the binary that the build does not have": lambda text: text.replace(f"{PLAIN}\t{PLAIN_VERSION}\n", ""),
        }.items():
            with self.subTest(name):
                self._write_answers()
                listed = self.fixture / "listed"
                listed.write_text(change(listed.read_text()))
                self._assert_stops("are not the modules of the binary")
                self.assertFalse((self.fixture / "go-licenses.log").exists(), "go-licenses ran on a module list that is not the binary's")

    def test_a_binary_that_the_notices_cannot_be_collected_for_stops_the_save(self) -> None:
        for name, info, message in (
            ("no version", _build_info(version="(devel)"), "has no version"),
            ("cgo", _build_info(cgo="1"), "built with cgo"),
            ("another Go", _build_info(go="go1.98.7"), f"built with go1.98.7, and the Go here is {GO_VERSION}"),
            ("build tags", _build_info().replace("\tbuild\t-trimpath=true", "\tbuild\t-tags=netgo"), "built with the tags 'netgo'"),
            ("no sum", _build_info().replace(f"\t{_sum(PLAIN)}", ""), f"{PLAIN}@{PLAIN_VERSION} has no sum"),
            ("a replacement that is a directory", _build_info().replace(f"\t=>\t{REPLACEMENT}\t{REPLACEMENT_VERSION}\t{_sum(REPLACEMENT)}", "\t=>\t../fork\t(devel)"), "is replaced by the directory ../fork"),
        ):
            with self.subTest(name):
                (self.fixture / "buildinfo").write_text(info)
                self._assert_stops(message)

    def test_a_module_of_the_binary_without_a_license_directory_stops_the_save(self) -> None:
        self._add_unidentified()
        self._assert_stops(f"no license was saved for {UNIDENTIFIED}@{UNIDENTIFIED_VERSION}")

    def test_a_license_of_a_nested_module_does_not_count_for_its_parent(self) -> None:
        """example.org/plain/child has a license and example.org/plain none: the child's file sits below the
        parent's directory, and is the child's."""
        child = f"{PLAIN}/child"
        self.modules[child] = PLAIN_VERSION
        self._add_source(child)
        (self.fixture / "saved" / child).mkdir(parents=True)
        shutil.copy(self.sources / child / "LICENSE", self.fixture / "saved" / child / "LICENSE")
        (self.fixture / "saved" / PLAIN / "LICENSE").unlink()
        self._write_answers()
        with (self.fixture / "report").open("a") as report:
            report.write(f"{child}\t{self.sources / child / 'LICENSE'}\n")
        (self.fixture / "buildinfo").write_text(_build_info(modules=((child, PLAIN_VERSION),)))
        # Glob characters in the out-dir must not stop the child's directory being left out.
        self.out = self.base / "out[1]"
        self._assert_stops(f"no license was saved for {PLAIN}@{PLAIN_VERSION}")

    def test_a_cdpath_and_a_relative_out_dir_do_not_hide_a_missing_license(self) -> None:
        """With CDPATH set, cd prints the directory it reached; a relative out-dir is found through it. That
        output must not read as a saved license."""
        child = f"{PLAIN}/child"
        self.modules[child] = PLAIN_VERSION
        self._add_source(child)
        (self.fixture / "saved" / child).mkdir(parents=True)
        shutil.copy(self.sources / child / "LICENSE", self.fixture / "saved" / child / "LICENSE")
        (self.fixture / "saved" / PLAIN / "LICENSE").unlink()
        self._write_answers()
        with (self.fixture / "report").open("a") as report:
            report.write(f"{child}\t{self.sources / child / 'LICENSE'}\n")
        (self.fixture / "buildinfo").write_text(_build_info(modules=((child, PLAIN_VERSION),)))
        proc = subprocess.run(
            ["sh", str(self.tools / "binary_notices.sh"), str(self.binary), "out"],
            capture_output=True,
            text=True,
            env=get_isolated_test_env(overrides={"PATH": str(self.bin_dir), "GO_LICENSES_BIN": str(self.go_licenses), "CDPATH": "."}, absent=("GOOS", "GOARCH", "GOFLAGS", "NOTICES_FOR", "LICENSE_FILE")),
            cwd=self.base,
        )
        self.assertEqual(proc.returncode, FAILURE_EXIT, proc.stderr)
        self.assertIn(f"no license was saved for {PLAIN}@{PLAIN_VERSION}", proc.stderr)

    def test_a_nested_module_and_its_parent_each_with_a_license_pass(self) -> None:
        child = f"{PLAIN}/child"
        self.modules[child] = PLAIN_VERSION
        self._add_source(child)
        (self.fixture / "saved" / child).mkdir(parents=True)
        shutil.copy(self.sources / child / "LICENSE", self.fixture / "saved" / child / "LICENSE")
        self._write_answers()
        with (self.fixture / "report").open("a") as report:
            report.write(f"{child}\t{self.sources / child / 'LICENSE'}\n")
        (self.fixture / "buildinfo").write_text(_build_info(modules=((child, PLAIN_VERSION),)))
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LICENSE", self._files(child))

    def test_a_reported_library_with_no_saved_directory_stops_the_save(self) -> None:
        """go-licenses reports a library and saved nothing for it: notices.sh stops rather than ship a tree without it."""
        ghost = "example.org/ghost"
        with (self.fixture / "report").open("a") as report:
            report.write(f"{ghost}\t{self.sources / ghost / 'LICENSE'}\n")
        self._assert_stops(f"go-licenses reports the library {ghost} and saved no directory for it")

    def test_a_module_on_the_list_of_exceptions_gets_its_license_files(self) -> None:
        self._add_unidentified()
        self._except()
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.out / "third_party" / UNIDENTIFIED / "LICENSE").read_text(), UNIDENTIFIED_LICENSE)
        for line in self._calls():
            self.assertTrue(line.endswith(f"--ignore {UNIDENTIFIED}") or f"--ignore {UNIDENTIFIED} " in line, line)

    def test_the_file_of_an_exception_is_saved_whatever_its_name(self) -> None:
        """A license in a file that has no license name, such as a README: the file that the line names is the one saved."""
        self._add_unidentified()
        (self.sources / UNIDENTIFIED / "LICENSE").rename(self.sources / UNIDENTIFIED / UNNAMED_LICENSE_FILE)
        self._except(file=UNNAMED_LICENSE_FILE)
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._files(UNIDENTIFIED), [UNNAMED_LICENSE_FILE])
        self.assertEqual((self.out / "third_party" / UNIDENTIFIED / UNNAMED_LICENSE_FILE).read_text(), UNIDENTIFIED_LICENSE)

    def test_a_file_of_an_exception_below_the_top_directory_stops_the_save(self) -> None:
        self._add_unidentified()
        (self.sources / UNIDENTIFIED / "LICENSES").mkdir()
        (self.sources / UNIDENTIFIED / "LICENSES" / "Apache-2.0.txt").write_text(UNIDENTIFIED_LICENSE)
        self._except(file="LICENSES/Apache-2.0.txt")
        self._assert_stops("is not in the top directory of the module")

    def test_a_module_of_the_binary_with_an_empty_license_directory_stops_the_save(self) -> None:
        """go-licenses saved a directory for the module and no file in it. notices.sh removes the empty directory, so this also held before binary_notices.sh looked for a file."""
        (self.fixture / "saved" / PLAIN / "LICENSE").unlink()
        self._write_answers()
        self._assert_stops(f"no license was saved for {PLAIN}@{PLAIN_VERSION}")

    def test_a_line_for_a_module_that_the_binary_does_not_link_has_no_effect(self) -> None:
        self._except(module="example.org/elsewhere")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("example.org/elsewhere", "\n".join(self._calls()))

    def test_a_line_that_does_not_hold_stops_the_save(self) -> None:
        self._add_unidentified()
        for name, arguments, message in (
            ("another version", {"version": "v0.3.0"}, f"has {UNIDENTIFIED} at v0.3.0, and the build has {UNIDENTIFIED_VERSION}"),
            ("another license file", {"text": "the text of an earlier version\n"}, "is not the file with the SHA-256"),
            ("a license that is not allowed", {"spdx": "GPL-3.0-only"}, "the license GPL-3.0-only, which is not on allowed-licenses-tools.txt"),
        ):
            with self.subTest(name):
                self._except(**arguments)
                self._assert_stops(message)
                self.assertFalse((self.fixture / "go-licenses.log").exists(), "go-licenses ran with a line that does not hold")
        (self.tools / EXCEPTIONS).write_text(f"{UNIDENTIFIED}@{UNIDENTIFIED_VERSION} {ALLOWED_SPDX}\n")
        self._assert_stops("is not '<module>@<version> <SPDX ID> <sha256> <file>'")

    def test_the_source_option_saves_the_zip_file_of_the_program(self) -> None:
        proc = self._run("--source")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.out / SOURCE_FILE).read_bytes(), ZIP_BYTES)
        self.assertEqual([path.name for path in (self.out / "source").iterdir()], [pathlib.PurePosixPath(SOURCE_FILE).name])
        readme = (self.out / "README").read_text()
        self.assertIn(f"{SOURCE_FILE}: the source code of {PROGRAM} at", readme)
        self.assertIn(_sum(PROGRAM), readme)
        # No address of a tag for a module path that names no repository on github.com.
        self.assertNotIn("The tag of that version", readme)

    def test_the_readme_has_the_address_of_the_tag_of_a_module_on_github(self) -> None:
        self._host_the_program()
        proc = self._run("--source")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        readme = (self.out / "README").read_text()
        self.assertIn(f"the Go module {HOSTED_PROGRAM} at {PROGRAM_VERSION} ", readme)
        self.assertIn(f"The tag of that version: {HOSTED_TAG}\n", readme)
        self.assertIn(_sum(PROGRAM), readme)
        # Without the source the README names no source, and no tag of it.
        self.out = self.base / "out-no-source"
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(HOSTED_TAG, (self.out / "README").read_text())

    def test_a_version_that_is_not_a_tag_gets_no_address(self) -> None:
        for number, version in enumerate(NOT_TAGS):
            with self.subTest(version):
                self.setUp()
                self._host_the_program(version=version)
                self.out = self.base / f"out-{number}"
                proc = self._run("--source")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                readme = (self.out / "README").read_text()
                self.assertIn(f"the Go module {HOSTED_PROGRAM} at {version} ", readme)
                self.assertNotIn("The tag of that version", readme)

    def test_the_zip_file_of_a_major_version_has_the_name_of_the_program(self) -> None:
        self._host_the_program(module=MAJOR_PROGRAM)
        proc = self._run("--source")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([path.name for path in (self.out / "source").iterdir()], [pathlib.PurePosixPath(SOURCE_FILE).name])
        self.assertIn(f"{SOURCE_FILE}: the source code of {MAJOR_PROGRAM} at", (self.out / "README").read_text())

    def test_a_replaced_module_of_the_program_stops_the_save_of_its_source(self) -> None:
        info = (self.fixture / "buildinfo").read_text()
        own = f"\tmod\t{PROGRAM}\t{PROGRAM_VERSION}\t{_sum(PROGRAM)}\n"
        self.assertIn(own, info)
        (self.fixture / "buildinfo").write_text(info.replace(own, f"\tmod\t{PROGRAM}\t{PROGRAM_VERSION}\n\t=>\t{REPLACEMENT}\t{REPLACEMENT_VERSION}\t{_sum(REPLACEMENT)}\n"))
        self._assert_stops(f"the build replaced {PROGRAM}, the module of the program, by {REPLACEMENT}", "--source")
        self.assertFalse((self.out / "source").exists())

    def test_the_build_module_option_saves_the_go_mod_and_go_sum_of_the_build(self) -> None:
        archive = self._build_module()
        proc = self._run("--source", BUILD_MODULE_OPTION, str(archive))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.out / BUILD_MODULE_FILE).read_bytes(), archive.read_bytes())
        self.assertEqual(sorted(path.name for path in (self.out / "source").iterdir()), sorted(pathlib.PurePosixPath(file).name for file in (BUILD_MODULE_FILE, SOURCE_FILE)))
        readme = (self.out / "README").read_text()
        self.assertIn(f"{BUILD_MODULE_FILE}: the go.mod and go.sum of the module", readme)
        self.assertIn(f"{SOURCE_FILE}: the source code of {PROGRAM} at", readme)
        # Without the option the image has no such file and the README names none.
        self.out = self.base / "out-no-build-module"
        proc = self._run("--source")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((self.out / BUILD_MODULE_FILE).exists())
        self.assertNotIn(BUILD_MODULE_FILE, (self.out / "README").read_text())

    def test_a_go_mod_of_the_build_that_is_not_the_one_of_the_binary_stops_the_save(self) -> None:
        cases = {
            "a module of the binary that it does not require": {module: version for module, version in self.modules.items() if module != PLAIN},
            "another version of a module of the binary": {**self.modules, PLAIN: "v0.4.1"},
            "another version of the program": {**self.modules, PROGRAM: "v1.2.4"},
        }
        for name, requires in cases.items():
            with self.subTest(name):
                self.out = self.base / f"out-{len(name)}"
                self._assert_stops("does not require these modules of the binary at these versions:", "--source", BUILD_MODULE_OPTION, str(self._build_module(requires)))
                self.assertFalse((self.out / BUILD_MODULE_FILE).exists())

    def test_an_archive_that_is_not_the_two_files_stops_the_save(self) -> None:
        self._assert_stops("has no go.sum", "--source", BUILD_MODULE_OPTION, str(self._build_module(files=("go.mod",))))
        self._assert_stops("has more than go.mod and go.sum", "--source", BUILD_MODULE_OPTION, str(self._build_module(files=("go.mod", "go.sum", "main.go"))))
        self._assert_stops("is not a tar file with gzip", "--source", BUILD_MODULE_OPTION, str(self.binary))
        # Two members, and one is a link: the names and the count are right, and the link is no regular file.
        directory = self._build_module().parent
        (directory / "go.sum").unlink()
        (directory / "go.sum").symlink_to("go.mod")
        linked = directory / "linked.tar.gz"
        subprocess.run(["tar", "-czf", str(linked), "-C", str(directory), "go.mod", "go.sum"], check=True)
        self._assert_stops("has a member that is not a regular file", "--source", BUILD_MODULE_OPTION, str(linked))
        self._assert_stops("no such archive of the build's module", "--source", BUILD_MODULE_OPTION, str(self.base / "absent.tar.gz"))

    def test_without_the_option_no_source_is_saved(self) -> None:
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((self.out / "source").exists())
        self.assertNotIn("source/", (self.out / "README").read_text())

    def test_a_zip_file_that_is_not_the_source_of_the_binary_stops_the_save(self) -> None:
        self._write_download("h1:sum-of-another-zip=")
        self._assert_stops(f"has the sum 'h1:sum-of-another-zip=', and the binary has {_sum(PROGRAM)}", "--source")
        self.assertFalse((self.out / "source").exists())
        self._write_download(_sum(PROGRAM), zip_file="absent.zip")
        self._assert_stops("Go names no zip file", "--source")

    def test_another_option_is_a_usage_error(self) -> None:
        proc = self._run("--sources")
        self.assertEqual(proc.returncode, USAGE_EXIT, proc.stderr)
        self.assertIn(USAGE, proc.stderr)
        # The archive of the build's module is beside the source, and only there.
        for options in ((BUILD_MODULE_OPTION, str(self._build_module())), ("--source", BUILD_MODULE_OPTION)):
            with self.subTest(options=options):
                proc = self._run(*options)
                self.assertEqual(proc.returncode, USAGE_EXIT, proc.stderr)
                self.assertIn(USAGE, proc.stderr)

    def test_the_shipped_list_of_exceptions_has_lines_the_script_reads(self) -> None:
        lines = [line.split() for line in (TOOL_DIR / EXCEPTIONS).read_text().splitlines() if line.strip() and not line.startswith("#")]
        allowed = (TOOL_DIR / "allowed-licenses-tools.txt").read_text().splitlines()
        self.assertTrue(lines)
        for line in lines:
            with self.subTest(line=line):
                self.assertEqual(len(line), 4)
                self.assertRegex(line[0], r"^\S+@v\d\S*$")
                self.assertIn(line[1], allowed)
                self.assertRegex(line[2], r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
