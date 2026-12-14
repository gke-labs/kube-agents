"""The sandbox image compiles yq from its pinned Go module with the repository's Go builder.

A yq release binary has the Go standard library of the day upstream built it,
and a scanner reports that library's CVEs for /usr/local/bin/yq until upstream
builds a new release (CVE-2026-97040, corrected in Go 1.27.4, while the newest
yq release was built with Go 1.27.3). So deploy/sandbox/Dockerfile compiles yq
in the `yq-builder` stage with the Go builder image, and copies the binary and
the license text of the source into the image. The stage is not shipped.

The source is the Go module of the release, and the build is
`go install <module>@<version>`: the one build that writes the version of yq
into the Go build information of the binary, where a build in a source tree
with no git history writes `(devel)`. A scanner compares an advisory for yq
with that version.

These tests read the Dockerfile as instructions and hold:

- `YQ_VERSION` is a release and `YQ_MODULE_SUM` is an `h1:` module hash, both
  in the builder stage;
- `yq-builder` starts from the Go builder pair on the build platform, sets
  `GOTOOLCHAIN=local` and `GOSUMDB=off` before its first RUN, and takes no
  file from the build context or from another stage;
- its one RUN downloads the module, stops unless the sum Go computed is
  `YQ_MODULE_SUM`, and only then reads it: `go list -deps` with
  `-mod=readonly` in the module downloads the modules yq links, each checked
  against yq's go.sum;
- before that, the RUN stops unless the go.mod file of yq in the module cache
  is the go.mod of the checked module: `go install` reads that file, and the
  module sum does not cover it;
- the RUN is its known commands in their order, with no other text between
  them, and the stage has no instruction but its FROM, two ENV lines, its ARG
  lines and that RUN;
- `go install` then compiles with cgo off, for the target platform, with
  `-trimpath`, and with the module cache of the stage as its only GOPROXY;
- the stage runs no other Go command that downloads, and no other download;
- the same RUN reads the module line out of the binary and fails the build
  unless it names the module with `YQ_VERSION` and `YQ_MODULE_SUM`;
- it reads the Go version out of the binary and fails the build below
  `YQ_MIN_GO_VERSION`, and that ARG is at or above the floor below;
- a `GOLANG_VERSION` default that names a patch is at or above that ARG;
- no instruction downloads a yq release binary or installs yq another way;
- the image starts from `base`, which is the python image, takes yq by one
  `COPY --from=yq-builder` to /usr/local/bin/yq with mode 0755 and no
  `--chown` (so root owns it), takes the license text by one more, takes
  nothing else from the stage, and runs `yq --version`.

Raise `_GO_FLOOR` when a later Go patch corrects a finding that a scanner
reports for yq, so that `YQ_MIN_GO_VERSION` cannot go back below it.

Each check also runs against a changed copy of the Dockerfile that breaks it.
"""

from __future__ import annotations

import re
import shlex
import unittest
from pathlib import Path

from test_agent_image_npm_layers import _stages

_DOCKERFILE = Path(__file__).resolve().parents[1] / "deploy" / "sandbox" / "Dockerfile"

# The first Go 1.27 patch with the corrections for CVE-2026-97050 and the mime
# and net/http findings of the same release. 1.27.4 was the floor before, for
# CVE-2026-97040.
_GO_FLOOR = (1, 27, 5)

_BUILDER_STAGE = "yq-builder"
_BASE_STAGE = "base"
_BASE_FROM = "FROM ${PYTHON_IMAGE}:${PYTHON_VERSION} AS base"
_BUILDER_FROM = "FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS yq-builder"
_IMAGE_FROM = "FROM base"
_TOOLCHAIN_PIN = "ENV GOTOOLCHAIN=local"
# The stage does not read the Go checksum database: the module sum and yq's go.sum are the checks.
_CHECKSUM_DATABASE_OFF = "ENV GOSUMDB=off"
_ENV_PINS = (_TOOLCHAIN_PIN, _CHECKSUM_DATABASE_OFF)

_VERSION_ARG = "YQ_VERSION"
_SUM_ARG = "YQ_MODULE_SUM"
_MIN_GO_ARG = "YQ_MIN_GO_VERSION"
_GOLANG_VERSION_ARG = "GOLANG_VERSION"
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# The hash of a module as go.sum has it: `h1:` and a sha256 in base64.
_MODULE_SUM = re.compile(r"h1:[A-Za-z0-9+/]{43}=")
# A builder tag that names a patch (`1.27.5-alpine`), with or without the digest of the pin after it
# (`1.27.5-alpine@sha256:...`); one that names a minor (`1.27-alpine`) does not match.
_PATCH_TAG = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:[-@]\S+)?")

# The end of a guard: a message to stderr, then the exit. The message is text
# and `${NAME}` values: no quote, no backslash and no command in it.
_GUARD_END = r'then echo "(?:[^"`$\\]|\$\{[A-Za-z_]+\})*" >&2; exit 1; fi'
_VERSIONED_MODULE = '"${YQ_MODULE}@v${YQ_VERSION}"'
_MODULE_DIR = '"${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}'
# The go.mod of yq that the download put in the module cache, beside the zip file.
_CACHED_GO_MOD = '"${MODULE_CACHE}/cache/download/${YQ_MODULE}/@v/v${YQ_VERSION}.mod"'


def _step(text: str) -> re.Pattern:
    return re.compile(re.escape(text))


def _guard(condition: str, end: str = " &&") -> re.Pattern:
    return re.compile(re.escape(f"if {condition}; ") + _GUARD_END + end)


# Each command of the RUN of the builder stage, in the order it must have
# them, with the name of the rule it is part of. The RUN is these and nothing
# between them: `_run_faults` reports other text as `_UNKNOWN_TEXT`.
_FETCH = "download"
_GO_MOD = "go.mod"
_COMPILE = "compile"
_OUTPUT = "output"
_LOG = "log"
_MODULE_GUARD = "module"
_GO_GUARD = "go"
_STEPS = (
    (_FETCH, re.compile(r"^RUN YQ_MODULE=github\.com/mikefarah/yq/v4 &&")),
    (_COMPILE, _step('export CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${TARGETARCH:-amd64}" &&')),
    (
        _FETCH,
        _step(
            f'MODULE_SUM="$(go mod download -json {_VERSIONED_MODULE} | tee /dev/stderr'
            """ | sed -n 's/^[[:space:]]*"Sum": "\\([^"]*\\)".*$/\\1/p')" &&"""
        ),
    ),
    (_FETCH, _guard('[ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${YQ_MODULE_SUM}" ]')),
    (_FETCH, _step('MODULE_CACHE="$(go env GOMODCACHE)" &&')),
    (_GO_MOD, _guard(f'! cmp -s {_CACHED_GO_MOD} {_MODULE_DIR}/go.mod"')),
    (_FETCH, _step(f'(cd {_MODULE_DIR}" && GOFLAGS=-mod=readonly go list -deps . >/dev/null) &&')),
    (
        _COMPILE,
        re.compile(
            re.escape('GOPROXY="file://${MODULE_CACHE}/cache/download" go install ') + r"(?P<flags>[^&;|`$\\]*)" + re.escape(f"{_VERSIONED_MODULE} &&")
        ),
    ),
    (_OUTPUT, _step('INSTALLED="$(go env GOPATH)/bin/yq" &&')),
    (_OUTPUT, _step('if [ ! -f "${INSTALLED}" ]; then INSTALLED="$(go env GOPATH)/bin/${GOOS}_${GOARCH}/yq"; fi &&')),
    (_OUTPUT, _step("mkdir -p /out &&")),
    (_OUTPUT, _step('cp "${INSTALLED}" /out/yq &&')),
    (_OUTPUT, _step(f'cp {_MODULE_DIR}/LICENSE" /out/LICENSE &&')),
    (_LOG, _step("go version -m /out/yq &&")),
    (_MODULE_GUARD, _step("""BUILT_MODULE="$(go version -m /out/yq | awk '$1 == "mod" { print $2 "@" $3 " " $4 }')" &&""")),
    (_MODULE_GUARD, _guard('[ "${BUILT_MODULE}" != "${YQ_MODULE}@v${YQ_VERSION} ${YQ_MODULE_SUM}" ]')),
    (_GO_GUARD, _step("""BUILT_GO="$(go version /out/yq | sed -n 's/^.*: go\\([0-9][0-9.]*\\)$/\\1/p')" &&""")),
    (
        _GO_GUARD,
        _guard(
            '[ -z "${BUILT_GO}" ] || [ "$(printf \'%s\\n%s\\n\' "${YQ_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)"'
            ' != "${YQ_MIN_GO_VERSION}" ]',
            end="$",
        ),
    ),
)
_RULES = {
    _FETCH: f"{_BUILDER_STAGE} does not download the module of yq, check it against {_SUM_ARG} and then read the modules it links with yq's go.sum",
    _GO_MOD: f"{_BUILDER_STAGE} does not stop on a go.mod file of the module cache that is not the go.mod of the checked module",
    _COMPILE: f"{_BUILDER_STAGE} does not compile yq from its module cache alone in one RUN with cgo off for the target platform",
    _OUTPUT: f"{_BUILDER_STAGE} does not put the binary and the license text of the checked module in /out",
    _LOG: f"{_BUILDER_STAGE} does not print the Go build information of the binary into the build log",
    _MODULE_GUARD: f"{_BUILDER_STAGE} does not fail the build on a yq that does not name its module with {_VERSION_ARG} and {_SUM_ARG}",
    _GO_GUARD: f"{_BUILDER_STAGE} does not fail the build on a yq from a Go below {_MIN_GO_ARG}",
}
_UNKNOWN_TEXT = f"the RUN of {_BUILDER_STAGE} has text that is not one of its steps"
# What the stage has beside its FROM and its RUN: the two ENV lines, and these ARG names.
_BUILDER_ARGS = ("TARGETOS", "TARGETARCH", _VERSION_ARG, _SUM_ARG, _MIN_GO_ARG)
_UNKNOWN_INSTRUCTION = f"{_BUILDER_STAGE} has an instruction that is not its FROM, its two ENV lines, its ARG lines or its RUN"
_TRIMPATH = "-trimpath"
# The flags of the compile, as the shell gives them to `go install`. Another
# flag can name a program or a file that the build then reads.
_COMPILE_FLAGS = [_TRIMPATH, "-ldflags=-s -w"]
# The Go commands that read modules, as the RUN must have them: no second one
# may fetch or compile after the checks.
_GO_COMMAND = re.compile(r"\bgo (?:install|get|run|build|test|list|work|generate|tool|mod [a-z]+)\b")
_GO_COMMANDS = ["go mod download", "go list", "go install"]
# The one GOPROXY of the stage: the module cache, for the compile.
_PROXY = re.compile(r"GOPROXY=\S*")
_PROXIES = ['GOPROXY="file://${MODULE_CACHE}/cache/download"']
# What makes the builder stage read something the pins do not name: a
# download, another toolchain, a go.mod or go.sum it may rewrite, a setting
# that takes a module out of a check.
_BUILDER_READS = re.compile(
    r"\b(?:curl|wget|git clone)\b|GOTOOLCHAIN=|-mod=mod\b|GOFLAGS=-mod=(?!readonly\b)"
    r"|GOSUMDB=|GONOSUMDB=|GONOSUMCHECK=|GOINSECURE=|GOPRIVATE=|GOFLAGS=\S*-insecure"
)

_BINARY = "/usr/local/bin/yq"
_BINARY_COPY = f"COPY --from=yq-builder --chmod=0755 /out/yq {_BINARY}"
# The license text of the checked module, which the image ships beside the tools' other licenses.
_LICENSE_COPY = "COPY --from=yq-builder --chmod=0644 /out/LICENSE /usr/share/licenses/yq/LICENSE"
_VERSION_CHECK = re.compile(r"(?:^|&& )yq --version(?: &&|$)")
# A yq that is not the one of the builder stage: a release binary of GitHub, a
# `go install` of the module by its name, a package.
_OTHER_YQ = re.compile(
    r"mikefarah/yq/releases/|yq_linux_|go install [^&;|]*mikefarah/yq"
    r"|(?:apt(?:-get)?|pip3?|snap)\s[^;&|]*\binstall\b[^;&|]*\syq\b"
)
# A `COPY --from=` or a `RUN --mount=...,from=` that names the builder stage.
_FROM_UNSHIPPED = re.compile(r"\bfrom=(yq-builder)\b")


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


def _run_faults(run: str) -> tuple[list[str], list[str]]:
    """(The rules with a step that the RUN does not have at its place in the order, the
    text between the steps that is not white space.)"""
    missing: list[str] = []
    unknown: list[str] = []
    place = 0
    for rule, step in _STEPS:
        match = step.search(run, place)
        if match:
            if run[place : match.start()].strip():
                unknown.append(run[place : match.start()].strip())
            place = match.end()
        elif rule not in missing:
            missing.append(rule)
    if run[place:].strip():
        unknown.append(run[place:].strip())
    return missing, unknown


def problems(text: str) -> list[str]:
    found: list[str] = []
    stages = _stages(text)
    names = list(stages)
    builder = stages.get(_BUILDER_STAGE, [])
    image_name = names[-1] if names else ""
    image = stages.get(image_name, [])
    # ARG lines before the first FROM are in no stage of `_stages`.
    global_args = dict(re.findall(r"^ARG ([A-Za-z0-9_]+)=(\S*)$", text.split("\nFROM ", 1)[0], re.MULTILINE))

    # The pins.
    builder_args = _args(builder)
    if not _RELEASE.fullmatch(builder_args.get(_VERSION_ARG, "")):
        found.append(f"{_BUILDER_STAGE} has no {_VERSION_ARG} that is a release")
    if not _MODULE_SUM.fullmatch(builder_args.get(_SUM_ARG, "")):
        found.append(f"{_SUM_ARG} is not an h1 module sum")

    # The builder stage.
    if not builder or builder[0] != _BUILDER_FROM:
        found.append(f"{_BUILDER_STAGE} does not start with {_BUILDER_FROM!r}")
    first_run = next((n for n, i in enumerate(builder) if i.startswith("RUN")), len(builder))
    for pin in _ENV_PINS:
        if pin not in builder[:first_run]:
            found.append(f"{_BUILDER_STAGE} has no {pin!r} before its first RUN")
    if any(re.match(r"(?:COPY|ADD)\s", i) for i in builder):
        found.append(f"{_BUILDER_STAGE} takes files that the module sum does not cover")
    for instruction in builder[1:]:
        if instruction not in _ENV_PINS and _BUILDER_READS.search(instruction):
            found.append(f"{_BUILDER_STAGE} reads what the pins do not name: {instruction[:80]}")
    runs = [_spaces(i) for i in builder if i.startswith("RUN")]
    run = runs[0] if len(runs) == 1 else ""
    for instruction in builder[1:]:
        known = instruction in _ENV_PINS or instruction.startswith("RUN") or re.fullmatch(rf"ARG (?:{'|'.join(_BUILDER_ARGS)})(?:=\S*)?", instruction)
        if not known:
            found.append(f"{_UNKNOWN_INSTRUCTION}: {instruction[:80]}")
    missing, unknown = _run_faults(run)
    found.extend(f"{_UNKNOWN_TEXT}: {text[:80]}" for text in unknown)
    commands = _GO_COMMAND.findall(" ".join(_spaces(i) for i in builder))
    if commands != _GO_COMMANDS and _COMPILE not in missing:
        missing.append(_COMPILE)
    if _PROXY.findall(" ".join(builder)) != _PROXIES and _COMPILE not in missing:
        missing.append(_COMPILE)
    found.extend(_RULES[rule] for rule in missing)
    install = next(step for rule, step in _STEPS if "flags" in step.groupindex).search(run)
    if install and _TRIMPATH not in install["flags"].split():
        found.append(f"{_BUILDER_STAGE} builds without {_TRIMPATH}")
    if install and shlex.split(install["flags"]) != _COMPILE_FLAGS:
        found.append(f"{_BUILDER_STAGE} compiles with flags that are not {' '.join(_COMPILE_FLAGS)}")

    # The floor.
    minimum = _RELEASE.fullmatch(builder_args.get(_MIN_GO_ARG, ""))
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
    if image_name in (_BASE_STAGE, _BUILDER_STAGE) or not image or image[0] != _IMAGE_FROM:
        found.append(f"the last stage does not start with {_IMAGE_FROM!r}")
    shipped = [i for i in stages.get(_BASE_STAGE, []) + image if not i.startswith("FROM")]
    taken = [i for i in shipped if _FROM_UNSHIPPED.search(i)]
    if taken != [_BINARY_COPY, _LICENSE_COPY]:
        found.append(f"the image takes other than {_BINARY_COPY!r} and {_LICENSE_COPY!r} from the yq stage: {taken}")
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

    def _changed_in(self, text: str, old: str, new: str) -> str:
        """A second change, in a copy of the Dockerfile that has one already."""
        changed = text.replace(old, new, 1)
        self.assertNotEqual(changed, text, old)
        return changed

    def _arg(self, name: str) -> str:
        match = re.search(rf"^ARG {name}=(\S+)$", self.text, re.MULTILINE)
        self.assertIsNotNone(match, name)
        return match.group(0)

    def _caught(self, problem: str, changed: str) -> None:
        self.assertTrue(any(problem in p for p in problems(changed)), problems(changed))

    def test_the_dockerfile_compiles_yq_from_its_pinned_module(self) -> None:
        self.assertEqual([], problems(self.text))

    def test_a_pin_that_is_not_a_release_or_a_module_sum_is_caught(self) -> None:
        for value in ("4", "latest", "v4.54.3", "4.54.3-rc1", ""):
            with self.subTest(version=value):
                changed = self._changed(self._arg(_VERSION_ARG), f"ARG {_VERSION_ARG}={value}")
                self._caught("yq-builder has no YQ_VERSION that is a release", changed)
        # A sha256 in hex, a sum with no `h1:`, another kind of hash, a short one, none.
        for value in ("a" * 64, "1SnmdehRmL1Z56SuPH8IQUW3D73Q74F3mpGWW0jAb3E=", "h2:" + "A" * 43 + "=", "h1:" + "A" * 42 + "=", "h1:", ""):
            with self.subTest(module_sum=value):
                changed = self._changed(self._arg(_SUM_ARG), f"ARG {_SUM_ARG}={value}")
                self._caught("YQ_MODULE_SUM is not an h1 module sum", changed)

    def test_a_pin_outside_the_builder_stage_is_caught(self) -> None:
        # Before the first FROM, the RUN of the builder stage would read an empty value.
        line = self._arg(_SUM_ARG) + "\n"
        moved = self._changed(line, "").replace("ARG PYTHON_IMAGE=", line + "ARG PYTHON_IMAGE=", 1)
        self._caught("YQ_MODULE_SUM is not an h1 module sum", moved)

    _FETCH_PROBLEM = _RULES[_FETCH]
    _SUM_GUARD = 'if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${YQ_MODULE_SUM}" ]; then'
    _DEPS = '    (cd "${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}" && GOFLAGS=-mod=readonly go list -deps . >/dev/null) && \\\n'

    def test_a_module_that_is_not_checked_is_caught(self) -> None:
        guard = self.text[self.text.index("    " + self._SUM_GUARD) : self.text.index('    MODULE_CACHE="$(go env GOMODCACHE)"')]
        self.assertIn("exit 1", guard)
        for old, new in (
            (guard, ""),
            (self._SUM_GUARD, 'if [ "${MODULE_SUM}" != "${YQ_MODULE_SUM}" ]; then'),
            (self._SUM_GUARD, 'if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${MODULE_SUM}" ]; then'),
            (self._SUM_GUARD, 'if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${YQ_VERSION}" ]; then'),
            (guard, guard.replace("        exit 1; \\\n", "        true; \\\n")),
            (guard, guard.replace("    fi && \\\n", "    fi; \\\n")),
            ('MODULE_SUM="$(go mod download -json', 'MODULE_SUM="$(echo "${YQ_MODULE_SUM}"; go mod download'),
        ):
            with self.subTest(new=new):
                self._caught(self._FETCH_PROBLEM, self._changed(old, new))

    def test_a_check_after_the_module_is_read_is_caught(self) -> None:
        guard = self.text[self.text.index("    " + self._SUM_GUARD) : self.text.index('    MODULE_CACHE="$(go env GOMODCACHE)"')]
        self.assertIn(self._DEPS, self.text)
        # The guard moves behind `go list`, which reads the go.mod and go.sum of the module.
        changed = self._changed_in(self._changed(guard, ""), self._DEPS, self._DEPS + guard)
        self.assertIn(self._DEPS + guard, changed)
        self._caught(self._FETCH_PROBLEM, changed)

    def test_a_module_from_another_address_or_version_is_caught(self) -> None:
        for old, new in (
            ("RUN YQ_MODULE=github.com/mikefarah/yq/v4 &&", "RUN YQ_MODULE=github.com/example/yq/v4 &&"),
            ("RUN YQ_MODULE=github.com/mikefarah/yq/v4 &&", "RUN YQ_MODULE=github.com/mikefarah/yq/v4/cmd &&"),
            ('go mod download -json "${YQ_MODULE}@v${YQ_VERSION}"', 'go mod download -json "${YQ_MODULE}@latest"'),
            ('go mod download -json "${YQ_MODULE}@v${YQ_VERSION}"', 'go mod download -json "${YQ_MODULE}@master"'),
        ):
            with self.subTest(new=new):
                self._caught(self._FETCH_PROBLEM, self._changed(old, new))

    def test_linked_modules_that_are_not_checked_against_go_sum_are_caught(self) -> None:
        for old, new in (
            (self._DEPS, ""),
            ("GOFLAGS=-mod=readonly go list -deps .", "go list -deps ."),
            ("GOFLAGS=-mod=readonly go list -deps .", "GOFLAGS=-mod=readonly go list ."),
            ("go list -deps . >/dev/null) &&", "go list -deps . >/dev/null) ||"),
            ('(cd "${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}" && GOFLAGS', '(cd /tmp && GOFLAGS'),
        ):
            with self.subTest(new=new):
                self._caught(self._FETCH_PROBLEM, self._changed(old, new))
        self._caught("yq-builder reads what the pins do not name", self._changed("GOFLAGS=-mod=readonly go list", "GOFLAGS=-mod=mod go list"))

    def test_a_download_of_a_release_binary_is_caught(self) -> None:
        download = (
            "RUN curl -sSLf --retry 8 --retry-all-errors -o /usr/local/bin/yq "
            '"https://github.com/mikefarah/yq/releases/download/v4.54.3/yq_linux_amd64"\n'
        )
        for after in ("FROM base\n", "ARG TARGETARCH\nARG YQ_VERSION"):
            with self.subTest(after=after):
                changed = self._changed(after, download + after if after.startswith("ARG") else after + download)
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

    def test_a_stage_that_reads_the_checksum_database_or_skips_a_check_is_caught(self) -> None:
        line = _CHECKSUM_DATABASE_OFF + "\n"
        problem = "yq-builder has no 'ENV GOSUMDB=off' before its first RUN"
        self._caught(problem, self._changed(line, ""))
        late = self._changed(line, "").replace("# The image continues here", line + "# The image continues here", 1)
        self._caught(problem, late)
        self._caught(problem, self._changed(line, "ENV GOSUMDB=sum.golang.org\n"))
        for setting in ("ENV GOSUMDB=sum.golang.org\n", "ENV GOINSECURE=*\n", "ENV GOFLAGS=-insecure\n", "ENV GONOSUMCHECK=1\n"):
            with self.subTest(setting=setting):
                self._caught("yq-builder reads what the pins do not name", self._changed(line, line + setting))

    def test_a_builder_that_reads_more_than_the_checked_module_is_caught(self) -> None:
        pin = "ARG YQ_MIN_GO_VERSION="
        for line, problem in (
            ("COPY . /src/yq\n", "yq-builder takes files that the module sum does not cover"),
            ("COPY --from=base /etc/ssl /etc/ssl\n", "yq-builder takes files that the module sum does not cover"),
            ("ADD https://example.com/yq.tar.gz /src/\n", "yq-builder takes files that the module sum does not cover"),
            ("RUN wget https://example.com/patch.diff\n", "yq-builder reads what the pins do not name"),
            ("RUN go get github.com/spf13/cobra@latest\n", _RULES[_COMPILE]),
            ("RUN go mod tidy\n", _RULES[_COMPILE]),
            ("RUN go install golang.org/x/vuln/cmd/govulncheck@latest\n", _RULES[_COMPILE]),
        ):
            with self.subTest(line=line):
                self._caught(problem, self._changed(pin, line + pin))
        self._caught("yq-builder reads what the pins do not name", self._changed("go install -trimpath", "GOTOOLCHAIN=auto go install -trimpath"))

    _COMPILE_PROBLEM = _RULES[_COMPILE]
    _INSTALL = '    GOPROXY="file://${MODULE_CACHE}/cache/download" go install -trimpath -ldflags="-s -w" "${YQ_MODULE}@v${YQ_VERSION}" && \\\n'

    def test_a_compile_that_can_read_the_network_is_caught(self) -> None:
        self.assertIn(self._INSTALL, self.text)
        for old, new in (
            ('GOPROXY="file://${MODULE_CACHE}/cache/download" go install', "go install"),
            ('GOPROXY="file://${MODULE_CACHE}/cache/download" go install', "GOPROXY=https://proxy.golang.org go install"),
            ('GOPROXY="file://${MODULE_CACHE}/cache/download" go install', 'GOPROXY="file://${MODULE_CACHE}/cache/download,https://proxy.golang.org" go install'),
            ('-ldflags="-s -w" "${YQ_MODULE}@v${YQ_VERSION}" &&', '-ldflags="-s -w" "${YQ_MODULE}@latest" &&'),
            # A second compile, from the network, after the one from the cache.
            (self._INSTALL, self._INSTALL + '    go install "${YQ_MODULE}@v${YQ_VERSION}" && \\\n'),
            (self._INSTALL, self._INSTALL + "    go build -o /out/yq . && \\\n"),
            # A proxy for the whole stage.
            (_CHECKSUM_DATABASE_OFF + "\n", _CHECKSUM_DATABASE_OFF + "\nENV GOPROXY=https://example.com\n"),
        ):
            with self.subTest(new=new):
                self._caught(self._COMPILE_PROBLEM, self._changed(old, new))

    def test_a_command_among_the_flags_of_the_compile_is_caught(self) -> None:
        flags = '-trimpath -ldflags="-s -w"'
        self.assertIn(flags, self._INSTALL)
        for new in (
            '-trimpath $(cp /bin/busybox /go/bin/yq) -ldflags="-s -w"',
            '-trimpath `cp /bin/busybox /go/bin/yq` -ldflags="-s -w"',
            # A flag that names a program, on the line and on a continuation line.
            '-trimpath -toolexec=/tmp/x -ldflags="-s -w"',
            '-trimpath -ldflags="-s -w" \\\n    -toolexec=/tmp/x',
            '-trimpath -ldflags="-s -w -extld=/tmp/x"',
        ):
            with self.subTest(new=new):
                self.assertNotEqual([], problems(self._changed(flags, new)))

    def test_a_compile_before_the_checks_is_caught(self) -> None:
        self.assertIn(self._DEPS + self._INSTALL, self.text)
        changed = self._changed(self._DEPS + self._INSTALL, self._INSTALL + self._DEPS)
        self.assertNotEqual([], problems(changed))
        self._caught(self._COMPILE_PROBLEM, changed)

    def test_a_build_with_cgo_or_without_trimpath_is_caught(self) -> None:
        self._caught(self._COMPILE_PROBLEM, self._changed("export CGO_ENABLED=0 GOOS=", "export CGO_ENABLED=1 GOOS="))
        self._caught(self._COMPILE_PROBLEM, self._changed('GOARCH="${TARGETARCH:-amd64}"', "GOARCH=amd64"))
        self._caught(self._COMPILE_PROBLEM, self._changed("    export CGO_ENABLED=0", "    CGO_ENABLED=0"))
        self._caught("yq-builder builds without -trimpath", self._changed("go install -trimpath", "go install"))

    def test_an_output_that_is_not_of_the_checked_module_is_caught(self) -> None:
        problem = _RULES[_OUTPUT]
        for old, new in (
            ('cp "${INSTALLED}" /out/yq &&', 'cp "$(command -v yq)" /out/yq &&'),
            ('cp "${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}/LICENSE" /out/LICENSE &&', "touch /out/LICENSE &&"),
            ('cp "${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}/LICENSE" /out/LICENSE &&', 'cp "$(go env GOROOT)/LICENSE" /out/LICENSE &&'),
        ):
            with self.subTest(new=new):
                self._caught(problem, self._changed(old, new))

    _MODULE_PROBLEM = _RULES[_MODULE_GUARD]
    _MODULE_COMPARE = 'if [ "${BUILT_MODULE}" != "${YQ_MODULE}@v${YQ_VERSION} ${YQ_MODULE_SUM}" ]; then'

    def test_a_binary_that_does_not_name_its_module_and_version_is_not_shipped(self) -> None:
        guard = self.text[self.text.index("    " + self._MODULE_COMPARE) : self.text.index('    BUILT_GO="$(go version /out/yq')]
        self.assertIn("exit 1", guard)
        for old, new in (
            (guard, ""),
            (guard, guard.replace("        exit 1; \\\n", "        true; \\\n")),
            (self._MODULE_COMPARE, 'if [ "${BUILT_MODULE}" != "${BUILT_MODULE}" ]; then'),
            (self._MODULE_COMPARE, 'if [ "${BUILT_MODULE}" != "${YQ_MODULE}@v${YQ_VERSION}" ]; then'),
            (self._MODULE_COMPARE, 'if [ "${BUILT_MODULE}" != "${YQ_MODULE}@(devel) " ]; then'),
            ("""awk '$1 == "mod" { print $2 "@" $3 " " $4 }'""", """awk '$1 == "path" { print $2 }'"""),
            ('BUILT_MODULE="$(go version -m /out/yq |', 'BUILT_MODULE="$(echo "${YQ_MODULE}@v${YQ_VERSION} ${YQ_MODULE_SUM}" |'),
        ):
            with self.subTest(new=new):
                self._caught(self._MODULE_PROBLEM, self._changed(old, new))

    _GUARD_PROBLEM = _RULES[_GO_GUARD]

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
        read = "    BUILT_GO=\"$(go version /out/yq | sed -n 's/^.*: go\\([0-9][0-9.]*\\)$/\\1/p')\" && \\\n"
        self.assertIn(read, self.text)
        # The read moves ahead of the compile: it reads no binary.
        changed = self._changed(read, "").replace(self._INSTALL, read + self._INSTALL, 1)
        self._caught(self._GUARD_PROBLEM, changed)

    _GO_MOD_PROBLEM = _RULES[_GO_MOD]
    _GO_MOD_COMPARE = 'if ! cmp -s "${MODULE_CACHE}/cache/download/${YQ_MODULE}/@v/v${YQ_VERSION}.mod" "${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}/go.mod"; then'

    def _go_mod_guard(self) -> str:
        guard = self.text[self.text.index("    " + self._GO_MOD_COMPARE) : self.text.index(self._DEPS)]
        self.assertIn("exit 1", guard)
        return guard

    def test_a_go_mod_file_of_the_cache_that_is_not_compared_is_caught(self) -> None:
        guard = self._go_mod_guard()
        cached = '"${MODULE_CACHE}/cache/download/${YQ_MODULE}/@v/v${YQ_VERSION}.mod"'
        unpacked = '"${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}/go.mod"'
        for old, new in (
            (guard, ""),
            (guard, guard.replace("        exit 1; \\\n", "        true; \\\n")),
            (guard, guard.replace("    fi && \\\n", "    fi; \\\n")),
            ("if ! cmp -s ", "if cmp -s "),
            ("if ! cmp -s ", "if ! true "),
            # A file compared with itself, and with a file that the module sum does not cover.
            (f"cmp -s {cached} {unpacked}", f"cmp -s {cached} {cached}"),
            (f"cmp -s {cached} {unpacked}", f"cmp -s {unpacked} {unpacked}"),
            (f"cmp -s {cached} {unpacked}", f"cmp -s {cached} /dev/null"),
            # The go.mod file of another version.
            (f"cmp -s {cached}", 'cmp -s "${MODULE_CACHE}/cache/download/${YQ_MODULE}/@v/v4.54.3.mod"'),
        ):
            with self.subTest(new=new):
                self._caught(self._GO_MOD_PROBLEM, self._changed(old, new))

    def test_a_go_mod_comparison_after_the_compile_is_caught(self) -> None:
        guard = self._go_mod_guard()
        # `go install` reads the file: the comparison must be before it.
        changed = self._changed_in(self._changed(guard, ""), self._INSTALL, self._INSTALL + guard)
        self.assertIn(self._INSTALL + guard, changed)
        # The steps after the guard are then out of their order.
        self._caught(self._COMPILE_PROBLEM, changed)
        self._caught(_UNKNOWN_TEXT, changed)

    def test_text_between_the_steps_of_the_run_is_caught(self) -> None:
        sum_guard = "    " + self._SUM_GUARD
        for old, new in (
            # The pin takes the value of the download: the guard compares the download with itself.
            (sum_guard, '    YQ_MODULE_SUM="${MODULE_SUM}" && \\\n' + sum_guard),
            # A file of the checked module changes between the check and the compile.
            (self._INSTALL, '    chmod -R u+w "${MODULE_CACHE}" && echo "package main" > "${MODULE_CACHE}/${YQ_MODULE}@v${YQ_VERSION}/x.go" && \\\n' + self._INSTALL),
            (self._DEPS, self._DEPS + "    true; \\\n"),
            ("    mkdir -p /out && \\\n", "    mkdir -p /out && : > /out/yq && \\\n"),
            ("        exit 1; \\\n    fi\n\n# The image continues here", "        exit 1; \\\n    fi; cp /bin/busybox /out/yq\n\n# The image continues here"),
            ("RUN YQ_MODULE=github.com/mikefarah/yq/v4 &&", "RUN --mount=type=bind,target=/go/pkg/mod YQ_MODULE=github.com/mikefarah/yq/v4 &&"),
        ):
            with self.subTest(new=new):
                self._caught(_UNKNOWN_TEXT, self._changed(old, new))
        # The first two are the changes of a review: each is unknown text and nothing else.
        for old, new in (
            (sum_guard, '    YQ_MODULE_SUM="${MODULE_SUM}" && \\\n' + sum_guard),
            (self._INSTALL, '    chmod -R u+w "${MODULE_CACHE}" && \\\n' + self._INSTALL),
        ):
            with self.subTest(only=new):
                self.assertEqual([p[: len(_UNKNOWN_TEXT)] for p in problems(self._changed(old, new))], [_UNKNOWN_TEXT])

    def test_a_guard_message_that_runs_a_command_is_caught(self) -> None:
        message = "the go.mod file the module proxy gave for"
        for new in ("$(cp /bin/busybox /out/yq) the go.mod file", "`cp /bin/busybox /out/yq` the go.mod file", 'x"; cp /bin/busybox /out/yq; echo "the go.mod file'):
            with self.subTest(new=new):
                self._caught(self._GO_MOD_PROBLEM, self._changed(message, new + " the module proxy gave for"))

    def test_a_sed_expression_that_does_not_read_the_download_is_caught(self) -> None:
        sum_sed = """sed -n 's/^[[:space:]]*"Sum": "\\([^"]*\\)".*$/\\1/p')" && \\\n"""
        self.assertIn(sum_sed, self.text)
        for new in (
            # Prints the pin for each line, the sum of the go.mod file, each line.
            """sed -n "s|.*|${YQ_MODULE_SUM}|p;q")" && \\\n""",
            """sed -n 's/^[[:space:]]*"GoModSum": "\\([^"]*\\)".*$/\\1/p')" && \\\n""",
            """sed -n 'p')" && \\\n""",
        ):
            with self.subTest(new=new):
                self._caught(self._FETCH_PROBLEM, self._changed(sum_sed, new))
        go_sed = """sed -n 's/^.*: go\\([0-9][0-9.]*\\)$/\\1/p')" && \\\n"""
        self.assertIn(go_sed, self.text)
        self._caught(self._GUARD_PROBLEM, self._changed(go_sed, """sed -n 's/^.*$/9.9.9/p')" && \\\n"""))

    def test_another_binary_or_a_missing_log_line_is_caught(self) -> None:
        for old, new in (
            ('INSTALLED="$(go env GOPATH)/bin/yq" &&', 'INSTALLED="$(go env GOROOT)/bin/go" &&'),
            ('then INSTALLED="$(go env GOPATH)/bin/${GOOS}_${GOARCH}/yq"; fi', 'then INSTALLED="$(go env GOROOT)/bin/gofmt"; fi'),
            ('if [ ! -f "${INSTALLED}" ]; then', 'if [ -f "${INSTALLED}" ]; then'),
            ("    mkdir -p /out && \\\n", ""),
        ):
            with self.subTest(new=new):
                self._caught(_RULES[_OUTPUT], self._changed(old, new))
        self._caught(_RULES[_LOG], self._changed("    go version -m /out/yq && \\\n", ""))
        self._caught(_RULES[_LOG], self._changed("    go version -m /out/yq && \\\n", "    go version /out/yq && \\\n"))

    def test_an_instruction_that_the_stage_does_not_have_is_caught(self) -> None:
        pin = "ARG YQ_MIN_GO_VERSION="
        for line in (
            # The RUN reads an ENV before an ARG of the same name; a shell that is not sh.
            "ENV YQ_MODULE_SUM=h1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n",
            'SHELL ["/bin/true"]\n',
            "ARG GOFLAGS=-modcacherw\n",
            "ENV GOFLAGS=-modcacherw\n",
            "WORKDIR /go/pkg/mod\n",
            "USER nobody\n",
            "ONBUILD RUN true\n",
        ):
            with self.subTest(line=line):
                self._caught(_UNKNOWN_INSTRUCTION, self._changed(pin, line + pin))
        self._caught(_UNKNOWN_INSTRUCTION, self._changed(pin, "VOLUME /out\\n" + pin))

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
        digest = "@sha256:" + "a" * 64
        for tag in ("1.27.4-alpine", "1.27.4", "1.26.12-alpine", "1.27.4-alpine" + digest, "1.27.4" + digest):
            with self.subTest(tag=tag):
                changed = self._changed(pin, f"ARG {_GOLANG_VERSION_ARG}={tag}")
                self._caught(f"GOLANG_VERSION names a Go below YQ_MIN_GO_VERSION: {tag}", changed)
        # Tags that no default can be, so a later bump of the default leaves each a change.
        for tag in ("1.27.99-alpine", "1.99-alpine", "1.99.0-alpine", "1.99rc1-alpine", "1.27.99-alpine" + digest, "1.99-alpine" + digest):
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
            "COPY --from=yq-builder /out /usr/src/yq\n",
            "RUN --mount=type=bind,from=yq-builder,source=/usr/local/go,target=/mnt cp -a /mnt /usr/local/go\n",
        ):
            with self.subTest(line=line):
                changed = self._changed(_BINARY_COPY + "\n", _BINARY_COPY + "\n" + line)
                self._caught("the image takes other than", changed)

    def test_a_license_text_from_elsewhere_is_caught(self) -> None:
        for new in (
            "COPY --from=base --chmod=0644 /usr/share/common-licenses/MIT /usr/share/licenses/yq/LICENSE",
            "COPY --from=yq-builder /out/LICENSE /usr/share/licenses/yq/LICENSE",
            "COPY --from=yq-builder --chmod=0644 /usr/local/go/LICENSE /usr/share/licenses/yq/LICENSE",
        ):
            with self.subTest(new=new):
                self._caught("the image takes other than", self._changed(_LICENSE_COPY, new))

    def test_a_missing_version_check_is_caught(self) -> None:
        self._caught("the image does not run `yq --version`", self._changed("    yq --version && \\\n", ""))


if __name__ == "__main__":
    unittest.main()
