"""The helper scripts' leeway tools image (a2a/Dockerfile.tools-leeway, #5622).

It ships a binary built elsewhere, so what the Dockerfile checks before the
binary reaches /files is the whole of its supply-chain story: the release's
checksums file verified against its sigstore bundle, signed by the release
workflow at this version's tag; the tarball against that file and against a
pinned SHA256; cosign itself pinned. And its leeway pins are the sandbox's,
which ships the same binary, so a bump can't move one and leave the other.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_TOOLS = _REPO / "a2a" / "Dockerfile.tools-leeway"
_SANDBOX = _REPO / "deploy" / "sandbox" / "Dockerfile"
_IGNORE = _REPO / "a2a" / "Dockerfile.tools-leeway.dockerignore"
_THIRD_PARTY = _REPO / "agents" / "helpers" / "tools" / "leeway" / "third_party"


def _arg(text: str, name: str) -> str:
    found = re.findall(rf"^ARG {name}=(\S+)$", text, flags=re.M)
    if len(found) != 1:
        raise AssertionError(f"expected one ARG {name} default, found {found}")
    return found[0]


class TheToolsImageVerifiesWhatItShips(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _TOOLS.read_text(encoding="utf-8")
        # The RUN steps, joined across continuation lines.
        self.run = re.sub(r"\\\n\s*", " ", self.text)

    def test_the_leeway_pins_are_the_sandboxs(self) -> None:
        sandbox = _SANDBOX.read_text(encoding="utf-8")
        for name in ("LEEWAY_VERSION", "LEEWAY_SHA256_AMD64", "LEEWAY_SHA256_ARM64"):
            with self.subTest(arg=name):
                self.assertEqual(_arg(self.text, name), _arg(sandbox, name))

    def test_the_signer_is_the_release_workflow_at_this_versions_tag(self) -> None:
        version = _arg(self.text, "LEEWAY_VERSION")
        self.assertEqual(
            _arg(self.text, "LEEWAY_SIGNER"),
            f"https://github.com/go-steer/leeway/.github/workflows/release-images.yml@refs/tags/v{version}",
        )

    def test_each_check_runs_before_the_binary_is_placed(self) -> None:
        steps = [
            'echo "${cosign_sha}  cosign" | sha256sum -c -',
            './cosign verify-blob --offline --bundle "${sums}.sigstore.json"',
            '--certificate-identity "${LEEWAY_SIGNER}"',
            "--certificate-oidc-issuer https://token.actions.githubusercontent.com",
            'grep -E "^[0-9a-f]{64}  ${tarball}\\$" "${sums}" | sha256sum -c -',
            'echo "${leeway_sha}  ${tarball}" | sha256sum -c -',
            'tar -xzf "${tarball}" --no-same-owner -C /files/bin leeway',
        ]
        positions = []
        for step in steps:
            with self.subTest(step=step):
                self.assertIn(step, self.run)
            positions.append(self.run.find(step))
        self.assertEqual(positions, sorted(positions), "a check runs after the binary is placed, or out of order")
        # A failed check stops the build: the step runs under set -e.
        self.assertIn("RUN set -eu;", self.run)

    def test_cosign_and_both_architectures_are_pinned(self) -> None:
        for name in ("COSIGN_VERSION", "COSIGN_SHA256_AMD64", "COSIGN_SHA256_ARM64", "LEEWAY_SHA256_AMD64", "LEEWAY_SHA256_ARM64"):
            with self.subTest(arg=name):
                value = _arg(self.text, name)
                if name.endswith("_VERSION"):
                    self.assertRegex(value, r"^\d+\.\d+\.\d+$")
                else:
                    self.assertRegex(value, r"^[0-9a-f]{64}$")

    def test_only_the_payload_reaches_the_runtime_image(self) -> None:
        stages = re.findall(r"^FROM .*$", self.text, flags=re.M)
        self.assertEqual(len(stages), 2)
        runtime = self.text.rsplit(stages[1], 1)[1]
        self.assertEqual([line for line in runtime.splitlines() if line.strip()], ["COPY --from=fetch /files/ /files/"])


class TheToolsImageShipsTheModulesNotices(unittest.TestCase):
    # The binary's Go modules' licence texts and NOTICEs, and Go's own, ship
    # beside leeway's LICENSE; nothing else of the context reaches the image.

    def test_only_third_party_is_in_the_build_context(self) -> None:
        rules = [line for line in _IGNORE.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
        self.assertEqual(rules, ["*", "!third_party"])

    def test_the_fetch_stage_copies_them_under_the_licenses_dir(self) -> None:
        text = _TOOLS.read_text(encoding="utf-8")
        fetch = text.rsplit(re.findall(r"^FROM .*$", text, flags=re.M)[1], 1)[0]
        self.assertIn("COPY third_party/ /files/share/licenses/leeway/third_party/", fetch.splitlines())

    def test_they_were_generated_from_the_pinned_version(self) -> None:
        # A leeway bump that doesn't regenerate them fails here, not in a
        # shipped image with the old version's texts.
        readme = (_THIRD_PARTY.parent / "README.md").read_text(encoding="utf-8")
        generated = re.findall(r"^Notices generated from leeway v(\S+)\.$", readme, flags=re.M)
        self.assertEqual(generated, [_arg(_TOOLS.read_text(encoding="utf-8"), "LEEWAY_VERSION")])

    def test_every_module_dir_has_a_licence_and_go_has_its_own(self) -> None:
        self.assertTrue((_THIRD_PARTY / "go" / "LICENSE").is_file())
        self.assertTrue((_THIRD_PARTY / "go" / "PATENTS").is_file())
        leaves = {f.parent for f in _THIRD_PARTY.rglob("*") if f.is_file()}
        self.assertGreater(len(leaves), 50)
        for leaf in sorted(leaves):
            with self.subTest(module=str(leaf.relative_to(_THIRD_PARTY))):
                self.assertTrue(any(f.name.upper().startswith(("LICENSE", "COPYING", "LICENCE")) for f in leaf.iterdir()))


if __name__ == "__main__":
    unittest.main()
