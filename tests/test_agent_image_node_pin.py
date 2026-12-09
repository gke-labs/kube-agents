"""The agent images ship a Node at or above the release that fixed their last finding.

The Hermes image brings one Node binary, /usr/local/bin/node, and the pinned
Hermes ships 26.5.1, which has a Critical finding (CVE-2026-111497, fixed in
26.12.1). The Hermes pin does not move for it, so the `hermes-cleaned` stage of
deploy/docker/Dockerfile replaces the binary with the one of a pinned release
from nodejs.org. That stage is not shipped: `agent-base` copies its tree in as
one layer, so no layer of a pushed image holds the old binary.

These tests read the Dockerfile as instructions and hold:

- `NODE_VERSION` is a release, at or above the floor below;
- there is one sha256 for each platform, and the two differ;
- `hermes-cleaned` downloads the archive of that version from nodejs.org,
  checks the download against the digest before it extracts `bin/node`, and
  then compares the version of the binary with the pin outside the condition,
  so the comparison also runs when the stage keeps the Node Hermes ships;
- no shipped stage downloads a Node of its own, which would leave the binary
  under it in a layer.

Nothing bumps the pin: Dependabot has no view of an `ARG`. Raise `_FLOOR` when
a finding needs a newer release, so that the pin cannot go back below it.

Each check also runs against a changed copy of the Dockerfile that breaks it.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from test_agent_image_npm_layers import _stages

_DOCKERFILE = Path(__file__).resolve().parents[1] / "deploy" / "docker" / "Dockerfile"

# The first Node 26 release without CVE-2026-111497.
_FLOOR = (26, 12, 1)

_STAGE = "hermes-cleaned"
_SHIPPED = ("agent-base", "platform")
_VERSION_ARG = "NODE_VERSION"
_DIGEST_ARGS = ("NODE_SHA256_AMD64", "NODE_SHA256_ARM64")
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_DIGEST = re.compile(r"[0-9a-f]{64}")

_ARCHIVE = "/tmp/node.tar.xz"
_DOWNLOAD = (
    f'-o {_ARCHIVE} "https://nodejs.org/dist/v${{NODE_VERSION}}/'
    'node-v${NODE_VERSION}-linux-${node_arch}.tar.xz"'
)
_VERIFY = f"printf '%s  %s\\n' \"${{node_sha}}\" {_ARCHIVE} | sha256sum -c -;"
_EXTRACT = (
    f"tar -C /usr/local/bin --strip-components=2 --no-same-owner -xJf {_ARCHIVE} "
    '"node-v${NODE_VERSION}-linux-${node_arch}/bin/node";'
)
_COMPARE = 'at_least "$(/usr/local/bin/node --version | cut -c2-)" "${NODE_VERSION}";'
_DIGEST_CASES = (
    'amd64) node_arch=x64; node_sha="${NODE_SHA256_AMD64}" ;;',
    'arm64) node_arch=arm64; node_sha="${NODE_SHA256_ARM64}" ;;',
)
_NODE_SOURCE = "nodejs.org"


def _args(stage: list[str]) -> dict[str, str]:
    """The `ARG NAME=default` lines of a stage."""
    found: dict[str, str] = {}
    for instruction in stage:
        match = re.fullmatch(r"ARG\s+([A-Za-z0-9_]+)=(\S*)", instruction)
        if match:
            found[match.group(1)] = match.group(2)
    return found


def problems(text: str) -> list[str]:
    found: list[str] = []
    stages = _stages(text)
    stage = stages.get(_STAGE, [])
    args = _args(stage)

    release = _RELEASE.fullmatch(args.get(_VERSION_ARG, ""))
    if not release:
        found.append(f"{_STAGE} has no {_VERSION_ARG} that is a release")
    elif tuple(int(part) for part in release.groups()) < _FLOOR:
        found.append(f"{_VERSION_ARG} is below the floor: {release.group(0)}")

    digests = [args.get(name, "") for name in _DIGEST_ARGS]
    for name, digest in zip(_DIGEST_ARGS, digests):
        if not _DIGEST.fullmatch(digest):
            found.append(f"{name} is not a sha256")
    if digests[0] == digests[1]:
        found.append("the two platforms have the same sha256")

    runs = [i for i in stage if i.startswith("RUN") and _NODE_SOURCE in i]
    if len(runs) != 1:
        found.append(f"{_STAGE} does not download Node in one RUN")
        return found
    run = re.sub(r"\s+", " ", runs[0])

    for case in _DIGEST_CASES:
        if case not in run:
            found.append(f"{_STAGE} does not take the digest of a platform: {case}")
    steps = (re.sub(r"\s+", " ", part) for part in (_DOWNLOAD, _VERIFY, _EXTRACT))
    places = [run.find(step) for step in steps]
    if -1 in places or places != sorted(places):
        found.append(f"{_STAGE} does not download, check and then extract bin/node")
    # The comparison inside the `if` decides whether to download. The one
    # after the `fi` fails the build, whichever Node the stage ends with.
    end = run.find("fi;", max(places))
    if max(places) == -1 or end == -1 or _COMPARE not in run[end:]:
        found.append(f"{_STAGE} does not compare the Node it ends with to the pin")

    for name in _SHIPPED:
        if any(_NODE_SOURCE in i for i in stages.get(name, [])):
            found.append(f"{name} downloads a Node of its own")
    return found


class AgentImageNodePinTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _DOCKERFILE.read_text()

    def _changed(self, old: str, new: str, count: int = 1) -> str:
        changed = self.text.replace(old, new, count)
        self.assertNotEqual(changed, self.text, old)
        return changed

    def _pin(self) -> str:
        match = re.search(r"^ARG NODE_VERSION=(\S+)$", self.text, re.MULTILINE)
        self.assertIsNotNone(match)
        return match.group(0)

    def test_the_dockerfile_pins_a_node_at_or_above_the_floor(self) -> None:
        self.assertEqual([], problems(self.text))

    def test_a_pin_below_the_floor_is_caught(self) -> None:
        for version in ("26.5.1", "26.12.0", "24.99.9"):
            with self.subTest(version=version):
                changed = self._changed(self._pin(), f"ARG NODE_VERSION={version}")
                self.assertIn(
                    f"NODE_VERSION is below the floor: {version}", problems(changed)
                )

    def test_versions_are_compared_as_numbers(self) -> None:
        changed = self._changed(self._pin(), "ARG NODE_VERSION=26.100.0")
        self.assertEqual([], problems(changed))

    def test_a_pin_that_is_not_a_release_is_caught(self) -> None:
        for value in ("26", "lts", "26.15.0-rc.1", ""):
            with self.subTest(value=value):
                changed = self._changed(self._pin(), f"ARG NODE_VERSION={value}")
                self.assertIn(
                    "hermes-cleaned has no NODE_VERSION that is a release",
                    problems(changed),
                )

    def test_a_missing_or_copied_digest_is_caught(self) -> None:
        amd64 = re.search(r"^ARG NODE_SHA256_AMD64=(\S+)$", self.text, re.MULTILINE)
        arm64 = re.search(r"^ARG NODE_SHA256_ARM64=(\S+)$", self.text, re.MULTILINE)
        self.assertIsNotNone(amd64)
        self.assertIsNotNone(arm64)
        short = self._changed(amd64.group(0), "ARG NODE_SHA256_AMD64=abc123")
        self.assertIn("NODE_SHA256_AMD64 is not a sha256", problems(short))
        copied = self._changed(arm64.group(1), amd64.group(1))
        self.assertIn("the two platforms have the same sha256", problems(copied))

    def test_a_digest_of_the_other_platform_is_caught(self) -> None:
        changed = self._changed(
            'node_arch=arm64; node_sha="${NODE_SHA256_ARM64}"',
            'node_arch=arm64; node_sha="${NODE_SHA256_AMD64}"',
        )
        self.assertTrue(
            any("does not take the digest" in p for p in problems(changed)),
            problems(changed),
        )

    def test_a_download_that_is_not_checked_is_caught(self) -> None:
        for old, new in (
            ('"${node_sha}" /tmp/node.tar.xz | sha256sum -c -; \\\n', "true; \\\n"),
            ("/tmp/node.tar.xz | sha256sum -c -;", "/tmp/node.tar.xz | sha256sum;"),
        ):
            with self.subTest(new=new):
                self.assertIn(
                    "hermes-cleaned does not download, check and then extract bin/node",
                    problems(self._changed(old, new)),
                )

    def test_a_wider_extract_is_caught(self) -> None:
        changed = self._changed(
            '--strip-components=2 --no-same-owner -xJf /tmp/node.tar.xz "node-v${NODE_VERSION}-linux-${node_arch}/bin/node"',
            "--strip-components=1 --no-same-owner -xJf /tmp/node.tar.xz",
        )
        self.assertIn(
            "hermes-cleaned does not download, check and then extract bin/node",
            problems(changed),
        )

    def test_a_dropped_version_comparison_is_caught(self) -> None:
        line = f"    {_COMPARE} \\\n"
        self.assertIn(line, self.text)
        self.assertIn(
            "hermes-cleaned does not compare the Node it ends with to the pin",
            problems(self._changed(line, "")),
        )

    def test_a_dropped_replacement_is_caught(self) -> None:
        changed = self._changed("https://nodejs.org/dist/", "https://example.com/")
        self.assertIn(
            "hermes-cleaned does not download Node in one RUN", problems(changed)
        )

    def test_a_download_in_a_shipped_stage_is_caught(self) -> None:
        platform = "FROM agent-base AS platform\n"
        run = "RUN curl -fsSL -o /tmp/n.tar.xz https://nodejs.org/dist/v26.15.0/node-v26.15.0-linux-x64.tar.xz\n"
        changed = self._changed(platform, platform + run)
        self.assertIn("platform downloads a Node of its own", problems(changed))


if __name__ == "__main__":
    unittest.main()
