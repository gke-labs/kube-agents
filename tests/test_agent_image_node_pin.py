"""The agent images ship a Node at or above the release that fixed their last finding.

The Hermes image brings one Node binary, /usr/local/bin/node, and the pinned
Hermes ships 26.5.1, which has two Critical findings (CVE-2026-111497, fixed in
26.12.1, and CVE-2026-143945, fixed in 26.15.1). The Hermes pin does not move
for them, so the `hermes-cleaned` stage of deploy/docker/Dockerfile replaces
the binary with the one of a pinned release from nodejs.org. That stage is not
shipped: `agent-base` copies its tree in as one layer, so no layer of a pushed
image holds the old binary.

These tests read the Dockerfile as instructions and hold:

- `NODE_VERSION` is a release, at or above the floor below;
- there is one sha256 for each platform, and the two differ;
- `hermes-cleaned` reads the floor in three ways: met, older, and a version
  it cannot compare, which fails the build and replaces nothing;
- for an older Node it downloads the archive of the pin from nodejs.org,
  checks the download against the digest, extracts `bin/node` and the
  archive's LICENSE (to /usr/share/licenses/node), and removes the archive, in
  that order, then checks that the licence text is there;
- after that it checks that the archive is gone and compares the version of
  the binary with the pin outside the condition, so the comparison also runs
  when the stage keeps the Node Hermes ships;
- the RUN ends with the removal of /tmp/node-compile-cache and a check that it
  is absent, so the cache of Hermes' build and of this one's npm runs does not
  reach the copy;
- no shipped stage brings a Node of its own (a download, a package, a `COPY`
  of the binary), which would leave the binary under it in a layer.

Nothing bumps the pin: Dependabot has no view of an `ARG`. Raise `_FLOOR` when
a finding needs a newer release, so that the pin cannot go back below it.
Delete this file with the pin, when the Hermes image ships the floor itself.

Each check also runs against a changed copy of the Dockerfile that breaks it.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from test_agent_image_npm_layers import _stages

_DOCKERFILE = Path(__file__).resolve().parents[1] / "deploy" / "docker" / "Dockerfile"

# The first Node 26 release without CVE-2026-143945.
_FLOOR = (26, 15, 1)

_STAGE = "hermes-cleaned"
_SHIPPED = ("agent-base", "platform")
_VERSION_ARG = "NODE_VERSION"
_DIGEST_ARGS = ("NODE_SHA256_AMD64", "NODE_SHA256_ARM64")
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_DIGEST = re.compile(r"[0-9a-f]{64}")

_ARCHIVE = "/tmp/node.tar.xz"
_MEMBER = "node-v${NODE_VERSION}-linux-${node_arch}"
_LICENCE = "/usr/share/licenses/node/LICENSE"
_CACHE = "/tmp/node-compile-cache"
_DOWNLOAD = (
    f'-o {_ARCHIVE} "https://nodejs.org/dist/v${{NODE_VERSION}}/{_MEMBER}.tar.xz";'
)
_VERIFY = f"printf '%s  %s\\n' \"${{node_sha}}\" {_ARCHIVE} | sha256sum -c -;"
_EXTRACT = (
    f"tar -C /usr/local/bin --strip-components=2 --no-same-owner -xJf {_ARCHIVE} "
    f'"{_MEMBER}/bin/node";'
)
_EXTRACT_LICENCE = (
    "tar -C /usr/share/licenses/node --strip-components=1 --no-same-owner "
    f'-xJf {_ARCHIVE} "{_MEMBER}/LICENSE";'
)
_REMOVE = f"rm -f {_ARCHIVE};"
_LICENCE_CHECK = f"test -s {_LICENCE};"
# The steps of the replacement, in the order the RUN must have them.
_STEPS = (_DOWNLOAD, _VERIFY, _EXTRACT, _EXTRACT_LICENCE, _REMOVE, _LICENCE_CHECK)
_VERSION_READ = '"$(/usr/local/bin/node --version | cut -c2-)" "${NODE_VERSION}"'
# The three-way read of the floor: 0 keeps the Node, 1 replaces it, and any
# other code (a version that cannot be compared) fails the build.
_FLOOR_READ = f"node_floor=0; at_least {_VERSION_READ} || node_floor=$?;"
_FLOOR_CASE = 'case "${node_floor}" in 0) ;; 1) curl '
_UNREADABLE = re.compile(r";; \*\) echo [^;]*>&2; exit 1 ;; esac;")
_ARCHIVE_GONE = f"test ! -e {_ARCHIVE};"
_COMPARE = f"at_least {_VERSION_READ};"
_CACHE_END = f"rm -rf {_CACHE}; test ! -e {_CACHE}"
_DIGEST_CASES = (
    'amd64) node_arch=x64; node_sha="${NODE_SHA256_AMD64}" ;;',
    'arm64) node_arch=arm64; node_sha="${NODE_SHA256_ARM64}" ;;',
)
_NODE_SOURCE = "nodejs.org"

# What brings a Node into a shipped stage. A RUN there may run `node`; it may
# not name the binary's path, a release archive, the download host or the
# Debian package. A COPY or ADD may not name the binary or a Node image.
_RUN_BRINGS = re.compile(
    r"nodejs\.org|node-v[0-9$]|bin/node(?:js)?\b"
    r"|apt(?:-get)?\s[^;&|]*\binstall\b[^;&|]*\snodejs\b"
)
_NODE_IMAGE = re.compile(r"--from=(?:\S*/)?node(?:[:@]\S*)?(?:\s|$)")
_NODE_PATH = re.compile(r"(?:^|/)node(?:js)?/?$")


def _spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _args(stage: list[str]) -> dict[str, str]:
    """The `ARG NAME=default` lines of a stage."""
    found: dict[str, str] = {}
    for instruction in stage:
        match = re.fullmatch(r"ARG\s+([A-Za-z0-9_]+)=(\S*)", instruction)
        if match:
            found[match.group(1)] = match.group(2)
    return found


def _brings_node(instruction: str) -> bool:
    """Whether an instruction of a shipped stage puts a Node binary in its layer."""
    if re.match(r"RUN\s", instruction):
        return bool(_RUN_BRINGS.search(instruction))
    if re.match(r"(?:COPY|ADD)\s", instruction):
        if _NODE_IMAGE.search(instruction):
            return True
        paths = [a for a in instruction.split()[1:] if not a.startswith("--")]
        return any(_NODE_PATH.search(path.strip("\"',[]")) for path in paths)
    return False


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

    for name in _SHIPPED:
        for instruction in stages.get(name, []):
            if _brings_node(instruction):
                found.append(f"{name} brings a Node of its own: {instruction[:80]}")

    runs = [i for i in stage if i.startswith("RUN") and _NODE_SOURCE in i]
    if len(runs) != 1:
        found.append(f"{_STAGE} does not download Node in one RUN")
        return found
    run = _spaces(runs[0])

    for case in _DIGEST_CASES:
        if case not in run:
            found.append(f"{_STAGE} does not take the digest of a platform: {case}")

    start = run.find(_FLOOR_READ)
    if start == -1 or _FLOOR_CASE not in run[start:]:
        found.append(f"{_STAGE} does not read the floor in three ways")
        start = 0
    places = [run.find(_spaces(step), start) for step in _STEPS]
    ordered = -1 not in places and places == sorted(places)
    if not ordered:
        found.append(
            f"{_STAGE} does not download, check, extract bin/node and the licence, "
            "and then remove the archive"
        )
    # Everything from here is after the replacement, outside its condition.
    unreadable = _UNREADABLE.search(run, max(places)) if ordered else None
    if not unreadable:
        found.append(f"{_STAGE} does not fail on a version it cannot compare")
    after = run[unreadable.end() :] if unreadable else ""
    if _ARCHIVE_GONE not in after:
        found.append(f"{_STAGE} does not check that the archive is gone")
    if _COMPARE not in after:
        found.append(f"{_STAGE} does not compare the Node it ends with to the pin")
    if not run.endswith(_CACHE_END):
        found.append(f"{_STAGE} does not end with the removal of {_CACHE}")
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
        for version in ("26.5.1", "26.12.0", "26.15.0", "24.99.9"):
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

    _STEPS_PROBLEM = (
        "hermes-cleaned does not download, check, extract bin/node and the licence, "
        "and then remove the archive"
    )

    def test_a_download_that_is_not_checked_is_caught(self) -> None:
        for old, new in (
            ('"${node_sha}" /tmp/node.tar.xz | sha256sum -c -; \\\n', "true; \\\n"),
            ("/tmp/node.tar.xz | sha256sum -c -;", "/tmp/node.tar.xz | sha256sum;"),
        ):
            with self.subTest(new=new):
                self.assertIn(self._STEPS_PROBLEM, problems(self._changed(old, new)))

    def test_a_wider_extract_is_caught(self) -> None:
        changed = self._changed(
            '--strip-components=2 --no-same-owner -xJf /tmp/node.tar.xz "node-v${NODE_VERSION}-linux-${node_arch}/bin/node"',
            "--strip-components=1 --no-same-owner -xJf /tmp/node.tar.xz",
        )
        self.assertIn(self._STEPS_PROBLEM, problems(changed))

    def test_an_archive_that_is_left_behind_is_caught(self) -> None:
        line = "        rm -f /tmp/node.tar.xz; \\\n"
        self.assertIn(line, self.text)
        self.assertIn(self._STEPS_PROBLEM, problems(self._changed(line, "")))
        gone = "    test ! -e /tmp/node.tar.xz; \\\n"
        self.assertIn(
            "hermes-cleaned does not check that the archive is gone",
            problems(self._changed(gone, "")),
        )

    def test_a_removal_before_the_extract_is_caught(self) -> None:
        line = "        rm -f /tmp/node.tar.xz; \\\n"
        verify = "/tmp/node.tar.xz | sha256sum -c -; \\\n"
        changed = self._changed(line, "").replace(verify, verify + line, 1)
        self.assertIn(self._STEPS_PROBLEM, problems(changed))

    def test_a_missing_licence_text_is_caught(self) -> None:
        for line in (
            '        tar -C /usr/share/licenses/node --strip-components=1 --no-same-owner -xJf /tmp/node.tar.xz "node-v${NODE_VERSION}-linux-${node_arch}/LICENSE"; \\\n',
            "        test -s /usr/share/licenses/node/LICENSE; \\\n",
        ):
            with self.subTest(line=line):
                self.assertIn(line, self.text)
                self.assertIn(self._STEPS_PROBLEM, problems(self._changed(line, "")))

    def test_a_version_that_counts_as_older_when_it_cannot_be_read_is_caught(
        self,
    ) -> None:
        two_way = self._changed(
            'node_floor=0; at_least "$(/usr/local/bin/node --version | cut -c2-)" "${NODE_VERSION}" || node_floor=$?;',
            'node_floor=0; at_least "$(/usr/local/bin/node --version | cut -c2-)" "${NODE_VERSION}" || node_floor=1;',
        )
        self.assertIn(
            "hermes-cleaned does not read the floor in three ways", problems(two_way)
        )
        arm = re.search(
            r"^      \*\) echo \"the Node of the Hermes image.*\n", self.text, re.M
        )
        self.assertIsNotNone(arm)
        self.assertIn(
            "hermes-cleaned does not fail on a version it cannot compare",
            problems(self._changed(arm.group(0), "")),
        )
        any_code = self._changed(
            "      1) \\\n        curl ", "      *) \\\n        curl "
        )
        self.assertIn(
            "hermes-cleaned does not read the floor in three ways", problems(any_code)
        )

    def test_a_dropped_version_comparison_is_caught(self) -> None:
        line = f"    {_COMPARE} \\\n"
        self.assertIn(line, self.text)
        self.assertIn(
            "hermes-cleaned does not compare the Node it ends with to the pin",
            problems(self._changed(line, "")),
        )

    def test_a_compile_cache_that_is_kept_is_caught(self) -> None:
        problem = (
            "hermes-cleaned does not end with the removal of /tmp/node-compile-cache"
        )
        for old, new in (
            ("    rm -rf /tmp/node-compile-cache; \\\n", ""),
            ("; \\\n    test ! -e /tmp/node-compile-cache\n", "\n"),
            (
                "    test ! -e /tmp/node-compile-cache\n",
                "    test ! -e /tmp/node-compile-cache; \\\n    npm --version\n",
            ),
        ):
            with self.subTest(old=old):
                self.assertIn(problem, problems(self._changed(old, new)))

    def test_a_dropped_replacement_is_caught(self) -> None:
        changed = self._changed("https://nodejs.org/dist/", "https://example.com/")
        self.assertIn(
            "hermes-cleaned does not download Node in one RUN", problems(changed)
        )

    def test_a_node_brought_into_a_shipped_stage_is_caught(self) -> None:
        platform = "FROM agent-base AS platform\n"
        for added in (
            "RUN curl -fsSL -o /tmp/n.tar.xz https://nodejs.org/dist/v26.15.0/node-v26.15.0-linux-x64.tar.xz",
            "RUN curl -fsSL -o /usr/local/bin/node https://example.com/n",
            "RUN tar -C /usr/local --strip-components=1 -xJf /tmp/node-v26.5.1-linux-x64.tar.xz",
            "RUN cp /mnt/bin/node /usr/local/bin/",
            "RUN apt-get update && apt-get install -y --no-install-recommends nodejs",
            "COPY --from=node:26-slim /usr/local/bin/node /usr/local/bin/node",
            "COPY --from=hermes-upstream /usr/local/bin/node /usr/local/bin/",
            "COPY --from=docker.io/library/node@sha256:abc /usr/local/ /usr/local/",
            'COPY ["vendor/node", "/usr/local/bin/"]',
            "ADD node /usr/local/bin/node",
        ):
            with self.subTest(added=added):
                changed = self._changed(platform, platform + added + "\n")
                self.assertTrue(
                    any(
                        p.startswith("platform brings a Node of its own")
                        for p in problems(changed)
                    ),
                    added,
                )

    def test_running_node_in_a_shipped_stage_is_not_bringing_one(self) -> None:
        platform = "FROM agent-base AS platform\n"
        added = "RUN node --version && test -d /opt/mcp-remote/node_modules\nCOPY deploy/node-notes.txt /opt/\n"
        self.assertEqual([], problems(self._changed(platform, platform + added)))


if __name__ == "__main__":
    unittest.main()
