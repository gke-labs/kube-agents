"""Unit tests for scripts/release/build_release_binaries.sh.

Runs the script against a mock repository with a mock `go` on PATH, so the
tests check which platforms are built, with which flags, from which commit,
and what each archive holds, without a Go toolchain. The mock go builds a
mock go-licenses, which the real hack/licenses/notices.sh runs, so the license
notices in each archive come through the script the images use.
"""

import os
import pathlib
import re
import subprocess
import tarfile
import unittest
import zipfile

from tests.testing.common import (
    INVALID_GA_RELEASE_TAGS,
    create_minimal_tools_bin,
    create_mock_git_repo,
    get_isolated_test_env,
)
from tests.testing.release import (
    GO_LICENSES_PACKAGE,
    MOCK_DEPENDENCY_LICENSE_FILES,
    MOCK_DEPENDENCY_MODULE,
    MOCK_GO_LICENSE_TEXT,
    MOCK_GO_LICENSES_LOG,
    MOCK_GO_PATENTS_TEXT,
    MOCK_TARGET_RELEASE_TAG,
    create_mock_go_binary,
    create_mock_tar_binary,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "release" / "build_release_binaries.sh"
_PLATFORMS = ["linux/amd64", "linux/arm64", "darwin/amd64", "darwin/arm64"]
_README_AT_RELEASE = "k8s-api-proxy README at the release\n"
_MCP = "kube-agents-mcp"
_MCP_PLATFORMS = ["darwin/amd64", "darwin/arm64", "linux/amd64", "linux/arm64"]
# The bridge does not ship for Windows yet (#6565). The Windows tests run a copy
# of the script with this platform added to its spec, so the .exe/.zip path
# stays covered until it does.
_WINDOWS = "windows/amd64"
# The kube-agents-mcp spec line, up to and including its platform list.
_MCP_SPEC_PLATFORMS = re.compile(r'("kube-agents-mcp\|[^"\n]*\|)([^"|\n]*)"')
_ROOT_README = "kube-agents README at the release\n"
_LICENSE_AT_RELEASE = "Apache License\n"
_LICENSE_TOOL_DIR = _REPO_ROOT / "hack" / "licenses"
# The directory of license notices in each archive, and what notices.sh writes
# into it with the mock go-licenses: directories first, then files.
_NOTICES_DIR = "licenses"
_NOTICE_DIRS = (
    _NOTICES_DIR,
    f"{_NOTICES_DIR}/third_party",
    f"{_NOTICES_DIR}/third_party/example.com",
    f"{_NOTICES_DIR}/third_party/{MOCK_DEPENDENCY_MODULE}",
    f"{_NOTICES_DIR}/third_party/go",
)
_NOTICE_FILES = (
    f"{_NOTICES_DIR}/LICENSE",
    f"{_NOTICES_DIR}/README",
    f"{_NOTICES_DIR}/third_party/{MOCK_DEPENDENCY_MODULE}/LICENSE",
    *(f"{_NOTICES_DIR}/third_party/{MOCK_DEPENDENCY_MODULE}/{name}" for name in MOCK_DEPENDENCY_LICENSE_FILES),
    f"{_NOTICES_DIR}/third_party/go/LICENSE",
    f"{_NOTICES_DIR}/third_party/go/PATENTS",
)
# The line the image README carries and an archive's does not.
_OS_PACKAGES_LINE = "Operating system packages"


def _archive_members(root, binary):
    """Every tar member of an archive: the binary, LICENSE, README.md and the notices."""
    return sorted([root] + [f"{root}/{name}" for name in (binary, "LICENSE", "README.md", *_NOTICE_DIRS, *_NOTICE_FILES)])


def _allowed_licenses():
    lines = (_LICENSE_TOOL_DIR / "allowed-licenses.txt").read_text().splitlines()
    return ",".join(line for line in lines if line.strip() and not line.lstrip().startswith("#"))


def _archive_name(platform, name="k8s-api-proxy"):
    goos, goarch = platform.split("/")
    return f"{name}_{MOCK_TARGET_RELEASE_TAG}_{goos}_{goarch}"


def _mcp_archive_file(platform):
    suffix = ".zip" if platform.startswith("windows/") else ".tar.gz"
    return _archive_name(platform, _MCP) + suffix


def _proxy_archive_files():
    return sorted(f"{_archive_name(p)}.tar.gz" for p in _PLATFORMS)


def _mcp_archive_files():
    return sorted(_mcp_archive_file(p) for p in _MCP_PLATFORMS)


class BuildReleaseBinariesTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir, self.repo_dir, self.git = create_mock_git_repo()
        self.addCleanup(self.temp_dir.cleanup)
        base = pathlib.Path(self.repo_dir).parent
        self.dist = base / "dist"
        # Only the tools the script needs, so the developer's own go stays out of reach.
        self.bin_dir = create_minimal_tools_bin(base)

    def _run(self, args, env=None, with_go=True, fail_build=False, fail_build_matching=None, fail_license_matching=None, script=_SCRIPT):
        if with_go:
            create_mock_go_binary(
                self.bin_dir,
                fail_build=fail_build,
                fail_build_matching=fail_build_matching,
                fail_license_matching=fail_license_matching,
            )
        return subprocess.run(
            ["bash", str(script)] + args,
            capture_output=True,
            text=True,
            env=get_isolated_test_env(
                overrides={
                    "PATH": str(self.bin_dir),
                    "RELEASE_REPO_ROOT": self.repo_dir,
                    "DIST_DIR": str(self.dist),
                    **(env or {}),
                },
                # The developer's own go-licenses stays out of reach too.
                absent=("GO_LICENSES_BIN",),
            ),
            cwd=self.repo_dir,
        )

    def _commit_module_and_tag(self, with_main=True, with_mcp=False, with_proxy=True):
        root = pathlib.Path(self.repo_dir)
        if with_proxy:
            module = root / "k8s-api-proxy"
            module.mkdir()
            (module / "go.mod").write_text("module github.com/gke-labs/kube-agents/k8s-api-proxy\n")
            if with_main:
                (module / "cmd" / "k8s-api-proxy").mkdir(parents=True)
                (module / "cmd" / "k8s-api-proxy" / "main.go").write_text("package main\n\nfunc main() {}\n")
            (module / "README.md").write_text(_README_AT_RELEASE)
        if with_mcp:
            a2a = root / "a2a"
            (a2a / "cmd" / _MCP).mkdir(parents=True)
            (a2a / "go.mod").write_text("module github.com/gke-labs/kube-agents/a2a\n")
            (a2a / "cmd" / _MCP / "main.go").write_text("package main\n\nfunc main() {}\n")
            (root / "README.md").write_text(_ROOT_README)
        (root / "LICENSE").write_text(_LICENSE_AT_RELEASE)
        self.git("add", ".")
        self.git("commit", "-m", "feat: add module")
        self.git("tag", "-a", MOCK_TARGET_RELEASE_TAG, "-m", "release")
        return self.git("rev-parse", "HEAD").stdout.strip()

    def _script_with_windows(self):
        """A copy of the script whose kube-agents-mcp spec also lists windows/amd64.

        It sits in a scripts/release/ of its own beside a link to the real
        common.sh, and scripts/installer/ and hack/ link to the real ones, so
        common.sh finds what it sources, and the copy its license tooling, from
        the copy's root.
        """
        root = pathlib.Path(self.repo_dir).parent / "windows-script"
        release_dir = root / "scripts" / "release"
        release_dir.mkdir(parents=True)
        (release_dir / "common.sh").symlink_to(_SCRIPT.parent / "common.sh")
        (root / "scripts" / "installer").symlink_to(_REPO_ROOT / "scripts" / "installer")
        (root / "hack").symlink_to(_REPO_ROOT / "hack")
        text, count = _MCP_SPEC_PLATFORMS.subn(rf'\g<1>\g<2> {_WINDOWS}"', _SCRIPT.read_text())
        self.assertEqual(count, 1, "the kube-agents-mcp spec line moved; update _MCP_SPEC_PLATFORMS")
        script = release_dir / _SCRIPT.name
        script.write_text(text)
        return script

    def _go_log(self):
        return (self.bin_dir / "go.log").read_text()

    def _go_licenses_calls(self, mode):
        log = self.bin_dir / MOCK_GO_LICENSES_LOG
        if not log.exists():
            return []
        return [line for line in log.read_text().splitlines() if f" go-licenses {mode} " in line]

    def test_missing_tag(self):
        proc = self._run([])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("TAG_NAME must be specified", proc.stderr)

    def test_invalid_tag(self):
        for bad in INVALID_GA_RELEASE_TAGS:
            with self.subTest(bad=bad):
                proc = self._run([bad])
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("not a valid pure numeric SemVer", proc.stderr)

    def test_builds_every_platform_into_an_archive(self):
        self._commit_module_and_tag()

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        built = sorted(p.name for p in self.dist.iterdir())
        self.assertEqual(built, sorted(f"{_archive_name(p)}.tar.gz" for p in _PLATFORMS))
        for platform in _PLATFORMS:
            with self.subTest(platform=platform):
                root = _archive_name(platform)
                with tarfile.open(self.dist / f"{root}.tar.gz") as archive:
                    names = sorted(archive.getnames())
                    self.assertEqual(names, _archive_members(root, "k8s-api-proxy"))
                    binary = archive.extractfile(f"{root}/k8s-api-proxy").read().decode()
                    self.assertIn(platform, binary)

    def test_builds_static_trimmed_binaries(self):
        self._commit_module_and_tag()

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        builds = [line for line in self._go_log().splitlines() if " go build " in line]
        self.assertEqual(len(builds), len(_PLATFORMS))
        for line, platform in zip(builds, _PLATFORMS):
            goos, goarch = platform.split("/")
            self.assertIn(f"GOOS={goos} GOARCH={goarch} CGO_ENABLED=0 GOFLAGS=-mod=readonly GOTOOLCHAIN=local", line)
            self.assertIn("-trimpath", line)
            self.assertIn(f"-ldflags=-s -w -X main.version={MOCK_TARGET_RELEASE_TAG}", line)
            self.assertIn("./cmd/k8s-api-proxy", line)

    def test_builds_from_the_release_commit_not_the_working_tree(self):
        self._commit_module_and_tag()
        readme = pathlib.Path(self.repo_dir) / "k8s-api-proxy" / "README.md"
        readme.write_text("changed after the release\n")
        self.git("commit", "-am", "docs: after the release")

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        root = _archive_name(_PLATFORMS[0])
        with tarfile.open(self.dist / f"{root}.tar.gz") as archive:
            self.assertEqual(archive.extractfile(f"{root}/README.md").read().decode(), _README_AT_RELEASE)

    def test_release_commit_overrides_the_tag(self):
        release_commit = self._commit_module_and_tag()
        self.git("tag", "-d", MOCK_TARGET_RELEASE_TAG)

        proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"RELEASE_COMMIT": release_commit})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(list(self.dist.iterdir())), len(_PLATFORMS))

    def test_skips_a_commit_without_the_module(self):
        # A patch on a release line cut before the module existed.
        self.git("tag", "-a", MOCK_TARGET_RELEASE_TAG, "-m", "release")

        proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"CI": "true"}, with_go=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("no k8s-api-proxy binaries", proc.stdout)
        self.assertFalse(self.dist.exists() and any(self.dist.iterdir()))

    def test_skips_a_module_without_the_main_package(self):
        # Lines 0.21 to 0.23 carry the module but not cmd/k8s-api-proxy.
        self._commit_module_and_tag(with_main=False)

        proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"CI": "true"}, with_go=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("k8s-api-proxy/cmd/k8s-api-proxy does not exist", proc.stdout)
        self.assertFalse(self.dist.exists() and any(self.dist.iterdir()))

    def test_go_is_mandatory_in_ci(self):
        self._commit_module_and_tag()

        proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"CI": "true"}, with_go=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("'go' is mandatory in CI", proc.stderr)

    def test_off_ci_without_go_skips_with_a_warning(self):
        self._commit_module_and_tag()

        proc = self._run([MOCK_TARGET_RELEASE_TAG], with_go=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Skipping release binaries", proc.stderr)

    def test_a_failed_build_fails_the_script(self):
        self._commit_module_and_tag()

        proc = self._run([MOCK_TARGET_RELEASE_TAG], fail_build=True)
        self.assertNotEqual(proc.returncode, 0)

    def test_skips_kube_agents_mcp_at_a_commit_without_it(self):
        self._commit_module_and_tag()

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("a2a/cmd/kube-agents-mcp does not exist", proc.stdout)
        self.assertEqual(sorted(p.name for p in self.dist.iterdir()), _proxy_archive_files())

    def test_builds_kube_agents_mcp_for_every_platform(self):
        self._commit_module_and_tag(with_mcp=True)

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        built = sorted(p.name for p in self.dist.iterdir())
        self.assertEqual(built, sorted(_proxy_archive_files() + _mcp_archive_files()))
        for platform in _MCP_PLATFORMS:
            with self.subTest(platform=platform):
                root = _archive_name(platform, _MCP)
                with tarfile.open(self.dist / _mcp_archive_file(platform)) as archive:
                    names = sorted(archive.getnames())
                    self.assertEqual(names, _archive_members(root, _MCP))
                    self.assertIn(platform, archive.extractfile(f"{root}/{_MCP}").read().decode())
                    self.assertEqual(archive.extractfile(f"{root}/README.md").read().decode(), _ROOT_README)
                    self.assertEqual(archive.extractfile(f"{root}/LICENSE").read().decode(), _LICENSE_AT_RELEASE)

    def test_each_archive_carries_its_platforms_license_notices(self):
        self._commit_module_and_tag(with_mcp=True)
        # The notices take the release commit's LICENSE, like the one beside the binary.
        (pathlib.Path(self.repo_dir) / "LICENSE").write_text("changed after the release\n")
        self.git("commit", "-am", "docs: after the release")

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name, platforms in (("k8s-api-proxy", _PLATFORMS), (_MCP, _MCP_PLATFORMS)):
            for platform in platforms:
                with self.subTest(name=name, platform=platform):
                    root = _archive_name(platform, name)
                    notices = f"{root}/{_NOTICES_DIR}"
                    with tarfile.open(self.dist / f"{root}.tar.gz") as archive:

                        def read(member, archive=archive):
                            return archive.extractfile(member).read().decode()

                        self.assertEqual(read(f"{notices}/LICENSE"), _LICENSE_AT_RELEASE)
                        self.assertEqual(read(f"{notices}/third_party/{MOCK_DEPENDENCY_MODULE}/LICENSE"), f"license of a {platform} dependency\n")
                        self.assertEqual(read(f"{notices}/third_party/go/LICENSE"), MOCK_GO_LICENSE_TEXT)
                        self.assertEqual(read(f"{notices}/third_party/go/PATENTS"), MOCK_GO_PATENTS_TEXT)
                        readme = read(f"{notices}/README")
                        self.assertIn("software in this archive built from", readme)
                        self.assertIn(f"compiled into {name}\n", readme)
                        self.assertNotIn(_OS_PACKAGES_LINE, readme)

    def test_license_notices_are_checked_and_saved_per_platform(self):
        self._commit_module_and_tag(with_mcp=True)

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        expected = [(p, "./cmd/k8s-api-proxy") for p in _PLATFORMS] + [(p, f"./cmd/{_MCP}") for p in _MCP_PLATFORMS]
        for mode in ("check", "save"):
            calls = self._go_licenses_calls(mode)
            self.assertEqual(len(calls), len(expected), calls)
            for line, (platform, package) in zip(calls, expected):
                goos, goarch = platform.split("/")
                self.assertIn(f"GOOS={goos} GOARCH={goarch} CGO_ENABLED=0 GOFLAGS=-mod=readonly GOTOOLCHAIN=local", line)
                self.assertIn(f" go-licenses {mode} {package} ", line)
        for line in self._go_licenses_calls("check"):
            self.assertIn(f"--allowed_licenses={_allowed_licenses()} ", line)

    def test_go_licenses_is_built_once_from_this_checkouts_pin(self):
        self._commit_module_and_tag(with_mcp=True)

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        builds = [line for line in self._go_log().splitlines() if GO_LICENSES_PACKAGE in line]
        self.assertEqual(len(builds), 1, builds)
        self.assertIn("GOFLAGS=-mod=readonly GOTOOLCHAIN=local", builds[0])
        self.assertIn(f" go -C {_LICENSE_TOOL_DIR} build -o ", builds[0])

    def test_go_licenses_is_built_for_the_host_whatever_the_caller_exports(self):
        self._commit_module_and_tag()

        proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"GOOS": "darwin", "GOARCH": "arm64"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        builds = [line for line in self._go_log().splitlines() if GO_LICENSES_PACKAGE in line]
        self.assertEqual(len(builds), 1, builds)
        self.assertTrue(builds[0].startswith("GOOS= GOARCH= "), builds[0])

    def test_a_prebuilt_go_licenses_is_not_built_again(self):
        self._commit_module_and_tag()
        create_mock_go_binary(self.bin_dir)

        proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"GO_LICENSES_BIN": str(self.bin_dir / "mock-go-licenses")})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(GO_LICENSES_PACKAGE, self._go_log())
        self.assertEqual(len(self._go_licenses_calls("save")), len(_PLATFORMS))

    def test_a_relative_prebuilt_go_licenses_is_found_from_the_module_directory(self):
        self._commit_module_and_tag()
        create_mock_go_binary(self.bin_dir)
        relative = os.path.relpath(self.bin_dir / "mock-go-licenses", self.repo_dir)
        self.assertFalse(os.path.isabs(relative))

        proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"GO_LICENSES_BIN": relative})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self._go_licenses_calls("save")), len(_PLATFORMS))

    def test_a_prebuilt_go_licenses_that_is_not_there_fails_the_script(self):
        # Without k8s-api-proxy every later failure is a warning, so the exit is this check's.
        self._commit_module_and_tag(with_mcp=True, with_proxy=False)
        missing = self.bin_dir / "no-such-go-licenses"

        for value in (str(missing), "no-such-dir/go-licenses", str(self.bin_dir)):
            with self.subTest(value=value):
                proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"GO_LICENSES_BIN": value})
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn("::warning::", proc.stdout)
                self.assertFalse(any(self.dist.iterdir()))
        proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"GO_LICENSES_BIN": str(missing)})
        self.assertIn(f"GO_LICENSES_BIN '{missing}' is not an executable file", proc.stderr)

    def test_notices_are_collected_from_the_release_commit_not_the_working_tree(self):
        self._commit_module_and_tag(with_mcp=True)

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self._go_licenses_calls("check") + self._go_licenses_calls("save")
        self.assertTrue(calls)
        for line in calls:
            cwd = line.rsplit(" cwd=", 1)[1]
            self.assertFalse(cwd.startswith(str(self.repo_dir)), line)
            self.assertIn(pathlib.Path(cwd).name, ("k8s-api-proxy", "a2a"), line)

    def _assert_a_failed_go_licenses_build_fails_the_script(self):
        proc = self._run([MOCK_TARGET_RELEASE_TAG], fail_build_matching=f"*{GO_LICENSES_PACKAGE}")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("go build failed for go-licenses", proc.stderr)
        self.assertNotIn("::warning::", proc.stdout)
        self.assertFalse(any(self.dist.iterdir()))

    def test_a_failed_go_licenses_build_fails_the_script(self):
        self._commit_module_and_tag(with_mcp=True)
        self._assert_a_failed_go_licenses_build_fails_the_script()

    def test_a_failed_go_licenses_build_fails_the_script_with_only_the_optional_binary(self):
        # Every later failure would be a warning here, so the exit is the build's own.
        self._commit_module_and_tag(with_mcp=True, with_proxy=False)
        self._assert_a_failed_go_licenses_build_fails_the_script()

    def test_a_license_that_is_not_allowed_fails_k8s_api_proxy(self):
        self._commit_module_and_tag(with_mcp=True)

        # The second platform, after the first has written its archive.
        proc = self._run([MOCK_TARGET_RELEASE_TAG], fail_license_matching="linux/arm64*check*./cmd/k8s-api-proxy*")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Not allowed license", proc.stderr)
        self.assertIn("collecting the license notices failed for k8s-api-proxy on linux/arm64", proc.stderr)
        self.assertNotIn("::warning::", proc.stdout)
        self.assertEqual(sorted(p.name for p in self.dist.iterdir()), [f"{_archive_name('linux/amd64')}.tar.gz"])
        self.assertEqual(self._go_licenses_calls("save"), self._go_licenses_calls("save")[:1])

    def test_a_license_that_is_not_allowed_leaves_the_release_without_kube_agents_mcp(self):
        self._commit_module_and_tag(with_mcp=True)
        self._seed_dist()

        # The last platform, after the others have written their archives.
        proc = self._run([MOCK_TARGET_RELEASE_TAG], fail_license_matching=f"linux/arm64*check*./cmd/{_MCP}*")
        self._assert_kube_agents_mcp_left_out(proc, "linux/arm64 license notices")
        self.assertIn(f"collecting the license notices failed for {_MCP} on linux/arm64", proc.stderr)

    def test_kube_agents_mcp_ships_no_windows_archive_yet(self):
        self._commit_module_and_tag(with_mcp=True)

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("GOOS=windows", self._go_log())
        self.assertEqual(list(self.dist.glob("*windows*")), [])

    def test_kube_agents_mcp_for_windows_is_a_zip_holding_an_exe(self):
        self._commit_module_and_tag(with_mcp=True)

        proc = self._run([MOCK_TARGET_RELEASE_TAG], script=self._script_with_windows())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        built = sorted(p.name for p in self.dist.iterdir())
        self.assertEqual(built, sorted(_proxy_archive_files() + _mcp_archive_files() + [_mcp_archive_file(_WINDOWS)]))
        windows_build = [line for line in self._go_log().splitlines() if "GOOS=windows" in line and " go build " in line]
        self.assertEqual(len(windows_build), 1)
        self.assertIn(f"/{_archive_name(_WINDOWS, _MCP)}/{_MCP}.exe ", windows_build[0])
        root = _archive_name(_WINDOWS, _MCP)
        with zipfile.ZipFile(self.dist / f"{root}.zip") as archive:
            names = sorted(archive.namelist())
            expected = [f"{root}/", f"{root}/{_MCP}.exe", f"{root}/LICENSE", f"{root}/README.md"]
            expected += [f"{root}/{name}/" for name in _NOTICE_DIRS] + [f"{root}/{name}" for name in _NOTICE_FILES]
            self.assertEqual(names, sorted(expected))
            self.assertIn("windows/amd64", archive.read(f"{root}/{_MCP}.exe").decode())
            self.assertEqual(archive.read(f"{root}/README.md").decode(), _ROOT_README)
            self.assertEqual(archive.read(f"{root}/LICENSE").decode(), _LICENSE_AT_RELEASE)
            self.assertEqual(
                archive.read(f"{root}/{_NOTICES_DIR}/third_party/{MOCK_DEPENDENCY_MODULE}/LICENSE").decode(),
                "license of a windows/amd64 dependency\n",
            )

    def test_kube_agents_mcp_builds_like_k8s_api_proxy(self):
        self._commit_module_and_tag(with_mcp=True)

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        builds = [line for line in self._go_log().splitlines() if " go build " in line]
        proxy_builds = [line for line in builds if "./cmd/k8s-api-proxy" in line]
        mcp_builds = [line for line in builds if f"./cmd/{_MCP}" in line]
        self.assertEqual(len(proxy_builds), len(_PLATFORMS))
        self.assertEqual(len(mcp_builds), len(_MCP_PLATFORMS))
        for line, platform in zip(mcp_builds, _MCP_PLATFORMS):
            goos, goarch = platform.split("/")
            self.assertIn(f"GOOS={goos} GOARCH={goarch} CGO_ENABLED=0 GOFLAGS=-mod=readonly GOTOOLCHAIN=local", line)
            self.assertIn("-trimpath", line)
            self.assertIn(f"-ldflags=-s -w -X main.version={MOCK_TARGET_RELEASE_TAG}", line)
            self.assertIn(f"/{_archive_name(platform, _MCP)}/{_MCP} ", line)

    def test_builds_kube_agents_mcp_without_k8s_api_proxy(self):
        self._commit_module_and_tag(with_mcp=True, with_proxy=False)

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(p.name for p in self.dist.iterdir()), _mcp_archive_files())

    def _assert_kube_agents_mcp_left_out(self, proc, platform):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        warnings = [line for line in proc.stdout.splitlines() if line.startswith("::warning::")]
        self.assertEqual(len(warnings), 1, proc.stdout)
        self.assertIn(_MCP, warnings[0])
        # In its brackets: the step alone, and not a longer step that starts with it.
        self.assertIn(f"({platform})", warnings[0])
        built = sorted(p.name for p in self.dist.iterdir())
        self.assertEqual(built, sorted(_proxy_archive_files() + ["bundle.tar.gz"]))

    def _seed_dist(self):
        # Another asset already staged, as package_release_bundle.sh stages the bundle.
        self.dist.mkdir()
        (self.dist / "bundle.tar.gz").write_text("bundle\n")

    def test_a_failed_kube_agents_mcp_build_leaves_the_release_without_it(self):
        self._commit_module_and_tag(with_mcp=True)
        self._seed_dist()

        # The last platform fails, after the others have written their archives.
        proc = self._run([MOCK_TARGET_RELEASE_TAG], fail_build_matching=f"linux/arm64*./cmd/{_MCP}*")
        self._assert_kube_agents_mcp_left_out(proc, "linux/arm64")

    def test_a_failed_kube_agents_mcp_archive_leaves_the_release_without_it(self):
        self._commit_module_and_tag(with_mcp=True)
        self._seed_dist()
        (self.bin_dir / "zip").unlink(missing_ok=True)

        # Only the Windows archive needs zip, so the archive fails after the others are written.
        proc = self._run([MOCK_TARGET_RELEASE_TAG], script=self._script_with_windows())
        self._assert_kube_agents_mcp_left_out(proc, _WINDOWS)

    def test_a_failed_kube_agents_mcp_tar_leaves_the_release_without_it(self):
        self._commit_module_and_tag(with_mcp=True)
        self._seed_dist()
        create_mock_tar_binary(self.bin_dir, f"*-czf*{_archive_name('linux/amd64', _MCP)}.tar.gz*")

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self._assert_kube_agents_mcp_left_out(proc, "linux/amd64")

    def test_a_failed_k8s_api_proxy_tar_fails_the_script(self):
        self._commit_module_and_tag(with_mcp=True)
        create_mock_tar_binary(self.bin_dir, f"*-czf*{_archive_name('darwin/amd64')}.tar.gz*")

        proc = self._run([MOCK_TARGET_RELEASE_TAG])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"mock tar: failing -czf {self.dist}/{_archive_name('darwin/amd64')}.tar.gz", proc.stderr)
        self.assertNotIn("::warning::", proc.stdout)
        self.assertNotIn(f"./cmd/{_MCP}", self._go_log())

    def test_a_dropped_kube_agents_mcp_is_in_the_job_summary(self):
        self._commit_module_and_tag(with_mcp=True)
        summary = pathlib.Path(self.repo_dir).parent / "step-summary.md"
        summary.write_text("earlier step\n")

        proc = self._run(
            [MOCK_TARGET_RELEASE_TAG],
            env={"GITHUB_STEP_SUMMARY": str(summary)},
            fail_build_matching=f"linux/arm64*./cmd/{_MCP}*",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        warning = next(line for line in proc.stdout.splitlines() if line.startswith("::warning::"))
        lines = summary.read_text().splitlines()
        self.assertEqual(lines[0], "earlier step")
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(lines[1].endswith(warning.removeprefix("::warning::")), lines[1])
        self.assertIn("linux/arm64", lines[1])

    def test_a_clean_run_leaves_the_job_summary_alone(self):
        self._commit_module_and_tag(with_mcp=True)
        summary = pathlib.Path(self.repo_dir).parent / "step-summary.md"
        summary.write_text("earlier step\n")

        proc = self._run([MOCK_TARGET_RELEASE_TAG], env={"GITHUB_STEP_SUMMARY": str(summary)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(summary.read_text(), "earlier step\n")

    def test_a_failed_k8s_api_proxy_build_still_fails_beside_kube_agents_mcp(self):
        self._commit_module_and_tag(with_mcp=True)

        proc = self._run([MOCK_TARGET_RELEASE_TAG], fail_build_matching="linux/arm64*./cmd/k8s-api-proxy*")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("go build failed for k8s-api-proxy on linux/arm64", proc.stderr)


_RELEASE_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "release-publish.yml"
_GO_VERSION_FILE = re.compile(r'^\s*go-version-file:\s*"?([^"\s]+)"?\s*$', re.MULTILINE)
_GO_DIRECTIVE = re.compile(r"^go\s+(\S+)\s*$", re.MULTILINE)


def _version_tuple(version):
    return tuple(int(part) for part in version.split("."))


def _go_directive(go_mod):
    match = _GO_DIRECTIVE.search((_REPO_ROOT / go_mod).read_text())
    if match is None:
        raise AssertionError(f"{go_mod} has no go directive")
    return match.group(1)


class ReleaseGoToolchainParityTest(unittest.TestCase):
    """The bridge builds with the Go the release workflow installs for k8s-api-proxy.

    build_release_binaries.sh runs with GOTOOLCHAIN=local, so an a2a/go.mod
    asking for a newer Go than that fails the kube-agents-mcp build, which is
    optional: the release would publish without the bridge and only warn.
    """

    def test_go_licenses_go_directive_is_within_the_release_toolchain(self):
        # go-licenses is built with the same GOTOOLCHAIN=local, and no archive
        # is built without it: a newer directive would fail the publish run.
        proxy, tool = _go_directive("k8s-api-proxy/go.mod"), _go_directive("hack/licenses/go.mod")
        self.assertLessEqual(
            _version_tuple(tool),
            _version_tuple(proxy),
            f"hack/licenses/go.mod says go {tool} but k8s-api-proxy/go.mod, which the release workflow installs Go from, says go {proxy}. "
            "The release binaries build go-licenses with GOTOOLCHAIN=local, so a newer directive there fails the release's bundle step.",
        )

    def test_a2a_go_directive_matches_the_release_toolchain(self):
        workflow = _RELEASE_WORKFLOW.read_text()
        files = _GO_VERSION_FILE.findall(workflow)
        self.assertEqual(files, ["k8s-api-proxy/go.mod"], f"go-version-file in {_RELEASE_WORKFLOW.relative_to(_REPO_ROOT)}")
        line = next(n for n, text in enumerate(workflow.splitlines(), 1) if "go-version-file:" in text)
        proxy, bridge = _go_directive("k8s-api-proxy/go.mod"), _go_directive("a2a/go.mod")
        self.assertEqual(
            bridge,
            proxy,
            f"a2a/go.mod says go {bridge} but k8s-api-proxy/go.mod says go {proxy}. "
            f".github/workflows/release-publish.yml:{line} installs Go from k8s-api-proxy/go.mod "
            "and the release binaries build with GOTOOLCHAIN=local, so a differing a2a directive "
            "drops the kube-agents-mcp archives from the release with only a warning. "
            "Move both directives together.",
        )


if __name__ == "__main__":
    unittest.main()
