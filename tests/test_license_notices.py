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
"""
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_TOOL_DIR = REPO_ROOT / "hack" / "licenses"
_PIN = re.compile(r"^\s*github\.com/google/go-licenses/v2\s+(v\S+)", re.MULTILINE)
# The lowest version of each module the go-licenses binary may link: govulncheck
# reported GO-2026-5970 (golang.org/x/text, reachable) and module-level
# vulnerabilities in golang.org/x/net and golang.org/x/mod below these. A later
# dependency update may raise a requirement and must not lower one.
_VULNERABILITY_FLOORS = {
    "golang.org/x/mod": (0, 43, 0),
    "golang.org/x/net": (0, 63, 0),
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
_KNOWN_A2A_IMAGES = ("authcallout", "console", "dispatcher", "gateway", "hermes-bridge", "teams-inbound", "tools", "verifier", "web-console")
#: Built from the repository root, so it runs hack/licenses/notices.sh instead.
_ROOT_CONTEXT = ("a2a/Dockerfile.worker",)
#: Copies of the root LICENSE that a build context without the root needs.
_LICENSE_COPIES = ("a2a/LICENSE", "k8s-operator/LICENSE")
#: Images built from a module root outside a2a/, which the glob doesn't reach.
_OTHER_MODULE_CONTEXT = ("k8s-operator/Dockerfile",)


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


if __name__ == "__main__":
    unittest.main()
