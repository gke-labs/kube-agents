"""The GitHub token minter image is minty compiled from upstream's source with this repository's modules.

Upstream's image has the binary upstream compiled on the day of its tag, with
the Go standard library and the modules of that day, and a scanner reports
their CVEs for /minty until upstream tags again. So
deploy/github-token-minter/Dockerfile compiles upstream's source with the Go
builder image, and with the modules of deploy/github-token-minter/go.mod,
which are newer than those of upstream's go.mod.

That go.mod is a module with no Go source. It requires upstream's module at
the commit of the tag and names upstream's command as its tool. A build of the
command from it writes upstream's module, version and sum into the Go build
information of the binary, where a build in a copy of the source writes
`(devel)`.

These tests read the Dockerfile as instructions, and go.mod and go.sum beside
it, and hold:

- the four `MINTY_` pins are a pseudo-version, an `h1:` module hash, a tag and
  a commit, and the pseudo-version ends in the first characters of the commit;
- go.mod requires upstream's module at that pseudo-version, go.sum has the
  hash for it, go.mod names the command as its tool and has no `replace`;
- the builder stage starts from the Go builder pair on the build platform and
  sets `GOTOOLCHAIN=local`, `GOFLAGS=-mod=readonly` and `GOSUMDB=off` before
  its first RUN, so go.sum is the check on each file the build downloads;
- it takes go.mod and go.sum from the build context before that RUN, and
  nothing else;
- the RUN has its steps in their order: the guard on the commit, the download
  with the guard on the sum, upstream's tests, the build list with the guard
  on the module version, the compile with no network, cgo off, `-trimpath` and
  upstream's `-X` values, then the guards on the binary (module, linked
  modules, Go floor);
- the stage runs no Go command that changes go.mod or installs another way,
  and no other download;
- `MINTY_MIN_GO_VERSION` is at or above the floor below, and a
  `GOLANG_VERSION` default that names a patch is at or above that ARG;
- the license notices come from hack/licenses/notices.sh over the same
  command, with no network;
- the image starts from the distroless pair, takes the binary and the notices
  from the builder and nothing else, runs as a user that is not root, and has
  upstream's two ENV values, ENTRYPOINT and CMD.

Raise `_GO_FLOOR` when a later Go patch corrects a finding that a scanner
reports for minty, so that `MINTY_MIN_GO_VERSION` cannot go back below it.

Each check also runs against a changed copy that breaks it.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from test_agent_image_npm_layers import _stages

_DIR = Path(__file__).resolve().parents[1] / "deploy" / "github-token-minter"
_DOCKERFILE = _DIR / "Dockerfile"
_GO_MOD = _DIR / "go.mod"
_GO_SUM = _DIR / "go.sum"

# The Go patch the repository's other from-source binaries have as their floor
# (tests/test_sandbox_yq_from_source.py).
_GO_FLOOR = (1, 27, 5)

_MODULE = "github.com/abcxyz/github-token-minter"
_COMMAND = f"{_MODULE}/cmd/minty"
_BUILDER_STAGE = "minty-builder"
_TOOL_STAGE = "licenses-tool"
_BUILDER_FROM = "FROM --platform=$BUILDPLATFORM ${GOLANG_IMAGE}:${GOLANG_VERSION} AS minty-builder"
_IMAGE_FROM = "FROM ${DISTROLESS_IMAGE}:${DISTROLESS_VERSION}"
_ENV_PINS = ("ENV GOTOOLCHAIN=local", "ENV GOFLAGS=-mod=readonly", "ENV GOSUMDB=off")
_MODULE_FILES_COPY = "COPY deploy/github-token-minter/go.mod deploy/github-token-minter/go.sum ./"
# What the builder stage may take: the two module files, then, after the
# compile, the license tool of the stage that builds it and the three files of
# the notices.
_BUILDER_COPIES = (
    _MODULE_FILES_COPY,
    "COPY --from=licenses-tool /usr/local/bin/go-licenses /usr/local/bin/go-licenses",
    "COPY hack/licenses/notices.sh hack/licenses/allowed-licenses.txt /licenses/",
    "COPY LICENSE /licenses/LICENSE",
)
_IMAGE_INSTRUCTIONS = (
    _IMAGE_FROM,
    "WORKDIR /",
    "COPY --from=minty-builder /out/minty /minty",
    "COPY --from=minty-builder /out/licenses/ /usr/share/licenses/kube-agents/",
    "ENV CONFIGS_DIR=/configs",
    "ENV PORT=8080",
    'ENTRYPOINT ["/minty"]',
    'CMD ["server", "run"]',
)
_USER = re.compile(r"USER (\d+):(\d+)")
_ROOT_ID = 0

_VERSION_ARG = "MINTY_MODULE_VERSION"
_SUM_ARG = "MINTY_MODULE_SUM"
_TAG_ARG = "MINTY_UPSTREAM_TAG"
_COMMIT_ARG = "MINTY_UPSTREAM_COMMIT"
_MIN_GO_ARG = "MINTY_MIN_GO_VERSION"
_GOLANG_VERSION_ARG = "GOLANG_VERSION"
# A pseudo-version: a base version, the time of the commit, twelve characters of its hash.
_PSEUDO_VERSION = re.compile(r"v\d+\.\d+\.\d+-(?:0\.)?\d{14}-([0-9a-f]{12})")
_PSEUDO_VERSION_COMMIT_LENGTH = 12
# The hash of a module as go.sum has it: `h1:` and a sha256 in base64.
_MODULE_SUM = re.compile(r"h1:[A-Za-z0-9+/]{43}=")
_TAG = re.compile(r"v\d+\.\d+\.\d+")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# A builder tag that names a patch (`1.27.5-alpine`), with or without the digest of the pin after it.
_PATCH_TAG = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:[-@]\S+)?")

_VERSIONED = '"${MINTY_MODULE}@${MINTY_MODULE_VERSION}"'
_LDFLAGS = (
    '-ldflags="-s -w -X=${MINTY_MODULE}/pkg/version.Name=github-token-minter-server'
    " -X=${MINTY_MODULE}/pkg/version.Version=${MINTY_UPSTREAM_TAG#v}"
    ' -X=${MINTY_MODULE}/pkg/version.Commit=${MINTY_UPSTREAM_COMMIT}"'
)
# The parts of the compile RUN, in the order it must have them, each with what it is.
_STEPS = (
    ("the module", f"RUN MINTY_MODULE={_MODULE} &&"),
    (
        "the guard on the commit",
        'if [ "${MINTY_MODULE_VERSION##*-}" != "$(printf \'%.12s\' "${MINTY_UPSTREAM_COMMIT}")" ]; then',
    ),
    ("the download", f'MODULE_SUM="$(go mod download -json {_VERSIONED} | tee /dev/stderr'),
    ("the guard on the sum", 'if [ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${MINTY_MODULE_SUM}" ]; then'),
    ("upstream's tests", 'go test "${MINTY_MODULE}/..." &&'),
    ("the target platform", 'export CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${TARGETARCH:-amd64}" &&'),
    (
        "the build list",
        "go list -deps -f '{{with .Module}}{{.Path}} {{.Version}}{{end}}' \"${MINTY_MODULE}/cmd/minty\""
        " | sort -u > /tmp/build-list &&",
    ),
    (
        "the guard on the module version",
        'if ! grep -q -x -F "${MINTY_MODULE} ${MINTY_MODULE_VERSION}" /tmp/build-list; then',
    ),
    ("the compile", f'GOPROXY=off go build -trimpath {_LDFLAGS} -o /out/minty "${{MINTY_MODULE}}/cmd/minty" &&'),
    ("the build log", "go version -m /out/minty &&"),
    (
        "the guard on the module of the binary",
        'if [ "${BUILT_MODULE}" != "${MINTY_MODULE}@${MINTY_MODULE_VERSION} ${MINTY_MODULE_SUM}" ]; then',
    ),
    ("the guard on the linked modules", "if ! cmp -s /tmp/build-list /tmp/built-list; then"),
    (
        "the guard on the Go version",
        'if [ -z "${BUILT_GO}" ] || [ "$(printf \'%s\\n%s\\n\' "${MINTY_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)"'
        ' != "${MINTY_MIN_GO_VERSION}" ]; then',
    ),
)
# Each guard ends the build: the number of `exit 1` the compile RUN must have.
_GUARDS = sum(1 for name, _ in _STEPS if name.startswith("the guard"))
_GUARD_EXIT = "exit 1; fi"
# Commands the stage must not run: they change go.mod or go.sum, build another
# way, or download outside Go.
_FORBIDDEN = re.compile(r"\bgo (?:install|get|mod tidy|mod edit|work)\b|-mod=mod\b|\b(?:curl|wget|git clone)\b")
_NOTICES_RUN = (
    "RUN GOPROXY=off",
    "/licenses/notices.sh save . /out/licenses github.com/abcxyz/github-token-minter/cmd/minty &&",
    "test -f /out/licenses/third_party/github.com/abcxyz/github-token-minter/LICENSE",
)
_TOOL_DIRECTIVE = f"tool {_COMMAND}"
# go.mod permits spaces and tabs before a directive, and a `replace ( ... )` block.
_REPLACE = re.compile(r"^[ \t]*replace\b", re.MULTILINE)


def _spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _args(stage: list[str]) -> dict[str, str]:
    found = {}
    for instruction in stage:
        match = re.fullmatch(r"ARG ([A-Z_]+)=(\S+)", _spaces(instruction))
        if match:
            found[match.group(1)] = match.group(2)
    return found


def _numbers(match: re.Match) -> tuple[int, ...]:
    return tuple(int(part) for part in match.groups()[:3])


def problems(dockerfile: str, go_mod: str, go_sum: str) -> list[str]:
    found: list[str] = []
    stages = {name: [_spaces(i) for i in stage] for name, stage in _stages(dockerfile).items()}
    builder = stages.get(_BUILDER_STAGE)
    if builder is None:
        return [f"there is no {_BUILDER_STAGE} stage"]
    if _TOOL_STAGE not in stages:
        found.append(f"there is no {_TOOL_STAGE} stage")
    if builder[0] != _BUILDER_FROM:
        found.append(f"{_BUILDER_STAGE} does not start with {_BUILDER_FROM!r}: {builder[0]!r}")

    args = _args(builder)
    version, module_sum = args.get(_VERSION_ARG, ""), args.get(_SUM_ARG, "")
    tag, commit = args.get(_TAG_ARG, ""), args.get(_COMMIT_ARG, "")
    pseudo = _PSEUDO_VERSION.fullmatch(version)
    if not pseudo:
        found.append(f"{_VERSION_ARG} is not a pseudo-version: {version!r}")
    if not _MODULE_SUM.fullmatch(module_sum):
        found.append(f"{_SUM_ARG} is not an h1: module hash: {module_sum!r}")
    if not _TAG.fullmatch(tag):
        found.append(f"{_TAG_ARG} is not a tag: {tag!r}")
    if not _COMMIT.fullmatch(commit):
        found.append(f"{_COMMIT_ARG} is not a commit: {commit!r}")
    elif pseudo and pseudo.group(1) != commit[:_PSEUDO_VERSION_COMMIT_LENGTH]:
        found.append(f"{_VERSION_ARG} ({version}) does not end in the first characters of {_COMMIT_ARG} ({commit})")

    if not re.search(rf"^\s*{re.escape(_MODULE)} {re.escape(version)}(?: // indirect)?$", go_mod, re.MULTILINE):
        found.append(f"go.mod does not require {_MODULE} at {_VERSION_ARG} ({version})")
    if f"{_MODULE} {version} {module_sum}" not in go_sum.splitlines():
        found.append(f"go.sum does not have {_SUM_ARG} ({module_sum}) for {_MODULE} {version}")
    if _TOOL_DIRECTIVE not in go_mod.splitlines():
        found.append(f"go.mod does not have the line {_TOOL_DIRECTIVE!r}")
    if _REPLACE.search(go_mod):
        found.append("go.mod has a replace directive: the build would read a module that go.sum does not check")

    runs = [index for index, instruction in enumerate(builder) if instruction.startswith("RUN ")]
    if len(runs) != 2:
        return found + [f"{_BUILDER_STAGE} has {len(runs)} RUN instructions, not the compile and the notices"]
    compile_at, notices_at = runs
    compile_run, notices_run = builder[compile_at], builder[notices_at]

    for pin in _ENV_PINS:
        if pin not in builder[:compile_at]:
            found.append(f"{_BUILDER_STAGE} does not have {pin!r} before its first RUN")
    copies = tuple(i for i in builder if i.startswith(("COPY ", "ADD ")))
    if copies != _BUILDER_COPIES:
        found.append(f"{_BUILDER_STAGE} copies {copies}, not {_BUILDER_COPIES}")
    if _MODULE_FILES_COPY not in builder[:compile_at]:
        found.append(f"{_BUILDER_STAGE} does not take go.mod and go.sum before its first RUN")
    if [i for i in builder[:compile_at] if i.startswith("COPY ") and i != _MODULE_FILES_COPY]:
        found.append(f"{_BUILDER_STAGE} takes more than go.mod and go.sum before the compile")

    at = 0
    for name, step in _STEPS:
        where = compile_run.find(step, at)
        if where < 0:
            found.append(f"the compile RUN does not have {name} at its place: {step}")
        else:
            at = where + len(step)
    if compile_run.count(_GUARD_EXIT) < _GUARDS:
        found.append(f"the compile RUN has fewer than {_GUARDS} guards that end the build")
    for index in runs:
        forbidden = _FORBIDDEN.search(builder[index])
        if forbidden:
            found.append(f"{_BUILDER_STAGE} runs {forbidden.group(0)!r}")
    for part in _NOTICES_RUN:
        if part not in notices_run:
            found.append(f"the notices RUN does not have: {part}")

    floor = _RELEASE.fullmatch(args.get(_MIN_GO_ARG, ""))
    if not floor:
        found.append(f"{_MIN_GO_ARG} is not a Go release: {args.get(_MIN_GO_ARG)!r}")
    elif _numbers(floor) < _GO_FLOOR:
        found.append(f"{_MIN_GO_ARG} is {args[_MIN_GO_ARG]}, below {'.'.join(map(str, _GO_FLOOR))}")
    golang = re.search(rf"^ARG {_GOLANG_VERSION_ARG}=(\S+)$", dockerfile, re.MULTILINE)
    patch = _PATCH_TAG.fullmatch(golang.group(1)) if golang else None
    if floor and patch and _numbers(patch) < _numbers(floor):
        found.append(f"{_GOLANG_VERSION_ARG} defaults to {golang.group(1)}, a Go below {_MIN_GO_ARG}")

    image = list(stages.values())[-1]
    users = [i for i in image if i.startswith("USER ")]
    if tuple(i for i in image if not i.startswith("USER ")) != _IMAGE_INSTRUCTIONS:
        found.append(f"the image stage is {image}, not {_IMAGE_INSTRUCTIONS} and a USER")
    user = _USER.fullmatch(users[0]) if len(users) == 1 else None
    if not user or _ROOT_ID in (int(user.group(1)), int(user.group(2))):
        found.append(f"the image does not name one numeric user that is not root: {users}")
    return found


class GithubTokenMinterFromSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dockerfile = _DOCKERFILE.read_text()
        cls.go_mod = _GO_MOD.read_text()
        cls.go_sum = _GO_SUM.read_text()

    def _problems(self, dockerfile: str | None = None, go_mod: str | None = None, go_sum: str | None = None):
        return problems(
            self.dockerfile if dockerfile is None else dockerfile,
            self.go_mod if go_mod is None else go_mod,
            self.go_sum if go_sum is None else go_sum,
        )

    def _changed(self, old: str, new: str) -> str:
        self.assertIn(old, self.dockerfile)
        return self.dockerfile.replace(old, new)

    def _assert_caught(self, old: str, new: str, expected: str) -> None:
        found = self._problems(self._changed(old, new))
        self.assertTrue(any(expected in problem for problem in found), found)

    def test_the_dockerfile_compiles_minty_from_its_pinned_module(self) -> None:
        self.assertEqual(self._problems(), [])

    def test_a_pin_that_is_not_what_it_names_is_caught(self) -> None:
        self._assert_caught("MINTY_MODULE_VERSION=v0.0.25-0.", "MINTY_MODULE_VERSION=v2.7.1 #", "is not a pseudo-version")
        self._assert_caught("MINTY_MODULE_SUM=h1:", "MINTY_MODULE_SUM=sha256:", "is not an h1: module hash")
        self._assert_caught("MINTY_UPSTREAM_TAG=v", "MINTY_UPSTREAM_TAG=main-", "is not a tag")
        self._assert_caught("MINTY_UPSTREAM_COMMIT=dc0522c3787a", "MINTY_UPSTREAM_COMMIT=dc0522", "is not a commit")

    def test_a_commit_that_is_not_the_one_of_the_module_version_is_caught(self) -> None:
        self._assert_caught(
            "MINTY_UPSTREAM_COMMIT=dc0522c3787a", "MINTY_UPSTREAM_COMMIT=aaaaaaaaaaaa", "does not end in the first characters"
        )

    def test_module_files_that_do_not_agree_with_the_pins_are_caught(self) -> None:
        version = re.search(rf"ARG {_VERSION_ARG}=(\S+)", self.dockerfile).group(1)
        found = self._problems(go_mod=self.go_mod.replace(f"{_MODULE} {version}", f"{_MODULE} v0.0.24"))
        self.assertTrue(any("go.mod does not require" in problem for problem in found), found)
        found = self._problems(go_sum=self.go_sum.replace(f"{_MODULE} {version} h1:", f"{_MODULE} {version} h1:A"))
        self.assertTrue(any("go.sum does not have" in problem for problem in found), found)
        found = self._problems(go_mod=self.go_mod.replace(_TOOL_DIRECTIVE, ""))
        self.assertTrue(any("go.mod does not have the line" in problem for problem in found), found)
        for replace in ("replace golang.org/x/net => ../net", "\treplace golang.org/x/net => ../net", "  replace (\n\tgolang.org/x/net => ../net\n)"):
            with self.subTest(replace=replace):
                found = self._problems(go_mod=self.go_mod + "\n" + replace + "\n")
                self.assertTrue(any("replace directive" in problem for problem in found), found)
        found = self._problems(go_sum=self.go_sum.replace(f"{_MODULE} {version} h1:", f"fork.example/{_MODULE} {version} h1:"))
        self.assertTrue(any("go.sum does not have" in problem for problem in found), found)
        self.assertEqual(self._problems(go_sum=self.go_sum.rstrip("\n")), [])

    def test_a_stage_that_can_change_or_skip_go_sum_is_caught(self) -> None:
        for pin in _ENV_PINS:
            with self.subTest(pin=pin):
                self._assert_caught(pin + "\n", "", f"does not have {pin!r}")
        self._assert_caught("ENV GOFLAGS=-mod=readonly", "ENV GOFLAGS=-mod=mod", "does not have 'ENV GOFLAGS=-mod=readonly'")
        self._assert_caught('go test "${MINTY_MODULE}/..." &&', 'go mod tidy && go test "${MINTY_MODULE}/..." &&', "runs 'go mod tidy'")
        self._assert_caught('go test "${MINTY_MODULE}/..." &&', 'go get -u tool && go test "${MINTY_MODULE}/..." &&', "runs 'go get'")

    def test_a_builder_that_reads_more_of_the_build_context_is_caught(self) -> None:
        self._assert_caught(_MODULE_FILES_COPY, _MODULE_FILES_COPY + "\nCOPY deploy/ /src/", "copies")

    def test_a_builder_that_is_not_the_go_pin_on_the_build_platform_is_caught(self) -> None:
        self._assert_caught(_BUILDER_FROM, "FROM golang:latest AS minty-builder", "does not start with")

    def test_a_step_that_is_missing_or_out_of_order_is_caught(self) -> None:
        self._assert_caught('    go test "${MINTY_MODULE}/..." && \\\n', "", "upstream's tests")
        self._assert_caught("GOPROXY=off go build", "go build", "the compile")
        self._assert_caught("go build -trimpath", "go build", "the compile")
        self._assert_caught("export CGO_ENABLED=0", "export CGO_ENABLED=1", "the target platform")
        self._assert_caught("pkg/version.Version=${MINTY_UPSTREAM_TAG#v}", "pkg/version.Version=dev", "the compile")
        self._assert_caught("if ! cmp -s /tmp/build-list /tmp/built-list; then", "if false; then", "the linked modules")
        self._assert_caught(
            'if [ "${BUILT_MODULE}" != "${MINTY_MODULE}@${MINTY_MODULE_VERSION} ${MINTY_MODULE_SUM}" ]; then',
            "if false; then",
            "the module of the binary",
        )

    def test_a_guard_that_does_not_end_the_build_is_caught(self) -> None:
        text = self.dockerfile.replace("        exit 1; \\\n    fi && \\\n    MODULE_SUM=", "    fi && \\\n    MODULE_SUM=")
        self.assertNotEqual(text, self.dockerfile)
        found = self._problems(text)
        self.assertTrue(any("guards that end the build" in problem for problem in found), found)

    def test_a_floor_below_the_fixed_go_is_caught(self) -> None:
        self._assert_caught("MINTY_MIN_GO_VERSION=1.27.5", "MINTY_MIN_GO_VERSION=1.27.4", "below 1.27.5")
        self._assert_caught("MINTY_MIN_GO_VERSION=1.27.5", "MINTY_MIN_GO_VERSION=1.9.10", "below 1.27.5")

    def test_a_builder_tag_that_names_a_go_below_the_floor_is_caught(self) -> None:
        # The full line of the pin, whatever its form: a later pin can name a minor version only, or have no suffix.
        pins = re.findall(rf"^ARG {_GOLANG_VERSION_ARG}=\S+$", self.dockerfile, re.MULTILINE)
        self.assertEqual(len(pins), 1, pins)
        digest = "@sha256:" + "a" * 64
        # Patch tags of a Go below each floor that this file can have.
        for tag in ("1.26.12-alpine", "1.26.12", "1.9.10-alpine", "1.26.12-alpine" + digest, "1.26.12" + digest):
            with self.subTest(tag=tag):
                found = self._problems(self.dockerfile.replace(pins[0], f"ARG {_GOLANG_VERSION_ARG}={tag}"))
                self.assertTrue(any(f"defaults to {tag}, a Go below" in problem for problem in found), found)
        # Tags that no default can be, so a later bump of the default leaves each a change.
        for tag in ("1.99.0-alpine", "1.99-alpine", "1.99.0", "1.99-alpine" + digest):
            with self.subTest(tag=tag):
                changed = self.dockerfile.replace(pins[0], f"ARG {_GOLANG_VERSION_ARG}={tag}")
                self.assertNotEqual(changed, self.dockerfile)
                self.assertFalse([problem for problem in self._problems(changed) if "a Go below" in problem])

    def test_notices_from_another_command_or_with_a_network_are_caught(self) -> None:
        self._assert_caught("RUN GOPROXY=off GOARCH=", "RUN GOARCH=", "the notices RUN does not have")
        self._assert_caught("/out/licenses github.com/abcxyz/github-token-minter/cmd/minty", "/out/licenses ./...", "the notices RUN")

    def test_an_image_that_ships_more_or_runs_as_root_is_caught(self) -> None:
        self._assert_caught("COPY --from=minty-builder /out/minty /minty", "COPY --from=minty-builder /go /go", "the image stage is")
        self._assert_caught("USER 65532:65532", "USER 0:0", "not root")
        self._assert_caught("USER 65532:65532\n", "", "not root")
        self._assert_caught('ENTRYPOINT ["/minty"]', 'ENTRYPOINT ["/bin/sh"]', "the image stage is")
        self._assert_caught("ENV PORT=8080", "ENV PORT=80", "the image stage is")


if __name__ == "__main__":
    unittest.main()
