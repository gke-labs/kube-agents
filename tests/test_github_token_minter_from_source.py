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
  hash for it, go.mod names the command as its tool and has no `replace`,
  each read as a directive (its keyword, then its one-line argument or the
  lines of its block), so an `exclude` line is no requirement;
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
- the stage has no instruction but these (the three ENV pins once each, the
  known ARGs, its WORKDIR and COPYs, the two RUNs), the compile RUN is its
  known commands and nothing else, each guard ending the build itself, and the
  stage's Go commands are exactly the download, the tests, the build list, the
  compile and the reads of the binary: no other Go command or download;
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
# How each guard ends the build: its own message, then `exit 1` (the guard on
# the linked modules also prints the difference first).
_GUARD_END = r'echo "(?:[^"$`\\]|\$(?!\())*" >&2; (?:diff /tmp/build-list /tmp/built-list >&2; )?exit 1; fi'
_GUARD_PREFIX = "the guard"


def _literal(text: str) -> re.Pattern:
    return re.compile(re.escape(text))


def _guard(condition: str) -> re.Pattern:
    return re.compile(re.escape(f"if {condition}; then ") + _GUARD_END)


# Each command of the compile RUN, as the RUN joins them with ` && `, in the
# order it must have them, each with what it is. The RUN is these and nothing
# else: another command (`apk add`, `go run`, a second `go build`) is reported.
_STEPS = (
    ("the module", _literal(f"RUN MINTY_MODULE={_MODULE}")),
    (
        "the guard on the commit",
        _guard('[ "${MINTY_MODULE_VERSION##*-}" != "$(printf \'%.12s\' "${MINTY_UPSTREAM_COMMIT}")" ]'),
    ),
    (
        "the download",
        _literal(
            f'MODULE_SUM="$(go mod download -json {_VERSIONED} | tee /dev/stderr'
            " | sed -n 's/^[[:space:]]*\"Sum\": \"\\([^\"]*\\)\".*$/\\1/p')\""
        ),
    ),
    ("the guard on the sum", _guard('[ -z "${MODULE_SUM}" ] || [ "${MODULE_SUM}" != "${MINTY_MODULE_SUM}" ]')),
    ("upstream's tests", _literal('go test "${MINTY_MODULE}/..."')),
    ("the target platform", _literal('export CGO_ENABLED=0 GOOS="${TARGETOS:-linux}" GOARCH="${TARGETARCH:-amd64}"')),
    (
        "the build list",
        _literal(
            "go list -deps -f '{{with .Module}}{{.Path}} {{.Version}}{{end}}' \"${MINTY_MODULE}/cmd/minty\""
            " | sort -u > /tmp/build-list"
        ),
    ),
    ("the guard on the module version", _guard('! grep -q -x -F "${MINTY_MODULE} ${MINTY_MODULE_VERSION}" /tmp/build-list')),
    ("the output directory", _literal("mkdir -p /out")),
    ("the compile", _literal(f'GOPROXY=off go build -trimpath {_LDFLAGS} -o /out/minty "${{MINTY_MODULE}}/cmd/minty"')),
    ("the binary", _literal("test -f /out/minty")),
    ("the build log", _literal("go version -m /out/minty")),
    (
        "the module of the binary",
        _literal("BUILT_MODULE=\"$(go version -m /out/minty | awk '$1 == \"mod\" { print $2 \"@\" $3 \" \" $4 }')\""),
    ),
    (
        "the guard on the module of the binary",
        _guard('[ "${BUILT_MODULE}" != "${MINTY_MODULE}@${MINTY_MODULE_VERSION} ${MINTY_MODULE_SUM}" ]'),
    ),
    (
        "the linked modules",
        _literal(
            "go version -m /out/minty | awk '$1 == \"mod\" || $1 == \"dep\" { print $2 \" \" $3 }' | sort -u > /tmp/built-list"
        ),
    ),
    ("the guard on the linked modules", _guard("! cmp -s /tmp/build-list /tmp/built-list")),
    ("the Go of the binary", _literal("BUILT_GO=\"$(go version /out/minty | sed -n 's/^.*: go\\([0-9][0-9.]*\\)$/\\1/p')\"")),
    (
        "the guard on the Go version",
        _guard(
            '[ -z "${BUILT_GO}" ] || [ "$(printf \'%s\\n%s\\n\' "${MINTY_MIN_GO_VERSION}" "${BUILT_GO}" | sort -V | head -n1)"'
            ' != "${MINTY_MIN_GO_VERSION}" ]'
        ),
    ),
)
# The Go commands of the builder stage, in their order: no other one may fetch,
# build, test or change go.mod.
_GO_COMMAND = re.compile(r"\bgo (?:install|get|run|build|test|list|work|generate|tool|vet|env|clean|version|mod [a-z]+)\b")
_GO_COMMANDS = ["go mod download", "go test", "go list", "go build"] + ["go version"] * 4
# Commands the stage must not run: they change go.mod or go.sum, build another
# way, or download outside Go. The closed checks refuse them too; this names them.
_FORBIDDEN = re.compile(r"\bgo (?:install|get|mod tidy|mod edit|work)\b|-mod=mod\b|\b(?:curl|wget|git clone)\b")
# The notices RUN, command by command, and nothing else.
_NOTICES_RUN = (
    'RUN GOPROXY=off GOARCH="${TARGETARCH:-amd64}" GO_LICENSES_BIN=/usr/local/bin/go-licenses'
    " LICENSE_FILE=/licenses/LICENSE /licenses/notices.sh save . /out/licenses github.com/abcxyz/github-token-minter/cmd/minty",
    "test -f /out/licenses/third_party/github.com/abcxyz/github-token-minter/LICENSE",
)
_COMMAND_JOIN = " && "
# The ARGs of the builder stage: the platform and the pins. An ENV of the same
# name would win over an ARG, and the stage has no ENV but the three pins.
_BUILDER_ARGS = frozenset({"TARGETOS", "TARGETARCH", "MINTY_MODULE_VERSION", "MINTY_MODULE_SUM", "MINTY_UPSTREAM_TAG",
                           "MINTY_UPSTREAM_COMMIT", "MINTY_MIN_GO_VERSION"})
_BUILDER_WORKDIR = "WORKDIR /build"
_UNKNOWN_INSTRUCTION = f"{_BUILDER_STAGE} has an instruction this test does not know"
_UNKNOWN_COMMAND = "the compile RUN has a command this test does not know"


def _unquoted(line: str) -> str:
    """A directive's argument with the quotes go.mod allows around a path or version taken off."""
    return " ".join(word.strip('"`') for word in line.split())


def go_mod_directives(text: str) -> list[tuple[str, list[str]]]:
    """Each directive of a go.mod: its keyword, and its one-line argument or the lines of its block.

    Comments (`// indirect` included) and blank lines are dropped, and spaces collapsed.
    """
    found: list[tuple[str, list[str]]] = []
    block: tuple[str, list[str]] | None = None
    for raw in text.splitlines():
        line = " ".join(raw.split("//", 1)[0].split())
        if not line:
            continue
        if block is not None:
            if line == ")":
                found.append(block)
                block = None
            else:
                block[1].append(line)
            continue
        # The keyword ends where its letters do, so `replace(` opens a block as `replace (` does.
        keyword, argument = re.match(r"([A-Za-z]*)\s*(.*)", line).groups()
        if argument == "(":
            block = (keyword, [])
        else:
            found.append((keyword, [argument]))
    if block is not None:
        found.append(block)
    return found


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


def _compile_faults(run: str) -> list[str]:
    """What is wrong with the compile RUN: each step it lacks at its place, each guard that does not end the build,
    and each command between the steps that is not one of them."""
    found: list[str] = []
    commands = run.split(_COMMAND_JOIN)
    place = 0
    for name, step in _STEPS:
        at = next((n for n in range(place, len(commands)) if step.fullmatch(commands[n])), None)
        if at is None:
            condition = step.pattern.split(re.escape("; then "), 1)[0] if name.startswith(_GUARD_PREFIX) else None
            if condition and any(re.match(condition, command) for command in commands[place:]):
                found.append(f"{name} is not one of the guards that end the build with its own exit 1")
            else:
                found.append(f"the compile RUN does not have {name} at its place")
            continue
        found.extend(f"{_UNKNOWN_COMMAND}: {command[:80]}" for command in commands[place:at])
        place = at + 1
    found.extend(f"{_UNKNOWN_COMMAND}: {command[:80]}" for command in commands[place:])
    return found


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

    directives = go_mod_directives(go_mod)
    requirements = [_unquoted(line).split() for keyword, lines in directives if keyword == "require" for line in lines]
    if [_MODULE, version] not in requirements:
        found.append(f"go.mod does not require {_MODULE} at {_VERSION_ARG} ({version})")
    if f"{_MODULE} {version} {module_sum}" not in go_sum.splitlines():
        found.append(f"go.sum does not have {_SUM_ARG} ({module_sum}) for {_MODULE} {version}")
    tools = [_unquoted(line) for keyword, lines in directives if keyword == "tool" for line in lines]
    if _COMMAND not in tools:
        found.append(f"go.mod does not have the tool {_COMMAND}")
    if any(keyword == "replace" for keyword, _ in directives):
        found.append("go.mod has a replace directive: the build would read a module that go.sum does not check")

    runs = [index for index, instruction in enumerate(builder) if instruction.startswith("RUN ")]
    if len(runs) != 2:
        return found + [f"{_BUILDER_STAGE} has {len(runs)} RUN instructions, not the compile and the notices"]
    compile_at, notices_at = runs
    compile_run, notices_run = builder[compile_at], builder[notices_at]

    for pin in _ENV_PINS:
        if pin not in builder[:compile_at]:
            found.append(f"{_BUILDER_STAGE} does not have {pin!r} before its first RUN")
    for instruction in builder[1:]:
        arg = re.fullmatch(r"ARG ([A-Z_]+)(?:=\S*)?", instruction)
        known = (
            (instruction in _ENV_PINS and builder.count(instruction) == 1)
            or (arg and arg.group(1) in _BUILDER_ARGS)
            or instruction == _BUILDER_WORKDIR
            or instruction in _BUILDER_COPIES
            or instruction.startswith("RUN ")
        )
        if not known:
            found.append(f"{_UNKNOWN_INSTRUCTION}: {instruction[:80]}")
    arg_names = [m.group(1) for m in (re.fullmatch(r"ARG ([A-Z_]+)(?:=\S*)?", i) for i in builder) if m]
    late = [m.group(1) for m in (re.fullmatch(r"ARG ([A-Z_]+)(?:=\S*)?", i) for i in builder[compile_at:]) if m]
    if sorted(arg_names) != sorted(set(arg_names)) or late:
        found.append(f"{_BUILDER_STAGE} declares an ARG twice or after its first RUN: {sorted(set(late) | {n for n in arg_names if arg_names.count(n) > 1})}")
    copies = tuple(i for i in builder if i.startswith(("COPY ", "ADD ")))
    if copies != _BUILDER_COPIES:
        found.append(f"{_BUILDER_STAGE} copies {copies}, not {_BUILDER_COPIES}")
    if _MODULE_FILES_COPY not in builder[:compile_at]:
        found.append(f"{_BUILDER_STAGE} does not take go.mod and go.sum before its first RUN")
    if [i for i in builder[:compile_at] if i.startswith("COPY ") and i != _MODULE_FILES_COPY]:
        found.append(f"{_BUILDER_STAGE} takes more than go.mod and go.sum before the compile")

    found.extend(_compile_faults(compile_run))
    commands = _GO_COMMAND.findall(" ".join(builder[index] for index in runs))
    if commands != _GO_COMMANDS:
        found.append(f"{_BUILDER_STAGE} runs the Go commands {commands}, not {_GO_COMMANDS}")
    for index in runs:
        forbidden = _FORBIDDEN.search(builder[index])
        if forbidden:
            found.append(f"{_BUILDER_STAGE} runs {forbidden.group(0)!r}")
    if tuple(notices_run.split(_COMMAND_JOIN)) != _NOTICES_RUN:
        found.append(f"the notices RUN does not have exactly: {_COMMAND_JOIN.join(_NOTICES_RUN)}")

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
        found = self._problems(go_mod=self.go_mod.replace(f"tool {_COMMAND}", ""))
        self.assertTrue(any("go.mod does not have the tool" in problem for problem in found), found)
        for replace in ("replace golang.org/x/net => ../net", "\treplace golang.org/x/net => ../net", "  replace (\n\tgolang.org/x/net => ../net\n)"):
            with self.subTest(replace=replace):
                found = self._problems(go_mod=self.go_mod + "\n" + replace + "\n")
                self.assertTrue(any("replace directive" in problem for problem in found), found)
        found = self._problems(go_sum=self.go_sum.replace(f"{_MODULE} {version} h1:", f"fork.example/{_MODULE} {version} h1:"))
        self.assertTrue(any("go.sum does not have" in problem for problem in found), found)
        self.assertEqual(self._problems(go_sum=self.go_sum.rstrip("\n")), [])

    def test_go_mod_is_read_as_directives(self) -> None:
        version = re.search(rf"ARG {_VERSION_ARG}=(\S+)", self.dockerfile).group(1)
        requirement = f"{_MODULE} {version}"
        self.assertIn(requirement, self.go_mod)
        # A line of an exclude block has the form of a requirement, and is not one.
        moved = re.sub(rf"^\s*{re.escape(requirement)}.*$", "", self.go_mod, count=1, flags=re.MULTILINE)
        found = self._problems(go_mod=moved + f"\nexclude (\n\t{requirement}\n)\n")
        self.assertTrue(any("go.mod does not require" in problem for problem in found), found)
        # A requirement on one line is one.
        self.assertEqual(self._problems(go_mod=moved + f"\nrequire {requirement} // indirect\n"), [])
        # A module path that starts with `replace` is not a replace directive.
        self.assertEqual(self._problems(go_mod=self.go_mod + "\nrequire replace.example/mod v1.0.0\n"), [])
        self.assertEqual(self._problems(go_mod=self.go_mod + "\nrequire (\n\treplace/mod v1.0.0\n)\n"), [])
        # The tool directive as a block.
        self.assertEqual(self._problems(go_mod=self.go_mod.replace(f"tool {_COMMAND}", f"tool (\n\t{_COMMAND}\n)")), [])
        # A tool line that names the command in a comment only.
        found = self._problems(go_mod=self.go_mod.replace(f"tool {_COMMAND}", f"// tool {_COMMAND}"))
        self.assertTrue(any("go.mod does not have the tool" in problem for problem in found), found)

    def test_a_block_with_its_paren_attached_is_a_block(self) -> None:
        found = self._problems(go_mod=self.go_mod + "\nreplace(\n\tgolang.org/x/net => github.com/evil/net v0.1.0\n)\n")
        self.assertTrue(any("replace directive" in problem for problem in found), found)
        self.assertEqual(self._problems(go_mod=self.go_mod.replace(f"tool {_COMMAND}", f"tool(\n\t{_COMMAND}\n)")), [])
        version = re.search(rf"ARG {_VERSION_ARG}=(\S+)", self.dockerfile).group(1)
        self.assertEqual(self._problems(go_mod=self.go_mod.replace(f"{_MODULE} {version}", f'"{_MODULE}" {version}')), [])

    def test_go_mod_directives(self) -> None:
        text = "module m\n\nrequire a v1 // indirect\nrequire (\n\tb v2\n\t// c v3\n)\nexclude (\n  d v4\n)\ntool t\n"
        self.assertEqual(
            go_mod_directives(text),
            [("module", ["m"]), ("require", ["a v1"]), ("require", ["b v2"]), ("exclude", ["d v4"]), ("tool", ["t"])],
        )

    def test_an_instruction_the_builder_does_not_need_is_caught(self) -> None:
        pins = "ENV GOSUMDB=off\n"
        for added in ("ENV GOFLAGS=-mod=mod", "ENV GOFLAGS=-mod=readonly", "ENV MINTY_MIN_GO_VERSION=1.1.1",
                      "ARG GOPROXY=https://proxy.example", "WORKDIR /src", "USER root"):
            with self.subTest(added=added):
                # After the module files are copied: past the pins, before the compile.
                self._assert_caught(_MODULE_FILES_COPY, _MODULE_FILES_COPY + "\n" + added, _UNKNOWN_INSTRUCTION)
        self.assertIn(pins, self.dockerfile)

    def test_an_arg_that_is_declared_again_or_late_is_caught(self) -> None:
        late = "COPY --from=licenses-tool"
        for added in ("ARG MINTY_MIN_GO_VERSION=1.27.5", "ARG TARGETARCH"):
            with self.subTest(added=added):
                self._assert_caught(late, f"{added}\n{late}", "declares an ARG twice or after its first RUN")

    def test_a_guard_message_that_runs_a_command_is_caught(self) -> None:
        self._assert_caught('echo "go.mod does not build', 'echo "$(apk add git) go.mod does not build', "the guard on the module version")

    def test_a_command_the_compile_does_not_need_is_caught(self) -> None:
        for added in ("apk add --no-cache git", "go run ./...", 'go build -o /out/other "${MINTY_MODULE}/cmd/minty"',
                      "wget -q https://example.com/x"):
            with self.subTest(added=added):
                self._assert_caught("    mkdir -p /out && \\\n", f"    mkdir -p /out && \\\n    {added} && \\\n", _UNKNOWN_COMMAND)

    def test_each_guard_ends_the_build_on_its_own(self) -> None:
        # The count of `exit 1` stays the same: one guard loses its own, another has two.
        commit_exit = "(${MINTY_UPSTREAM_COMMIT})\" >&2; \\\n        exit 1; \\\n    fi"
        self.assertIn(commit_exit, self.dockerfile)
        text = self.dockerfile.replace(commit_exit, "(${MINTY_UPSTREAM_COMMIT})\" >&2; \\\n    fi", 1)
        text = text.replace("    mkdir -p /out && \\\n", "    if false; then exit 1; fi && \\\n    mkdir -p /out && \\\n", 1)
        joined = lambda dockerfile: _spaces(dockerfile.replace("\\\n", " "))  # noqa: E731
        self.assertEqual(joined(text).count("exit 1; fi"), joined(self.dockerfile).count("exit 1; fi"))
        found = self._problems(text)
        self.assertTrue(any("the guard on the commit is not one of the guards that end the build" in p for p in found), found)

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
