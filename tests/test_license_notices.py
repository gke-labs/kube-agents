"""The license notices the images ship stay on one go-licenses and one LICENSE.

Images built from the repository root run hack/licenses/notices.sh, which
builds go-licenses from hack/licenses/go.mod. Images built from the a2a/
module root cannot reach that directory, so each installs go-licenses at
`ARG GO_LICENSES_VERSION` in its own build stage and copies a2a/LICENSE into
the image. Held here: every such ARG default is the version hack/licenses/go.mod
pins, each image built from a2a/ still has the step, and a2a/LICENSE is the
root LICENSE byte for byte.
"""
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_TOOL_MOD = REPO_ROOT / "hack" / "licenses" / "go.mod"
_PIN = re.compile(r"^\s*github\.com/google/go-licenses/v2\s+(v\S+)", re.MULTILINE)
_ARG = re.compile(r"^ARG GO_LICENSES_VERSION=(\S+)\s*$", re.MULTILINE)
#: The images built from the a2a/ module root, each of which ships notices.
_A2A_CONTEXT_DOCKERFILES = tuple(
    f"a2a/Dockerfile.{name}"
    for name in (
        "authcallout",
        "console",
        "dispatcher",
        "gateway",
        "hermes-bridge",
        "teams-inbound",
        "verifier",
        "web-console",
    )
)
#: Copies of the root LICENSE that a build context without the root needs.
_LICENSE_COPIES = ("a2a/LICENSE",)


def _pinned_version() -> str:
    match = _PIN.search(_TOOL_MOD.read_text())
    if not match:
        raise AssertionError(f"{_TOOL_MOD.relative_to(REPO_ROOT)} pins no github.com/google/go-licenses/v2")
    return match.group(1)


class LicenseNoticesTest(unittest.TestCase):
    def test_every_go_licenses_arg_is_the_pinned_version(self):
        pinned = _pinned_version()
        found = 0
        for path in REPO_ROOT.rglob("Dockerfile*"):
            if any(part in ("node_modules", ".claude", ".git") for part in path.parts) or not path.is_file():
                continue
            for value in _ARG.findall(path.read_text(errors="replace")):
                found += 1
                with self.subTest(dockerfile=str(path.relative_to(REPO_ROOT))):
                    self.assertEqual(value, pinned, "ARG GO_LICENSES_VERSION is not hack/licenses/go.mod's go-licenses version")
        self.assertGreater(found, 0, "no Dockerfile declares ARG GO_LICENSES_VERSION")

    def test_each_image_built_from_a2a_ships_notices(self):
        for rel in _A2A_CONTEXT_DOCKERFILES:
            with self.subTest(dockerfile=rel):
                text = (REPO_ROOT / rel).read_text()
                self.assertRegex(text, _ARG, "no ARG GO_LICENSES_VERSION")
                self.assertIn("go-licenses save", text)
                self.assertIn("COPY --from=build /out/licenses/ /usr/share/licenses/kube-agents/", text)

    def test_license_copies_match_the_root_license(self):
        root = (REPO_ROOT / "LICENSE").read_bytes()
        for rel in _LICENSE_COPIES:
            with self.subTest(copy=rel):
                self.assertEqual((REPO_ROOT / rel).read_bytes(), root, f"{rel} differs from the root LICENSE")


if __name__ == "__main__":
    unittest.main()
