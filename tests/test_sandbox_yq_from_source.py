"""The sandbox image compiles yq from its pinned source with the repository's Go builder.

A yq release binary has the Go standard library of the day upstream built it,
and a scanner reports that library's CVEs for /usr/local/bin/yq until upstream
builds a new release (CVE-2026-97040, corrected in Go 1.27.4, while the newest
yq release was built with Go 1.27.3). So deploy/sandbox/Dockerfile downloads
the source archive of the yq tag in the `yq-source` stage, compiles it in the
`yq-builder` stage with the Go builder image, and copies the one binary into
the image. Neither stage is shipped.

These tests read the Dockerfile as instructions and hold:

- `YQ_VERSION` is a release and `YQ_SOURCE_SHA256` is a sha256;
- `yq-source` downloads the archive of the tag from GitHub, checks it against
  the digest, and only then extracts it;
- `yq-builder` starts from the Go builder pair on the build platform, sets
  `GOTOOLCHAIN=local` before its first RUN, takes its source from `yq-source`
  alone, downloads nothing itself, and builds with cgo off;
- the same RUN reads the Go version out of the binary it built and fails the
  build below `YQ_MIN_GO_VERSION`, and that ARG is at or above the floor below;
- a `GOLANG_VERSION` default that names a patch is at or above that ARG;
- no instruction downloads a yq release binary or installs yq another way;
- the image starts from `base`, which is the python image, takes yq by one
  `COPY --from=yq-builder` to /usr/local/bin/yq with mode 0755 and no
  `--chown` (so root owns it), takes nothing else from the two stages, and
  runs `yq --version`.

Raise `_GO_FLOOR` when a later Go patch corrects a finding that a scanner
reports for yq, so that `YQ_MIN_GO_VERSION` cannot go back below it.

Each check also runs against a changed copy of the Dockerfile that breaks it.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from test_agent_image_npm_layers import _stages

_DOCKERFILE = Path(__file__).resolve().parents[1] / "deploy" / "sandbox" / "Dockerfile"

# The first Go 1.27 patch with the corrections for CVE-2026-97050 and the mime
# and net/http findings of the same release. 1.27.4 was the floor before, for
# CVE-2026-97040.
_GO_FLOOR = (1, 27, 5)

_SOURCE_STAGE = "yq-source"
_BUILDER_STAGE = "yq-builder"
_BASE_STAGE = "base"
_BASE_FROM = "FROM ${PYTHON_IMAGE}:${PYTHON_VERSION} AS base"
_SOURCE_FROM = "FROM base AS yq-source"
_BUILDER_FROM = "FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS yq-builder"
_IMAGE_FROM = "FROM base"
_TOOLCHAIN_PIN = "ENV GOTOOLCHAIN=local"

_VERSION_ARG = "YQ_VERSION"
_DIGEST_ARG = "YQ_SOURCE_SHA256"
_MIN_GO_ARG = "YQ_MIN_GO_VERSION"
_GOLANG_VERSION_ARG = "GOLANG_VERSION"
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_DIGEST = re.compile(r"[0-9a-f]{64}")
# A builder tag that names a patch (`1.27.5-alpine`); one that names a minor (`1.27-alpine`) does not match.
_PATCH_TAG = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-\S+)?")

_ARCHIVE = "/tmp/yq-source.tar.gz"
_DOWNLOAD = f'-o {_ARCHIVE} "https://github.com/mikefarah/yq/archive/refs/tags/v${{YQ_VERSION}}.tar.gz"'
_VERIFY = f'echo "${{YQ_SOURCE_SHA256}}  {_ARCHIVE}" | sha256sum -c - &&'
_EXTRACT = f"tar -xzf {_ARCHIVE} --no-same-owner --strip-components=1 -C /src/yq"
# The steps of the source stage, in the order the RUN must have them.
_SOURCE_STEPS = (_DOWNLOAD, _VERIFY, _EXTRACT)

_SOURCE_COPY = "COPY --from=yq-source /src/yq /src/yq"
_BUILD = re.compile(r"^RUN CGO_ENABLED=0 GOOS=\$\{TARGETOS:-linux\} GOARCH=\$\{TARGETARCH:-amd64\} \S*\s*go build [^&;|]*-o /out/yq \. &&")
_TRIMPATH = "-trimpath"
# The guard, after the build: the Go version of the binary, an empty read or a
# version below the floor, and the exit.
_GO_READ = 'BUILT_GO="$(go version /out/yq | sed -n '
_GO_COMPARE = (
    'if [ -z "${BUILT_GO}" ] || [ "$(printf \'%s\\n%s\\n\' "${YQ_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)"'
    ' != "${YQ_MIN_GO_VERSION}" ]; then'
)
_GUARD_EXIT = re.compile(r">&2; exit 1; fi$")
_GUARD_STEPS = (_GO_READ, _GO_COMPARE)
# What makes the builder stage read something the two pins do not name: a
# download, a module added or installed, another toolchain, a go.mod it may rewrite.
_BUILDER_READS = re.compile(r"\b(?:curl|wget|git clone|go get|go install|go mod (?:tidy|download|edit))\b|GOTOOLCHAIN=|-mod=mod\b|GOFLAGS=-mod=(?!readonly\b)")

_BINARY = "/usr/local/bin/yq"
_BINARY_COPY = f"COPY --from=yq-builder --chmod=0755 /out/yq {_BINARY}"
# The license text of the checked source archive, which the image ships beside the tools' other licenses.
_LICENSE_COPY = "COPY --from=yq-source --chmod=0644 /src/yq/LICENSE /usr/share/licenses/yq/LICENSE"
_VERSION_CHECK = re.compile(r"(?:^|&& )yq --version(?: &&|$)")
# A yq that is not the one of the builder stage: a release binary of GitHub, a
# `go install` of the module, a package.
_OTHER_YQ = re.compile(
    r"mikefarah/yq/releases/|yq_linux_|go install [^&;|]*mikefarah/yq"
    r"|(?:apt(?:-get)?|pip3?|snap)\s[^;&|]*\binstall\b[^;&|]*\syq\b"
)
# A `COPY --from=` or a `RUN --mount=...,from=` that names one of the two stages.
_FROM_UNSHIPPED = re.compile(r"\bfrom=(yq-source|yq-builder)\b")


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


def _numbers(match: re.Match) -> tuple[int, ...]:
    return tuple(int(part) for part in match.groups()[:3])


def _ordered(run: str, steps: tuple[str, ...], start: int = 0) -> bool:
    places = [run.find(_spaces(step), start) for step in steps]
    return -1 not in places and places == sorted(places)


def problems(text: str) -> list[str]:
    found: list[str] = []
    stages = _stages(text)
    names = list(stages)
    source = stages.get(_SOURCE_STAGE, [])
    builder = stages.get(_BUILDER_STAGE, [])
    image_name = names[-1] if names else ""
    image = stages.get(image_name, [])
    # ARG lines before the first FROM are in no stage of `_stages`.
    global_args = dict(re.findall(r"^ARG ([A-Za-z0-9_]+)=(\S*)$", text.split("\nFROM ", 1)[0], re.MULTILINE))

    # The pins.
    source_args = _args(source)
    if not _RELEASE.fullmatch(source_args.get(_VERSION_ARG, "")):
        found.append(f"{_SOURCE_STAGE} has no {_VERSION_ARG} that is a release")
    if not _DIGEST.fullmatch(source_args.get(_DIGEST_ARG, "")):
        found.append(f"{_DIGEST_ARG} is not a sha256")

    # The source stage: download, check, extract.
    if not source or source[0] != _SOURCE_FROM:
        found.append(f"{_SOURCE_STAGE} does not start with {_SOURCE_FROM!r}")
    runs = [_spaces(i) for i in source if i.startswith("RUN")]
    if len(runs) != 1 or not _ordered(runs[0], _SOURCE_STEPS):
        found.append(f"{_SOURCE_STAGE} does not download the tag's archive, check it against {_DIGEST_ARG} and then extract it")

    # The builder stage.
    if not builder or builder[0] != _BUILDER_FROM:
        found.append(f"{_BUILDER_STAGE} does not start with {_BUILDER_FROM!r}")
    first_run = next((n for n, i in enumerate(builder) if i.startswith("RUN")), len(builder))
    if _TOOLCHAIN_PIN not in builder[:first_run]:
        found.append(f"{_BUILDER_STAGE} has no {_TOOLCHAIN_PIN!r} before its first RUN")
    copies = [i for i in builder if re.match(r"(?:COPY|ADD)\s", i)]
    if copies != [_SOURCE_COPY]:
        found.append(f"{_BUILDER_STAGE} takes files other than by {_SOURCE_COPY!r}")
    for instruction in builder[1:]:
        if instruction != _TOOLCHAIN_PIN and _BUILDER_READS.search(instruction):
            found.append(f"{_BUILDER_STAGE} reads what the pins do not name: {instruction[:80]}")
    runs = [_spaces(i) for i in builder if i.startswith("RUN")]
    run = runs[0] if len(runs) == 1 else ""
    build = _BUILD.match(run)
    if not build:
        found.append(f"{_BUILDER_STAGE} does not build /out/yq in one RUN with cgo off for the target platform")
    elif _TRIMPATH not in build.group(0):
        found.append(f"{_BUILDER_STAGE} builds without {_TRIMPATH}")
    if not build or not _ordered(run, _GUARD_STEPS, build.end()) or not _GUARD_EXIT.search(run):
        found.append(f"{_BUILDER_STAGE} does not fail the build on a yq from a Go below {_MIN_GO_ARG}")

    # The floor.
    minimum = _RELEASE.fullmatch(_args(builder).get(_MIN_GO_ARG, ""))
    if not minimum:
        found.append(f"{_BUILDER_STAGE} has no {_MIN_GO_ARG} that is a Go release")
    elif _numbers(minimum) < _GO_FLOOR:
        found.append(f"{_MIN_GO_ARG} is below the floor: {minimum.group(0)}")
    tag = _PATCH_TAG.fullmatch(global_args.get(_GOLANG_VERSION_ARG, ""))
    if _GOLANG_VERSION_ARG not in global_args:
        found.append(f"there is no ARG {_GOLANG_VERSION_ARG} before the first FROM")
    elif tag and minimum and _numbers(tag) < _numbers(minimum):
        found.append(f"{_GOLANG_VERSION_ARG} names a Go below {_MIN_GO_ARG}: {tag.group(0)}")

    # No other yq, in any stage.
    for name, stage in stages.items():
        for instruction in stage:
            if _OTHER_YQ.search(instruction):
                found.append(f"{name} brings a yq that the builder stage did not compile: {instruction[:80]}")

    # What ships: `base` and the last stage on it.
    if stages.get(_BASE_STAGE, [""])[0] != _BASE_FROM:
        found.append(f"{_BASE_STAGE} does not start with {_BASE_FROM!r}")
    if image_name in (_BASE_STAGE, _SOURCE_STAGE, _BUILDER_STAGE) or not image or image[0] != _IMAGE_FROM:
        found.append(f"the last stage does not start with {_IMAGE_FROM!r}")
    shipped = [i for i in stages.get(_BASE_STAGE, []) + image if not i.startswith("FROM")]
    taken = [i for i in shipped if _FROM_UNSHIPPED.search(i)]
    if taken != [_BINARY_COPY, _LICENSE_COPY]:
        found.append(f"the image takes other than {_BINARY_COPY!r} and {_LICENSE_COPY!r} from the yq stages: {taken}")
    for instruction in shipped:
        if instruction != _BINARY_COPY and _BINARY in instruction:
            found.append(f"another instruction writes or changes {_BINARY}: {instruction[:80]}")
    if not any(i.startswith("RUN") and _VERSION_CHECK.search(_spaces(i)) for i in image):
        found.append("the image does not run `yq --version`")
    return found


class SandboxYqFromSourceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _DOCKERFILE.read_text(encoding="utf-8")

    def _changed(self, old: str, new: str, count: int = 1) -> str:
        changed = self.text.replace(old, new, count)
        self.assertNotEqual(changed, self.text, old)
        return changed

    def _arg(self, name: str) -> str:
        match = re.search(rf"^ARG {name}=(\S+)$", self.text, re.MULTILINE)
        self.assertIsNotNone(match, name)
        return match.group(0)

    def _caught(self, problem: str, changed: str) -> None:
        self.assertTrue(any(problem in p for p in problems(changed)), problems(changed))

    def test_the_dockerfile_compiles_yq_from_its_pinned_source(self) -> None:
        self.assertEqual([], problems(self.text))

    def test_a_pin_that_is_not_a_release_or_a_sha256_is_caught(self) -> None:
        for value in ("4", "latest", "v4.54.3", "4.54.3-rc1", ""):
            with self.subTest(version=value):
                changed = self._changed(self._arg(_VERSION_ARG), f"ARG {_VERSION_ARG}={value}")
                self._caught("yq-source has no YQ_VERSION that is a release", changed)
        for value in ("abc123", "A" * 64, "a" * 63, ""):
            with self.subTest(digest=value):
                changed = self._changed(self._arg(_DIGEST_ARG), f"ARG {_DIGEST_ARG}={value}")
                self._caught("YQ_SOURCE_SHA256 is not a sha256", changed)

    def test_a_pin_outside_the_source_stage_is_caught(self) -> None:
        # In the builder stage the RUN of the source stage would read an empty value.
        line = self._arg(_DIGEST_ARG) + "\n"
        moved = self._changed(line, "").replace("ARG YQ_MIN_GO_VERSION", line + "ARG YQ_MIN_GO_VERSION", 1)
        self._caught("YQ_SOURCE_SHA256 is not a sha256", moved)

    _SOURCE_PROBLEM = "yq-source does not download the tag's archive, check it against YQ_SOURCE_SHA256 and then extract it"

    def test_a_source_that_is_not_checked_is_caught(self) -> None:
        for old, new in (
            ('    echo "${YQ_SOURCE_SHA256}  /tmp/yq-source.tar.gz" | sha256sum -c - && \\\n', ""),
            ("/tmp/yq-source.tar.gz\" | sha256sum -c - &&", "/tmp/yq-source.tar.gz\" | sha256sum &&"),
            ("/tmp/yq-source.tar.gz\" | sha256sum -c - &&", "/tmp/yq-source.tar.gz\" | sha256sum -c - ||"),
            ('echo "${YQ_SOURCE_SHA256}  /tmp/yq-source.tar.gz"', 'echo "${YQ_VERSION}  /tmp/yq-source.tar.gz"'),
        ):
            with self.subTest(new=new):
                self._caught(self._SOURCE_PROBLEM, self._changed(old, new))

    def test_a_check_after_the_extract_is_caught(self) -> None:
        verify = '    echo "${YQ_SOURCE_SHA256}  /tmp/yq-source.tar.gz" | sha256sum -c - && \\\n'
        extract = "    tar -xzf /tmp/yq-source.tar.gz --no-same-owner --strip-components=1 -C /src/yq && \\\n"
        self.assertIn(verify, self.text)
        changed = self._changed(verify, "").replace(extract, extract + verify, 1)
        self._caught(self._SOURCE_PROBLEM, changed)

    def test_a_source_from_another_address_is_caught(self) -> None:
        for old, new in (
            ("mikefarah/yq/archive/refs/tags/v${YQ_VERSION}.tar.gz", "mikefarah/yq/archive/refs/heads/master.tar.gz"),
            ("mikefarah/yq/archive/refs/tags/v${YQ_VERSION}.tar.gz", "example/yq/archive/refs/tags/v${YQ_VERSION}.tar.gz"),
            ('"https://github.com/mikefarah/yq/archive', '"http://github.com/mikefarah/yq/archive'),
        ):
            with self.subTest(new=new):
                self._caught(self._SOURCE_PROBLEM, self._changed(old, new))

    def test_a_download_of_a_release_binary_is_caught(self) -> None:
        download = (
            "RUN curl -sSLf --retry 8 --retry-all-errors -o /usr/local/bin/yq "
            '"https://github.com/mikefarah/yq/releases/download/v4.54.3/yq_linux_amd64"\n'
        )
        for after in ("FROM base\n", "FROM base AS yq-source\n"):
            with self.subTest(after=after):
                changed = self._changed(after, after + download)
                self._caught("brings a yq that the builder stage did not compile", changed)
        self._caught("another instruction writes or changes /usr/local/bin/yq", self._changed("FROM base\n", "FROM base\n" + download))
        for line in (
            "RUN go install github.com/mikefarah/yq/v4@v4.54.3\n",
            "RUN apt-get update && apt-get install -y --no-install-recommends yq\n",
            "RUN pip install --no-cache-dir yq\n",
        ):
            with self.subTest(line=line):
                changed = self._changed("FROM base\n", "FROM base\n" + line)
                self._caught("brings a yq that the builder stage did not compile", changed)

    def test_a_builder_that_is_not_the_go_pin_on_the_build_platform_is_caught(self) -> None:
        for new in (
            "FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS yq-builder",
            "FROM --platform=$BUILDPLATFORM golang:1.27-alpine AS yq-builder",
            "FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:latest AS yq-builder",
        ):
            with self.subTest(new=new):
                self._caught("yq-builder does not start with", self._changed(_BUILDER_FROM, new))

    def test_a_missing_or_late_toolchain_pin_is_caught(self) -> None:
        line = _TOOLCHAIN_PIN + "\n"
        problem = "yq-builder has no 'ENV GOTOOLCHAIN=local' before its first RUN"
        self._caught(problem, self._changed(line, ""))
        late = self._changed(line, "").replace("# The image continues here", line + "# The image continues here", 1)
        self._caught(problem, late)
        self._caught(problem, self._changed(line, "ENV GOTOOLCHAIN=auto\n"))
        # A second line after the pin gives the toolchain back to the go.mod of the source.
        self._caught("yq-builder reads what the pins do not name", self._changed(line, line + "ENV GOTOOLCHAIN=auto\n"))

    def test_a_builder_that_reads_more_than_the_source_stage_is_caught(self) -> None:
        workdir = "WORKDIR /src/yq\n"
        for line, problem in (
            ("COPY . /src/yq\n", "yq-builder takes files other than by"),
            ("ADD https://example.com/yq.tar.gz /src/\n", "yq-builder takes files other than by"),
            ("RUN wget https://example.com/patch.diff\n", "yq-builder reads what the pins do not name"),
            ("RUN go get github.com/spf13/cobra@latest\n", "yq-builder reads what the pins do not name"),
            ("RUN go mod tidy\n", "yq-builder reads what the pins do not name"),
        ):
            with self.subTest(line=line):
                self._caught(problem, self._changed(workdir, workdir + line))
        self._caught("yq-builder takes files other than by", self._changed(_SOURCE_COPY + "\n", ""))
        self._caught("yq-builder reads what the pins do not name", self._changed("GOFLAGS=-mod=readonly", "GOFLAGS=-mod=mod"))
        self._caught("yq-builder reads what the pins do not name", self._changed("go build -trimpath", "GOTOOLCHAIN=auto go build -trimpath"))

    def test_a_build_with_cgo_or_without_trimpath_is_caught(self) -> None:
        problem = "yq-builder does not build /out/yq in one RUN with cgo off for the target platform"
        self._caught(problem, self._changed("RUN CGO_ENABLED=0 GOOS=", "RUN CGO_ENABLED=1 GOOS="))
        self._caught(problem, self._changed("GOARCH=${TARGETARCH:-amd64}", "GOARCH=amd64"))
        self._caught(problem, self._changed("-o /out/yq . &&", "-o /out/yq ./cmd &&"))
        self._caught("yq-builder builds without -trimpath", self._changed("go build -trimpath", "go build"))

    _GUARD_PROBLEM = "yq-builder does not fail the build on a yq from a Go below YQ_MIN_GO_VERSION"

    def test_a_guard_that_cannot_fail_is_caught(self) -> None:
        for old, new in (
            ("        exit 1; \\\n    fi\n", "        true; \\\n    fi\n"),
            ('if [ -z "${BUILT_GO}" ] || [ "$(printf', 'if [ "$(printf'),
            ('| sort -V | head -n1)" != "${YQ_MIN_GO_VERSION}" ]', '| sort -V | head -n1)" != "${BUILT_GO}" ]'),
            ("| sort -V | head -n1)", "| sort | head -n1)"),
            ('BUILT_GO="$(go version /out/yq | sed -n', 'BUILT_GO="$(go env GOVERSION | sed -n'),
        ):
            with self.subTest(new=new):
                self._caught(self._GUARD_PROBLEM, self._changed(old, new))

    def test_a_guard_before_the_build_is_caught(self) -> None:
        build = "      go build -trimpath -ldflags=\"-s -w\" -o /out/yq . && \\\n"
        read = "    BUILT_GO=\"$(go version /out/yq | sed -n 's/^.*: go\\([0-9][0-9.]*\\)$/\\1/p')\" && \\\n"
        self.assertIn(build, self.text)
        self.assertIn(read, self.text)
        # The read moves out of the RUN, ahead of the build: it reads no binary.
        changed = self._changed(read, "").replace("WORKDIR /src/yq\n", "WORKDIR /src/yq\nRUN " + read.strip(" &\\\n") + "\n", 1)
        self._caught(self._GUARD_PROBLEM, changed)

    def test_a_floor_below_the_fixed_go_is_caught(self) -> None:
        for version in ("1.27.4", "1.27.3", "1.26.12", "1.9.9"):
            with self.subTest(version=version):
                changed = self._changed(self._arg(_MIN_GO_ARG), f"ARG {_MIN_GO_ARG}={version}")
                self._caught(f"YQ_MIN_GO_VERSION is below the floor: {version}", changed)
        for value in ("1.27", "go1.27.5", ""):
            with self.subTest(value=value):
                changed = self._changed(self._arg(_MIN_GO_ARG), f"ARG {_MIN_GO_ARG}={value}")
                self._caught("yq-builder has no YQ_MIN_GO_VERSION that is a Go release", changed)

    def test_versions_are_compared_as_numbers(self) -> None:
        # The builder tag names a patch, so it moves with the floor: both comparisons read numbers.
        pin = self._arg(_GOLANG_VERSION_ARG)
        for version in ("1.27.100", "1.100.0"):
            with self.subTest(version=version):
                changed = self._changed(self._arg(_MIN_GO_ARG), f"ARG {_MIN_GO_ARG}={version}")
                changed = changed.replace(pin, f"ARG {_GOLANG_VERSION_ARG}={version}-alpine", 1)
                self.assertEqual([], problems(changed))

    def test_a_builder_tag_that_names_a_go_below_the_floor_is_caught(self) -> None:
        pin = self._arg(_GOLANG_VERSION_ARG)
        for tag in ("1.27.4-alpine", "1.27.4", "1.26.12-alpine"):
            with self.subTest(tag=tag):
                changed = self._changed(pin, f"ARG {_GOLANG_VERSION_ARG}={tag}")
                self._caught(f"GOLANG_VERSION names a Go below YQ_MIN_GO_VERSION: {tag}", changed)
        # Tags that no default can be, so a later bump of the default leaves each a change.
        for tag in ("1.27.99-alpine", "1.99-alpine", "1.99.0-alpine", "1.99rc1-alpine"):
            with self.subTest(tag=tag):
                self.assertEqual([], problems(self._changed(pin, f"ARG {_GOLANG_VERSION_ARG}={tag}")))
        self._caught("there is no ARG GOLANG_VERSION before the first FROM", self._changed(pin + "\n", ""))

    def test_an_image_that_is_not_on_the_python_base_is_caught(self) -> None:
        self._caught("base does not start with", self._changed(_BASE_FROM, "FROM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS base"))
        # The Dockerfile ends in the builder stage: the image would be the Go builder.
        end = self.text.index("# The image continues here")
        self._caught("the last stage does not start with 'FROM base'", self.text[:end])
        self._caught("the last stage does not start with 'FROM base'", self._changed("\nFROM base\n", "\nFROM yq-builder\n"))

    def test_a_binary_with_another_path_owner_or_mode_is_caught(self) -> None:
        problem = "the image takes other than"
        for new in (
            "COPY --from=yq-builder /out/yq /usr/local/bin/yq",
            "COPY --from=yq-builder --chmod=0777 /out/yq /usr/local/bin/yq",
            "COPY --from=yq-builder --chmod=0755 --chown=agent:agent /out/yq /usr/local/bin/yq",
            "COPY --from=yq-builder --chmod=0755 /out/yq /usr/bin/yq",
            "COPY --from=yq-builder --chmod=0755 /out/ /usr/local/bin/",
        ):
            with self.subTest(new=new):
                self._caught(problem, self._changed(_BINARY_COPY, new))
        self._caught(problem, self._changed(_BINARY_COPY + "\n", ""))
        for line in ("RUN chmod 4755 /usr/local/bin/yq\n", "RUN chown agent /usr/local/bin/yq\n"):
            with self.subTest(line=line):
                changed = self._changed(_BINARY_COPY + "\n", _BINARY_COPY + "\n" + line)
                self._caught("another instruction writes or changes /usr/local/bin/yq", changed)

    def test_a_shipped_builder_or_source_tree_is_caught(self) -> None:
        for line in (
            "COPY --from=yq-builder /usr/local/go /usr/local/go\n",
            "COPY --from=yq-builder /go/pkg/mod /go/pkg/mod\n",
            "COPY --from=yq-source /src/yq /usr/src/yq\n",
            "RUN --mount=type=bind,from=yq-builder,source=/usr/local/go,target=/mnt cp -a /mnt /usr/local/go\n",
        ):
            with self.subTest(line=line):
                changed = self._changed(_BINARY_COPY + "\n", _BINARY_COPY + "\n" + line)
                self._caught("the image takes other than", changed)

    def test_a_missing_version_check_is_caught(self) -> None:
        self._caught("the image does not run `yq --version`", self._changed("    yq --version && \\\n", ""))


if __name__ == "__main__":
    unittest.main()
