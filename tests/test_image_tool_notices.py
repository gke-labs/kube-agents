"""Each tool an image downloads as a release file ships its license files.

A tool that is not a Debian package has no /usr/share/doc/<package>/copyright,
so the build puts its license under /usr/share/licenses/<tool>/. Held here,
for each such tool: the instruction that installs the tool also writes that
directory and fails when the license file is empty or absent; a license that
is its own download comes from the release's version (the URL carries the
tool's version ARG, no branch name) and is checked against a pinned digest;
and the docs name the directory. scripts/check_dockerfile_sources.py holds,
for every Dockerfile, that a download has a `sha256sum -c` in its RUN at all.

A tool that the sandbox image compiles from source (yq, helm, leeway, tofu)
also ships the license notices of the Go modules its binary links: a stage
that is not shipped collects them from the binary of the tool's builder stage
(hack/licenses/binary_notices.sh), one COPY brings them to the tool's
directory, and a RUN proves them. For the steps that collect them, go-licenses reaches no host.
The same RUN opens /usr/share/licenses and each tool's directory to every
user (a `COPY --chmod=0644` made each with that mode), and the `su agent` RUN
of the image reads each tool's files as the agent, inside its one quoted
command. Held here too, and that the stage saves the source of tofu (OpenTofu
has the Mozilla Public License 2.0): the zip file of its module, and beside it
the go.mod and go.sum of the module that tofu-builder compiled it in, which
that stage archives after the compile and before it removes the module. The
image proves both files, and the agent reads both and cannot write their
directory.

Each check also runs against a changed copy that breaks it, so a reader that
matches nothing cannot pass. The limit: these tests read the Dockerfile's
text. They do not run the build.

    python3 -m unittest tests/test_image_tool_notices.py
"""

from __future__ import annotations

import pathlib
import re
import typing
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS_PAGE = REPO_ROOT / "docs" / "site" / "src" / "content" / "docs" / "reference" / "third-party-software.md"
LICENSES_ROOT = "/usr/share/licenses"
#: The notices root and each directory above it: a recursive chmod of one changes every file under the root.
ROOT_AND_PARENTS = frozenset({LICENSES_ROOT, *(str(parent) for parent in pathlib.PurePosixPath(LICENSES_ROOT).parents)})
#: Where one command of a RUN ends and the next starts.
COMMAND_END = re.compile(r"&&|\|\||[;|&]")
#: What follows a command whose failure fails the RUN: `&&`, or the end of the RUN. After `||` or `;` the RUN goes on.
THEN_OR_END = re.compile(r"\s*(?:&&|$)")
#: An end of a command that is not `&&`: `||`, `;`, `|`, or `&`. The `&` of a redirection (`2>&1`) ends no command.
NOT_THEN = re.compile(r"\|\||;|\||(?<![&<>])&(?!&)")
#: A chmod option that makes it recursive: `--recursive`, or an `R` in a cluster of short options (`-R`, `-Rf`, `-fR`). No mode has an `R`.
RECURSIVE_OPTION = re.compile(r"--recursive|-[A-Za-z]*R[A-Za-z]*")
#: The actions of `find` that run a command for each file found.
FIND_ACTIONS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
#: The download both kubectl notices steps make, and its removal in the same RUN after the tree is unpacked: an `rm` with that file among its operands.
KUBERNETES_TAR_FILE = "/tmp/kubernetes.tar.gz"
KUBERNETES_TAR_UNPACK = f"tar -xzf {KUBERNETES_TAR_FILE} --no-same-owner --strip-components=2 -C /usr/share/licenses/kubectl kubernetes/LICENSES"
KUBERNETES_TAR_REMOVAL = re.compile(rf"\brm(?: [^\s&|;]+)* {re.escape(KUBERNETES_TAR_FILE)}(?= |$)")
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
#: The version ARG in a download's URL, whole or cut at its digest (`${ENVOY_VERSION%%@*}`: that pin is tag@sha256:<digest>).
VERSION_IN_URL = re.compile(r"v?\$\{\w+_VERSION(?:%%@\*)?\}")
SANDBOX = "deploy/sandbox/Dockerfile"
AGENT = "deploy/docker/Dockerfile"
WORKER = "a2a/Dockerfile.worker"
KUBERNETES_TAR_ARG = "KUBERNETES_TAR_SHA256"
NODE_LICENSE = f"{LICENSES_ROOT}/node/LICENSE"
#: The license files of the agent image that an earlier step put in place, which its notices RUN proves are there.
STAY_IN_PLACE = (NODE_LICENSE, "/opt/hermes/LICENSE", "/opt/mcp-remote/LICENSE", "/opt/defaults/plugins/hermes_otel/LICENSE")
#: The stage of the sandbox Dockerfile that collects the notices of the Go modules its compiled tools link.
NOTICES_STAGE = "tool-notices"
NOTICES_STAGE_FROM = f"FROM --platform=$BUILDPLATFORM ${{GOLANG_IMAGE}}:${{GOLANG_VERSION}} AS {NOTICES_STAGE}"
#: Where that stage writes them, a directory for each tool, and the one instruction that brings them to the image.
NOTICES_OUT = "/out/licenses"
NOTICES_COPY = f"COPY --from={NOTICES_STAGE} {NOTICES_OUT}/ {LICENSES_ROOT}/"
#: The files of hack/licenses the stage runs: the collector, the script it runs, and the two lists that script reads.
NOTICES_SCRIPTS = ("notices.sh", "binary_notices.sh", "allowed-licenses-tools.txt", "go-notice-exceptions.txt")
#: The module cache of a builder stage, which the collector gets as its only source of modules.
BUILDER_MODULE_CACHE = "/go/pkg/mod/cache/download"
NOTICES_PROXY = "GOPROXY=file:///mnt/modules"
#: The Go of the stage is the Go of the image and no other: the license under third_party/go is of that Go.
NOTICES_TOOLCHAIN_PIN = "ENV GOTOOLCHAIN=local"
#: go-licenses reaches no host: a proxy that nothing listens on, for each RUN after the build of go-licenses.
NO_NETWORK = "ENV HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 NO_PROXY="
#: A flag that the Docker of Cloud Build refuses, so the presubmit cannot build the image.
NETWORK_FLAG = "--network="
#: In a tool's directory: the files that prove its notices are there, beside the license of its own module.
NOTICES_PROOFS = ("README", "third_party/go/LICENSE")
#: Each tool the sandbox image compiles from source, and the Go module of the tool.
COMPILED_TOOL_MODULES = {
    "yq": "github.com/mikefarah/yq/v4",
    "helm": "helm.sh/helm/v3",
    "leeway": "github.com/go-steer/leeway",
    "tofu": "github.com/opentofu/opentofu",
}
#: The command that opens the notices root and the directory of each compiled tool to every user.
OPEN_DIRS = f"chmod 0755 {LICENSES_ROOT} " + " ".join(f"{LICENSES_ROOT}/{tool}" for tool in COMPILED_TOOL_MODULES)
#: The start of the RUN that runs one quoted command as the agent, and in that command the read of each tool's files.
AS_AGENT = "RUN su agent -s /bin/sh -c '"
QUOTE = "'"
AGENT_READS = "for tool in " + " ".join(COMPILED_TOOL_MODULES) + f"; do cat {LICENSES_ROOT}/$tool/README {LICENSES_ROOT}/$tool/LICENSE {LICENSES_ROOT}/$tool/third_party/go/LICENSE >/dev/null || exit 1; done"
#: The tools whose source the image has beside the notices, with the option that saves it and the proof of its one zip file.
SOURCE_OPTION = "--source"
TOOLS_WITH_SOURCE = {"tofu": f'set -- {LICENSES_ROOT}/tofu/source/opentofu-v*.zip && test "$#" -eq 1 && test -s "$1"'}
#: The archive of the go.mod and go.sum of the module a builder stage compiled such a tool in: the command of the
#: stage that writes it, between the compile and the removal of the module, and the option that saves it.
BUILD_MODULE_FILE = "build-module.tar.gz"
BUILD_MODULE_ARCHIVE = f"tar -czf /out/{BUILD_MODULE_FILE} go.mod go.sum"
BUILD_MODULE_OPTION = f"--build-module /mnt/out/{BUILD_MODULE_FILE}"
COMPILE = "go build -trimpath "
#: What the agent does with the source of such a tool: it reads the license of the tool's own module (a nested
#: directory), the zip file and the archive, and it cannot write their directory.
AGENT_SOURCE_READS = {
    tool: (
        f"test -r {LICENSES_ROOT}/{tool}/third_party/{COMPILED_TOOL_MODULES[tool]}/LICENSE",
        f"head -c 4 {LICENSES_ROOT}/{tool}/source/opentofu-v*.zip >/dev/null",
        f"test -r {LICENSES_ROOT}/{tool}/source/{BUILD_MODULE_FILE}",
        f"test ! -w {LICENSES_ROOT}/{tool}/source",
    )
    for tool in TOOLS_WITH_SOURCE
}
ALLOWED_LICENSES = REPO_ROOT / "hack" / "licenses" / "allowed-licenses.txt"
ALLOWED_TOOL_LICENSES = REPO_ROOT / "hack" / "licenses" / "allowed-licenses-tools.txt"
#: The license of OpenTofu and of the HashiCorp libraries, which only the list for third-party tools has.
SOURCE_CONDITION_LICENSE = "MPL-2.0"


class Download(typing.NamedTuple):
    """A license that is its own download: the URL as the Dockerfile writes it, the file it writes, the ARG of its digest."""

    url: str
    file: str
    digest_arg: str


class Tool(typing.NamedTuple):
    name: str
    #: Text of the RUN that puts the tool's license in the image: the install of
    #: its program, or its license download for a program a COPY brings.
    installed_by: str
    downloads: tuple[Download, ...] = ()
    #: The files the build proves are there, under /usr/share/licenses/<name>/.
    license_files: tuple[str, ...] = ("LICENSE",)
    #: For a license that a COPY brings from a build stage: that instruction.
    copy: str | None = None


KUBERNETES_TAR = Download("https://dl.k8s.io/v${KUBECTL_VERSION}/kubernetes.tar.gz", "/tmp/kubernetes.tar.gz", KUBERNETES_TAR_ARG)
SANDBOX_TOOLS = (
    # yq is compiled from its Go module (tests/test_sandbox_yq_from_source.py
    # holds that module's sum), and its LICENSE is the file of that module, which
    # the builder stage puts in /out.
    Tool(
        "yq",
        "yq --version ",
        copy="COPY --from=yq-builder --chmod=0644 /out/LICENSE /usr/share/licenses/yq/LICENSE",
    ),
    Tool("kubectl", "-o /usr/local/libexec/kubectl ", (KUBERNETES_TAR,)),
    Tool(
        "helm",
        "helm version --short",
        copy="COPY --from=helm-builder --chmod=0644 /out/LICENSE /usr/share/licenses/helm/LICENSE",
    ),
    Tool(
        "leeway",
        "leeway version",
        copy="COPY --from=leeway-builder --chmod=0644 /out/LICENSE /usr/share/licenses/leeway/LICENSE",
    ),
    Tool(
        "tofu",
        "tofu version",
        copy="COPY --from=tofu-builder --chmod=0644 /out/LICENSE /usr/share/licenses/tofu/LICENSE",
    ),
)
WORKER_TOOLS = (Tool("kubectl", "-o /usr/local/libexec/kubectl ", (KUBERNETES_TAR,)),)
CREDENTIAL_PROXY_TOOLS = (
    Tool("kubectl", "-o /usr/local/bin/kubectl ", (KUBERNETES_TAR,)),
    Tool(
        "gh",
        "-o /usr/share/licenses/gh/LICENSE ",
        (Download("https://raw.githubusercontent.com/cli/cli/v${GH_VERSION}/LICENSE", "/usr/share/licenses/gh/LICENSE", "GH_LICENSE_SHA256"),),
    ),
    Tool(
        "envoy",
        "-o /usr/share/licenses/envoy/LICENSE ",
        (
            Download("https://raw.githubusercontent.com/envoyproxy/envoy/${ENVOY_VERSION%%@*}/LICENSE", "/usr/share/licenses/envoy/LICENSE", "ENVOY_LICENSE_SHA256"),
            Download("https://raw.githubusercontent.com/envoyproxy/envoy/${ENVOY_VERSION%%@*}/NOTICE", "/usr/share/licenses/envoy/NOTICE", "ENVOY_NOTICE_SHA256"),
        ),
        license_files=("LICENSE", "NOTICE"),
    ),
)


def instructions(text: str) -> list[str]:
    """The Dockerfile's instructions, comments dropped and continuation lines joined."""
    found: list[str] = []
    current = ""
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        current += line.rstrip()
        if current.endswith("\\"):
            current = current[:-1] + " "
            continue
        if current.strip():
            found.append(re.sub(r"\s+", " ", current.strip()))
        current = ""
    return found


def stops_the_run(run: str, command: str) -> bool:
    """`command` is in the RUN, and its failure fails the build each time.

    What follows it must be `&&` or the end of the RUN, and nothing later in the RUN may decide its status instead
    (later_takes_the_status): `proof && … && echo later || true` is `(proof && … && echo later) || true` to the shell.
    """
    ends = [match.end() for match in re.finditer(re.escape(command), run)]
    return bool(ends) and all(THEN_OR_END.match(run, end) and not later_takes_the_status(run[end:]) for end in ends)


def shell_tokens(text: str) -> list[str]:
    """The shell's operators and words in `text`, as `/bin/sh` (dash) reads them.

    Quoted strings, `$(…)` and `$((…))` with any quotes or parentheses inside them, backticks and escapes stay inside
    the word they belong to, as does the `&` of a redirection to or from a descriptor (`2>&1`, `>&2`). `&>` is not one
    operator in dash: it is `&` (to the background), then `>`. A `}` or `)` before a redirection is its own token
    (`}>file`).
    """
    tokens: list[str] = []
    word = ""
    index = 0
    while index < len(text):
        char = text[index]
        if char in " \t":
            tokens, word = (tokens + [word], "") if word else (tokens, word)
            index += 1
        elif char == "\\":
            word, index = word + text[index : index + 2], index + 2
        elif char in "'`":
            end = text.find(char, index + 1)
            end = len(text) - 1 if end < 0 else end
            word, index = word + text[index : end + 1], end + 1
        elif char == '"':
            end = _end_of_double_quotes(text, index)
            word, index = word + text[index : end + 1], end + 1
        elif text.startswith("$(", index):
            end = _end_of_substitution(text, index + 2)
            word, index = word + text[index : end + 1], end + 1
        elif text.startswith(("&&", "||"), index):
            tokens, word = (tokens + [word], "") if word else (tokens, word)
            tokens.append(text[index : index + 2])
            index += 2
        elif char == "&" and word.endswith((">", "<")):
            word, index = word + char, index + 1
        elif char in ";&|()":
            tokens, word = (tokens + [word], "") if word else (tokens, word)
            tokens.append(char)
            index += 1
        elif char in "<>" and word in ("}", ")"):
            tokens, word = tokens + [word], char
            index += 1
        else:
            word, index = word + char, index + 1
    return tokens + [word] if word else tokens


def _end_of_double_quotes(text: str, start: int) -> int:
    """The index of the `"` that closes the double-quoted string opening at start, past any `$(…)` or backticks in it."""
    index = start + 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
        elif text[index] == '"':
            return index
        elif text.startswith("$(", index):
            index = _end_of_substitution(text, index + 2) + 1
        elif text[index] == "`":
            end = text.find("`", index + 1)
            index = len(text) if end < 0 else end + 1
        else:
            index += 1
    return len(text) - 1


def _end_of_substitution(text: str, start: int) -> int:
    """The index of the `)` that closes a `$(` whose contents start at start, past quotes and nested parentheses."""
    depth, index = 1, start
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "'":
            end = text.find("'", index + 1)
            index = len(text) if end < 0 else end + 1
            continue
        if char == '"':
            index = _end_of_double_quotes(text, index) + 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return len(text) - 1


#: A word that only redirects (`>file`, `2>&1`, `<in`): it can sit between a group's end and a `|` after it.
REDIRECTION = re.compile(r"\d*[<>]")


def later_takes_the_status(rest: str) -> bool:
    """Something in the rest of a RUN, after a proof and the `&&` that follows it, sets the RUN's status in its place.

    The rest is read at the outermost level reached so far: the proof's own level, then each level around it as a
    group around the proof closes, never inside a group opened later (`&& (a || b)` is one command of the list).
    There, `||` runs on when the list fails; `;` with a command after it makes that command's status the RUN's; a
    background `&` returns at once, whatever follows; and a `|` right after a group around the proof closes makes
    the next command's status the group's. A `;` just before the `}` or `)` that closes a group is the group's
    syntax, and a `|` between two later commands (`proof && a | b`, or after the group: `{ proof; } && a | b`) binds
    those two, so neither hides the proof. Shell keywords (`if`, `case`) and comments are not read; no notices RUN
    uses them.
    """
    tokens = shell_tokens(rest)
    depth = floor = 0
    group_just_closed = False
    for index, token in enumerate(tokens):
        after = tokens[index + 1] if index + 1 < len(tokens) else None
        if token in ("(", "{"):
            depth += 1
        elif token in (")", "}"):
            depth -= 1
            floor = min(floor, depth)
            group_just_closed = depth <= floor
            continue
        elif depth > floor:
            continue
        elif token in ("||", "&"):
            return True
        elif token == ";" and after not in (None, ")", "}"):
            return True
        elif token == "|" and group_just_closed and depth < 0:
            return True
        elif REDIRECTION.match(token):
            continue
        group_just_closed = False
    return False


def tree_chmods(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Each command of these instructions that changes the modes of whole trees, with those trees: a recursive chmod, or a `find … -exec chmod`."""
    found = []
    for instruction in lines:
        for command in COMMAND_END.split(instruction):
            words = command.split()
            programs = [pathlib.PurePosixPath(word).name for word in words]
            if "chmod" not in programs:
                continue
            at = programs.index("chmod")
            if "find" in programs[:at]:
                # `find <paths> <expression>`: the paths end at the first word of the expression.
                paths = words[programs.index("find") + 1 : at]
                first = next((index for index, word in enumerate(paths) if word.startswith(("-", "(", "!", "\\"))), len(paths))
                operands, recursive = paths[:first], bool(FIND_ACTIONS.intersection(paths))
            else:
                operands = [word for word in words[at + 1 :] if not word.startswith("-")]
                recursive = any(RECURSIVE_OPTION.fullmatch(word) for word in words[at + 1 :])
            if recursive:
                found.append((command.strip(), [operand.strip("\"'").rstrip("/") or "/" for operand in operands]))
    return found


def whole_root_chmods(text: str) -> list[str]:
    """Each command that changes modes under the whole notices root: a recursive chmod, or a `find … -exec chmod`, of the root or a directory above it."""
    return [command for command, trees in tree_chmods(instructions(text)) if ROOT_AND_PARENTS.intersection(trees)]


def kubernetes_tar_faults(text: str) -> list[str]:
    """What is wrong with the RUN that takes kubectl's notices from kubernetes.tar.gz."""
    runs = [line for line in instructions(text) if line.startswith("RUN ") and f"-o {KUBERNETES_TAR_FILE} " in line]
    if len(runs) != 1:
        return [f"{len(runs)} RUN instructions download {KUBERNETES_TAR_FILE}, expected 1"]
    run, found = runs[0], []
    if not stops_the_run(run, KUBERNETES_TAR_UNPACK):
        return [f"the RUN does not unpack kubernetes/LICENSES from {KUBERNETES_TAR_FILE}"]
    if not KUBERNETES_TAR_REMOVAL.search(run, run.index(KUBERNETES_TAR_UNPACK)):
        found.append(f"the RUN leaves {KUBERNETES_TAR_FILE} in its layer")
    if not stops_the_run(run, "test -d /usr/share/licenses/kubectl/vendor"):
        found.append("the RUN does not prove the tree of the vendored modules is there")
    return found


def faults(text: str, tool: Tool) -> list[str]:
    found = instructions(text)
    runs = [instruction for instruction in found if instruction.startswith("RUN ") and tool.installed_by in instruction + " "]
    if len(runs) != 1:
        return [f"{len(runs)} RUN instructions install {tool.name}, expected 1"]
    run = runs[0] + " "
    directory = f"{LICENSES_ROOT}/{tool.name}"
    wrong = []
    for license_file in tool.license_files:
        if f"test -s {directory}/{license_file} " not in run:
            wrong.append(f"the RUN that installs {tool.name} does not prove {directory}/{license_file} is there")
    if tool.copy is not None and tool.copy not in found:
        wrong.append(f"{tool.name}'s license is not copied by: {tool.copy}")
    for download in tool.downloads:
        if f'-o {download.file} "{download.url}" ' not in run:
            wrong.append(f"{tool.name}'s license is not downloaded from {download.url}")
        # One space, where the Dockerfile has sha256sum's two: the reader folds runs of white space.
        if not stops_the_run(run, f'echo "${{{download.digest_arg}}} {download.file}" | sha256sum -c -'):
            wrong.append(f"{tool.name}'s license download is not checked against {download.digest_arg}")
        if digest(found, download.digest_arg) is None:
            wrong.append(f"ARG {download.digest_arg} is not one SHA-256 digest")
    return wrong


def stage_instructions(text: str, stage_from: str) -> list[str]:
    """The instructions of the stage that starts with `stage_from`, without that line."""
    found = instructions(text)
    if stage_from not in found:
        return []
    rest = found[found.index(stage_from) + 1 :]
    end = next((index for index, line in enumerate(rest) if line.startswith("FROM ")), len(rest))
    return rest[:end]


def collect_run(tool: str) -> str:
    """The RUN of the notices stage for one tool, as the reader folds it."""
    return (
        f"RUN --mount=type=bind,from={tool}-builder,source=/out,target=/mnt/out "
        f"--mount=type=bind,from={tool}-builder,source={BUILDER_MODULE_CACHE},target=/mnt/modules "
        f"/licenses/binary_notices.sh {SOURCE_OPTION + ' ' + BUILD_MODULE_OPTION + ' ' if tool in TOOLS_WITH_SOURCE else ''}/mnt/out/{tool} {NOTICES_OUT}/{tool}"
    )


def agent_commands(image: list[str]) -> list[str]:
    """The commands of the one RUN of the image that runs as the agent, when that RUN is one quoted command and no more.

    Text after the closing quote (`|| true`, `; true`) is outside the command, and the build then passes when the
    command fails: such a RUN has no commands here. The same holds for a `||`, a `;`, a `|` or a `&` inside the
    quotes, other than in the loop AGENT_READS."""
    runs = [line for line in image if line.startswith(AS_AGENT)]
    if len(runs) != 1:
        return []
    rest = runs[0][len(AS_AGENT) :]
    if not rest.endswith(QUOTE) or QUOTE in rest[: -len(QUOTE)]:
        return []
    command = rest[: -len(QUOTE)]
    # Outside the one loop this file names, each command ends with `&&`: after `||` or `;` a failure before it passes.
    if NOT_THEN.search(command.replace(AGENT_READS, "")):
        return []
    return command.split(" && ")


def source_faults(text: str, tool: str) -> list[str]:
    """What is wrong with how the sandbox image gets the source of one compiled tool, beside what module_notices_faults holds."""
    found = instructions(text)
    wrong = []
    builder = [line for line in stage_instructions(text, NOTICES_STAGE_FROM.replace(NOTICES_STAGE, f"{tool}-builder")) if line.startswith("RUN ") and BUILD_MODULE_ARCHIVE in line]
    module_dir = f"/tmp/{tool}-build"
    if len(builder) != 1 or builder[0].count(BUILD_MODULE_ARCHIVE) != 1:
        wrong.append(f"{tool}-builder does not archive the go.mod and go.sum of its build once: {BUILD_MODULE_ARCHIVE}")
    else:
        run = builder[0]
        enters, removal = run.find(f"(cd {module_dir} && "), run.find(f"rm -rf {module_dir}")
        # The command after the compile, in the subshell that is in the module's directory, and before the removal.
        step = re.search(re.escape(COMPILE) + r"[^&|;()]*&& " + re.escape(BUILD_MODULE_ARCHIVE) + r"\) && ", run)
        if step is None or not (-1 < enters < step.start() < removal):
            wrong.append(f"{tool}-builder does not archive the go.mod and go.sum in {module_dir} right after the compile and before it removes the directory, as a command whose failure fails the build")
    image = found[len(found) - found[::-1].index("FROM base") :] if "FROM base" in found else []
    after = image[image.index(NOTICES_COPY) + 1 :] if NOTICES_COPY in image else []
    proofs = (TOOLS_WITH_SOURCE[tool], f"test -s {LICENSES_ROOT}/{tool}/source/{BUILD_MODULE_FILE}")
    for proof in proofs:
        if not any(line.startswith("RUN ") and stops_the_run(line, proof) for line in after):
            wrong.append(f"no RUN after the COPY proves the source of {tool}: {proof}")
    commands = agent_commands(after)
    for command in AGENT_SOURCE_READS[tool]:
        if command not in commands:
            wrong.append(f"the agent does not prove the source of {tool} in the one quoted command of its RUN: {command}")
    return wrong


def module_notices_faults(text: str, tool: str, module: str) -> list[str]:
    """What is wrong with how the sandbox image gets the notices of the Go modules one compiled tool links."""
    found = instructions(text)
    stage = stage_instructions(text, NOTICES_STAGE_FROM)
    if not stage:
        return [f"there is no stage {NOTICES_STAGE} on the Go builder image"]
    wrong = []
    if collect_run(tool) not in stage:
        wrong.append(f"{NOTICES_STAGE} does not collect the notices of {tool} from the binary and the module cache of {tool}-builder")
    copied = [line for line in stage if line.startswith("COPY hack/licenses/") and line.endswith(" /licenses/")]
    for script in NOTICES_SCRIPTS:
        if not any(f"hack/licenses/{script} " in line for line in copied):
            wrong.append(f"{NOTICES_STAGE} does not take hack/licenses/{script}")
    env = " ".join(line for line in stage if line.startswith("ENV ")) + " "
    if f"{NOTICES_PROXY} " not in env or "GOSUMDB=off " not in env:
        wrong.append(f"{NOTICES_STAGE} does not read the modules from the module cache of the builder stage alone")
    if "go -C /licenses build -o /usr/local/bin/go-licenses github.com/google/go-licenses/v2" not in " ".join(stage):
        wrong.append(f"{NOTICES_STAGE} does not build the go-licenses that hack/licenses/go.mod pins")
    first_run = next((index for index, line in enumerate(stage) if line.startswith("RUN ")), len(stage))
    if NOTICES_TOOLCHAIN_PIN not in stage[:first_run]:
        wrong.append(f"{NOTICES_STAGE} has no {NOTICES_TOOLCHAIN_PIN!r} before its first RUN")
    # The proxy is set once, and each RUN that collects notices comes after it and sets no proxy of its own.
    proxied = stage[stage.index(NO_NETWORK) + 1 :] if stage.count(NO_NETWORK) == 1 else []
    with_network = [line[:60] for line in stage if line.startswith("RUN ") and "binary_notices.sh" in line and (line not in proxied or "_PROXY=" in line.upper())]
    with_network += [line[:60] for line in proxied if line.startswith("ENV ") and "_PROXY=" in line.upper()]
    if any(NETWORK_FLAG in line for line in stage):
        wrong.append(f"{NOTICES_STAGE} has a RUN with {NETWORK_FLAG}, which the Docker of Cloud Build refuses")
    if with_network:
        wrong.append(f"{NOTICES_STAGE} collects notices in a RUN with a network: {with_network}")
    image = found[len(found) - found[::-1].index("FROM base") :] if "FROM base" in found else []
    if image.count(NOTICES_COPY) != 1:
        wrong.append(f"the image does not take the notices by one: {NOTICES_COPY}")
        return wrong
    after = image[image.index(NOTICES_COPY) + 1 :]
    proofs = [f"test -s {LICENSES_ROOT}/{tool}/{file}" for file in (*NOTICES_PROOFS, f"third_party/{module}/LICENSE")]
    runs = [line for line in after if line.startswith("RUN ") and proofs[0] in line]
    if len(runs) != 1 or not all(stops_the_run(runs[0], proof) for proof in proofs):
        wrong.append(f"no RUN after the COPY proves the notices of {tool}: {', '.join(proofs)}")
    if len(runs) == 1 and not stops_the_run(runs[0], OPEN_DIRS):
        wrong.append(f"the RUN after the COPY does not open {LICENSES_ROOT} and the directory of each tool to every user: {OPEN_DIRS}")
    # Root reads through any mode: only the read as the agent, in a later RUN, sees a directory that only root enters.
    if len(runs) == 1 and AGENT_READS not in agent_commands(after[after.index(runs[0]) + 1 :]):
        wrong.append(f"no RUN after it reads the notices of each tool as the agent, in one quoted command: {AGENT_READS}")
    if tool in TOOLS_WITH_SOURCE:
        wrong += source_faults(text, tool)
    # A recursive chmod of a tool's directory in a later layer holds each of its files a second time.
    tool_root = pathlib.PurePosixPath(LICENSES_ROOT, tool)
    for command, trees in tree_chmods(after):
        if any(pathlib.PurePosixPath(tree) == tool_root or tool_root in pathlib.PurePosixPath(tree).parents for tree in trees):
            wrong.append(f"a later layer changes the modes of the notices of {tool}: {command}")
    return wrong


def digest(found: list[str], arg: str) -> str | None:
    defaults = [line.split("=", 1)[1] for line in found if line.startswith(f"ARG {arg}=")]
    return defaults[0] if len(defaults) == 1 and SHA256_HEX.fullmatch(defaults[0]) else None


class ImageToolNoticesTest(unittest.TestCase):
    def check_tools(self, dockerfile: str, tools: tuple[Tool, ...]) -> None:
        text = (REPO_ROOT / dockerfile).read_text()
        for tool in tools:
            with self.subTest(tool=tool.name):
                self.assertEqual(faults(text, tool), [])
                for license_file in tool.license_files:
                    self.assertNotEqual(faults(text.replace(f"test -s {LICENSES_ROOT}/{tool.name}/{license_file}", "true"), tool), [])
                if tool.copy is not None:
                    self.assertNotEqual(faults(text.replace(tool.copy, "RUN true"), tool), [])
                    self.assertNotEqual(faults(text.replace(tool.copy, tool.copy.replace(f"--from={tool.name}-builder ", "--from=base ")), tool), [])
                for download in tool.downloads:
                    self.assertRegex(download.url, VERSION_IN_URL)
                    check = f'echo "${{{download.digest_arg}}}  {download.file}" | sha256sum -c -'
                    broken = {
                        "a digest check whose failure passes": text.replace(check, check + " || true"),
                        "a digest check in a group whose failure passes": text.replace(check, "{ " + check + " || true; }"),
                        "a digest check that the RUN does not wait for": text.replace(check, check + " ; true"),
                        "a later command whose failure passes": text.replace(check, check + " && echo later || true"),
                        "a later command that sets the status": text.replace(check, check + " && echo later ; true"),
                        "a branch, not the release": text.replace(download.url, VERSION_IN_URL.sub("master", download.url)),
                        "no digest check": text.replace(f'echo "${{{download.digest_arg}}}  {download.file}" | sha256sum -c -', "true"),
                        "no pinned digest": re.sub(rf"(?m)^ARG {download.digest_arg}=.*$", f"ARG {download.digest_arg}", text),
                    }
                    for name, changed in broken.items():
                        with self.subTest(name, download=download.file):
                            self.assertNotEqual(changed, text)
                            self.assertNotEqual(faults(changed, tool), [])

    def test_the_ends_of_a_command_that_are_not_and(self):
        for kept in ("a && b", "a >/dev/null 2>&1 && b", "a >&2", "a <&0 && b"):
            with self.subTest(kept):
                self.assertIsNone(NOT_THEN.search(kept))
        for refused in ("a || true", "a ; true", "a | cat", "a & b", "a &>/dev/null"):
            with self.subTest(refused):
                self.assertIsNotNone(NOT_THEN.search(refused))

    def test_a_later_end_that_sets_the_status_of_the_run(self):
        """What follows a proof later in the RUN, by the shell's reading of it (#9992)."""
        for kept in (
            "proof", "proof && a", "proof && a;", "proof && a | b", "proof && (a || b)", "proof && { a || b; }",
            "proof && x $(a || b)", "proof && echo 'a || b'", 'proof && echo "x; y"', "proof && a 2>&1 && b",
            "proof && a >&2", "{ proof && x; }", "{ proof && x; } && a | b", 'proof && x="$(grep "(" f)"',
            "proof && x=`a || b`", "{ proof && x; } >/dev/null", "{ proof && x; } && { a || b; }",
            "( cd d && proof && x ) && ( a ; b )",
        ):
            with self.subTest(kept):
                self.assertTrue(stops_the_run(kept, "proof"))
        for refused in (
            "proof && echo later || true", "proof && echo later ; true", "proof && a & b", "proof && a 2>&1 & b",
            "proof && a >&2 ; b", "proof && a &>/dev/null || true", "proof && a &>/dev/null",
            'proof && x="$(grep "(" f)" || true', "{ proof && x; }>/dev/null || true", "{ proof && x; } 2>&1 | cat", "{ proof && x; } || true", "{ proof && x; } | cat",
            "( proof && x ) ; true", "proof || true", "proof ; true", "proof | cat", "proof && a &", "{ proof && x; } &",
        ):
            with self.subTest(refused):
                self.assertFalse(stops_the_run(refused, "proof"))

    def test_no_step_changes_the_mode_of_the_whole_notices_directory(self):
        # A recursive chmod of the root rewrites the notices of every earlier layer into its own layer.
        for dockerfile in (SANDBOX, AGENT, WORKER):
            text = (REPO_ROOT / dockerfile).read_text()
            self.assertEqual(whole_root_chmods(text), [], dockerfile)
        for changed in (
            f"RUN chmod -R go=rX {LICENSES_ROOT} && true\n",
            f"RUN chmod -R go=rX {LICENSES_ROOT}/\n",
            f"RUN chmod --recursive 0644 /opt {LICENSES_ROOT}\n",
            f"RUN chmod -Rf go=rX {LICENSES_ROOT}\n",
            f"RUN chmod -fR go=rX {LICENSES_ROOT}\n",
            f"RUN chmod u=rwX,go=rX -R {LICENSES_ROOT}\n",
            f"RUN chmod go=rX {LICENSES_ROOT} --recursive\n",
            f'RUN true && /bin/chmod -R go=rX "{LICENSES_ROOT}"\n',
            "RUN chmod -R go=rX /usr/share\n",
            "RUN chmod -R go=rX /usr/share/ /opt\n",
            "RUN chmod -R go=rX /usr\n",
            "RUN chmod -R go=rX /\n",
            f"RUN find {LICENSES_ROOT} -exec chmod go=rX {{}} +\n",
            f"RUN find {LICENSES_ROOT}/ -type f -exec chmod 0644 {{}} \\;\n",
            "RUN find /opt /usr/share -type d -execdir chmod 0755 {} +\n",
        ):
            with self.subTest(changed):
                self.assertTrue(whole_root_chmods(changed))
        for kept in (
            f"RUN chmod -R go=rX {LICENSES_ROOT}/uv && chmod 0755 {LICENSES_ROOT}\n",
            f"RUN chmod -f 0755 {LICENSES_ROOT}\n",
            f"RUN chmod -R go=rX /usr/share/doc {LICENSES_ROOT}/kubectl\n",
            f"RUN find {LICENSES_ROOT}/kubectl -type f -exec chmod 0644 {{}} +\n",
            f"RUN find {LICENSES_ROOT} -name chmod\n",
            f'RUN find "$d" -type d -exec chmod 755 {{}} + && test -d {LICENSES_ROOT}\n',
        ):
            with self.subTest(kept):
                self.assertEqual(whole_root_chmods(kept), [])

    def test_sandbox_tools(self):
        self.check_tools(SANDBOX, SANDBOX_TOOLS)

    def test_each_compiled_sandbox_tool_ships_the_notices_of_the_modules_it_links(self):
        text = (REPO_ROOT / SANDBOX).read_text()
        docs = DOCS_PAGE.read_text()
        self.assertEqual({tool.name for tool in SANDBOX_TOOLS if tool.copy is not None}, set(COMPILED_TOOL_MODULES), "a tool that a builder stage compiles has no row here")
        for tool, module in COMPILED_TOOL_MODULES.items():
            with self.subTest(tool=tool):
                self.assertEqual(module_notices_faults(text, tool, module), [])
                self.assertIn(f"_MODULE={module} && ", text, "no builder stage compiles this module")
                self.assertIn(f"`{LICENSES_ROOT}/<tool>/third_party/`", docs)
                self.assertIn(f"`{tool}`", docs)
                proof = f"test -s {LICENSES_ROOT}/{tool}/third_party/{module}/LICENSE"
                broken = {
                    "no collection": text.replace(collect_run(tool).rsplit(" /licenses/", 1)[1], "true"),
                    "the binary of another stage": text.replace(f"from={tool}-builder,source=/out,target=/mnt/out", "from=base,source=/usr/bin,target=/mnt/out"),
                    "the modules of another stage": text.replace(f"from={tool}-builder,source={BUILDER_MODULE_CACHE}", f"from=base,source={BUILDER_MODULE_CACHE}"),
                    "another directory": text.replace(f"/mnt/out/{tool} {NOTICES_OUT}/{tool}", f"/mnt/out/{tool} /out/{tool}"),
                    "modules from the network": text.replace(f" {NOTICES_PROXY} ", " GOPROXY=https://proxy.golang.org "),
                    "no copy": text.replace(NOTICES_COPY, "RUN true"),
                    "a copy from a builder stage": text.replace(NOTICES_COPY, NOTICES_COPY.replace(f"--from={NOTICES_STAGE}", f"--from={tool}-builder")),
                    "no proof of the module's license": text.replace(proof, "true"),
                    "a proof whose failure passes": text.replace(proof, f"{{ {proof} || true; }}"),
                    "a later command whose failure passes": text.replace(proof, f"{proof} && echo later || true"),
                    "a later command that sets the status": text.replace(proof, f"{proof} && echo later ; true"),
                    "no proof of the README": text.replace(f"test -s {LICENSES_ROOT}/{tool}/README", "true"),
                    "a script that the stage does not take": text.replace("hack/licenses/binary_notices.sh ", ""),
                    "a later chmod of the directory": text + f"RUN chmod -R go=rX {LICENSES_ROOT}/{tool}\n",
                    "a later chmod of a directory below it": text + f"RUN chmod -R go=rX {LICENSES_ROOT}/{tool}/third_party\n",
                    "a later chmod of the directory in quotes": text + f'RUN chmod -R go=rX "{LICENSES_ROOT}/{tool}"\n',
                    "a later chmod of the directory by the path of chmod": text + f"RUN /bin/chmod -R go=rX {LICENSES_ROOT}/{tool}\n",
                    "a later chmod of each file that find names": text + f"RUN find {LICENSES_ROOT}/{tool} -type f -exec chmod 0644 {{}} +\n",
                    "a network in the collection": text.replace(f"{NO_NETWORK}\n", ""),
                    "a network in the collection, by a later proxy": text.replace(f"{NO_NETWORK}\n", f"{NO_NETWORK}\nENV HTTPS_PROXY=\n"),
                    "a network in the collection, by a proxy of the RUN": text.replace(f"/licenses/binary_notices.sh /mnt/out/{tool} ", f"HTTPS_PROXY= /licenses/binary_notices.sh /mnt/out/{tool} ") if tool not in TOOLS_WITH_SOURCE else text.replace("/licenses/binary_notices.sh --source", "HTTPS_PROXY= /licenses/binary_notices.sh --source"),
                    "a flag that Cloud Build refuses": text.replace(f"RUN --mount=type=bind,from={tool}-builder,source=/out", f"RUN --network=none --mount=type=bind,from={tool}-builder,source=/out"),
                    "a toolchain that Go may download": text.replace(f"AS {NOTICES_STAGE}\n{NOTICES_TOOLCHAIN_PIN}\n", f"AS {NOTICES_STAGE}\n"),
                    "directories that only root enters": text.replace(f" && \\\n    {OPEN_DIRS}\n", "\n"),
                    "a directory of a tool that only root enters": text.replace(OPEN_DIRS, OPEN_DIRS.replace(f" {LICENSES_ROOT}/{tool}", "")),
                    "the directories opened before the copy": text.replace(f" && \\\n    {OPEN_DIRS}\n", "\n").replace(NOTICES_COPY, f"RUN {OPEN_DIRS}\n{NOTICES_COPY}"),
                    "a read as root": text.replace(AS_AGENT, "RUN sh -c '"),
                    "a read as the agent before the copy": self.agent_run_first(text),
                    "a read as the agent whose failure passes": text.replace(" >/dev/null || exit 1; done", " >/dev/null || true; done"),
                    "a read as the agent whose failure passes after the quote": text.replace(AGENT_SOURCE_READS["tofu"][-1] + QUOTE, AGENT_SOURCE_READS["tofu"][-1] + QUOTE + " || true"),
                    "a read as the agent that ends before the notices": text.replace(f" && {AGENT_READS}", f"{QUOTE} && sh -c {QUOTE}{AGENT_READS}"),
                    "a read that leaves a tool out": text.replace("for tool in yq helm leeway tofu; do cat", "for tool in " + " ".join(name for name in COMPILED_TOOL_MODULES if name != tool) + "; do cat"),
                    "no stage": text.replace(NOTICES_STAGE_FROM, NOTICES_STAGE_FROM.replace(NOTICES_STAGE, "other")),
                }
                for name, changed in broken.items():
                    with self.subTest(name):
                        self.assertNotEqual(changed, text)
                        self.assertNotEqual(module_notices_faults(changed, tool, module), [])

    @staticmethod
    def agent_run_first(text: str) -> str:
        """The Dockerfile with its `su agent` RUN before the COPY of the notices, where it reads nothing of them."""
        lines = text.splitlines(keepends=True)
        run = next(line for line in lines if line.startswith(AS_AGENT))
        lines.remove(run)
        lines.insert(lines.index(NOTICES_COPY + "\n"), run)
        return "".join(lines)

    def test_the_image_has_the_source_of_tofu(self):
        text = (REPO_ROOT / SANDBOX).read_text()
        docs = DOCS_PAGE.read_text()
        for tool, proof in TOOLS_WITH_SOURCE.items():
            with self.subTest(tool=tool):
                module = COMPILED_TOOL_MODULES[tool]
                self.assertEqual(module_notices_faults(text, tool, module), [])
                self.assertEqual(source_faults(text, tool), [])
                self.assertIn(f"`{LICENSES_ROOT}/{tool}/source/`", docs)
                self.assertIn(f"`{BUILD_MODULE_FILE}`", docs)
                archive_proof = f"test -s {LICENSES_ROOT}/{tool}/source/{BUILD_MODULE_FILE}"
                archive_step = f" && \\\n        {BUILD_MODULE_ARCHIVE}) && \\\n"
                removal = f"    rm -rf /tmp/{tool}-build && \\\n"
                self.assertIn(archive_step, text)
                self.assertIn(removal, text)
                zip_read, archive_read, no_write = AGENT_SOURCE_READS[tool][1:]
                broken = {
                    "no source": text.replace(f"binary_notices.sh {SOURCE_OPTION} {BUILD_MODULE_OPTION} /mnt/out/{tool}", f"binary_notices.sh /mnt/out/{tool}"),
                    "no go.mod and go.sum of the build": text.replace(f" {BUILD_MODULE_OPTION} ", " "),
                    "the go.mod and go.sum of another file": text.replace(f" {BUILD_MODULE_OPTION} ", f" {BUILD_MODULE_OPTION.replace(BUILD_MODULE_FILE, 'LICENSE')} "),
                    "no archive in the builder stage": text.replace(archive_step, ") && \\\n"),
                    "an archive after the directory is removed": text.replace(archive_step, ") && \\\n").replace(removal, f"{removal}    {BUILD_MODULE_ARCHIVE} && \\\n"),
                    "an archive outside the directory of the module": text.replace(archive_step, f") && \\\n    {BUILD_MODULE_ARCHIVE} && \\\n"),
                    "an archive before the compile": text.replace(archive_step, ") && \\\n").replace(f"        {COMPILE}-ldflags=\"-s -w -X github.com/opentofu", f"        {BUILD_MODULE_ARCHIVE} && \\\n        {COMPILE}-ldflags=\"-s -w -X github.com/opentofu"),
                    "an archive whose failure passes": text.replace(archive_step, f" && \\\n        {BUILD_MODULE_ARCHIVE} || true) && \\\n"),
                    "an archive in another builder stage": text.replace(archive_step, ") && \\\n").replace("/cmd/leeway\") && \\\n", f"/cmd/leeway\" && \\\n        {BUILD_MODULE_ARCHIVE}) && \\\n"),
                    "no proof": text.replace(proof, "true"),
                    "a proof whose failure passes": text.replace(proof, f"{{ {proof} || true; }}"),
                    "a later command whose failure passes": text.replace(proof, f"{proof} && echo later || true"),
                    "a later command that sets the status": text.replace(proof, f"{proof} && echo later ; true"),
                    "no proof of the archive": text.replace(f"    {archive_proof} && \\\n", ""),
                    "a proof of the archive whose failure passes": text.replace(f"{archive_proof} &&", f"{archive_proof} || true &&"),
                    "a proof before the copy": text.replace(f"    {archive_proof} && \\\n", "").replace(NOTICES_COPY, f"RUN {archive_proof}\n{NOTICES_COPY}"),
                    "no read of the zip file as the agent": text.replace(f" && {zip_read}", ""),
                    "no read of the archive as the agent": text.replace(f" && {archive_read}", ""),
                    "no read of a nested directory as the agent": text.replace(f" && {AGENT_SOURCE_READS[tool][0]}", ""),
                    "a directory of the source that the agent may write": text.replace(f" && {no_write}{QUOTE}", QUOTE),
                    "reads as root": text.replace(AS_AGENT, "RUN sh -c '"),
                    "reads whose failure passes after a later command inside the quotes": text.replace(no_write + QUOTE, no_write + " && echo later || true" + QUOTE),
                    "reads whose failure passes after a list inside the quotes": text.replace(no_write + QUOTE, no_write + " && echo later ; true" + QUOTE),
                    "reads with a later command that is the start of a pipe": text.replace(no_write + QUOTE, no_write + " && echo later | cat" + QUOTE),
                    "reads whose failure passes after the quote": text.replace(no_write + QUOTE, no_write + QUOTE + " || true"),
                    "reads whose failure passes after a second command": text.replace(no_write + QUOTE, no_write + QUOTE + "; sh -c 'true'"),
                    "reads outside the quoted command": text.replace(f" && {zip_read}", f"{QUOTE} && sh -c {QUOTE}{zip_read}"),
                    "reads as the agent before the copy": self.agent_run_first(text),
                }
                for name, changed in broken.items():
                    with self.subTest(name):
                        self.assertNotEqual(changed, text)
                        self.assertNotEqual(module_notices_faults(changed, tool, module), [])

    def test_the_list_of_licenses_for_tools_is_not_the_list_for_this_repository(self):
        def licenses(path: pathlib.Path) -> set[str]:
            return {line.strip() for line in path.read_text().splitlines() if line.strip() and not line.lstrip().startswith("#")}

        own, tools = licenses(ALLOWED_LICENSES), licenses(ALLOWED_TOOL_LICENSES)
        self.assertLess(own, tools, "a license this repository's modules may carry is not one a tool's modules may")
        self.assertIn(SOURCE_CONDITION_LICENSE, tools)
        self.assertNotIn(SOURCE_CONDITION_LICENSE, own)

    def test_credential_proxy_tools(self):
        self.check_tools(AGENT, CREDENTIAL_PROXY_TOOLS)

    def test_worker_tools(self):
        self.check_tools(WORKER, WORKER_TOOLS)
        # The README beside the Go notices says where kubectl's are.
        self.assertIn(f"in {LICENSES_ROOT}/kubectl;", (REPO_ROOT / WORKER).read_text())
        self.assertRegex(DOCS_PAGE.read_text(), rf"(?m)^\| `kubectl` +\| [^|]*`a2a-worker`[^|]*\| `{LICENSES_ROOT}/kubectl/`", "the docs row of kubectl does not name a2a-worker")

    def test_the_kubectl_notices_are_the_release_license_tree(self):
        digests = set()
        for dockerfile in (SANDBOX, AGENT, WORKER):
            with self.subTest(dockerfile=dockerfile):
                text = (REPO_ROOT / dockerfile).read_text()
                self.assertEqual(kubernetes_tar_faults(text), [])
                removal = f"rm -f {KUBERNETES_TAR_FILE} /usr/share/licenses/kubectl/OWNERS"
                broken = {
                    "the archive stays in the layer": text.replace(removal, "rm -f /usr/share/licenses/kubectl/OWNERS"),
                    "another file is removed": text.replace(removal, f"rm -f {KUBERNETES_TAR_FILE}.sha256 /usr/share/licenses/kubectl/OWNERS"),
                    "the archive is removed before it is unpacked": text.replace(removal, "true").replace(KUBERNETES_TAR_UNPACK, f"rm -f {KUBERNETES_TAR_FILE} && {KUBERNETES_TAR_UNPACK}"),
                    "no tree": text.replace(KUBERNETES_TAR_UNPACK, "true"),
                    "no proof of the vendored modules": text.replace("test -d /usr/share/licenses/kubectl/vendor", "true"),
                }
                for name, changed in broken.items():
                    with self.subTest(name):
                        self.assertNotEqual(changed, text)
                        self.assertNotEqual(kubernetes_tar_faults(changed), [])
                digests.add(digest(instructions(text), KUBERNETES_TAR_ARG))
        self.assertEqual(len(digests), 1, f"the images pin one kubectl and more than one {KUBERNETES_TAR_ARG}")
        self.assertNotIn(None, digests)

    def test_the_envoy_version_reaches_the_stage_that_downloads_its_license(self):
        found = instructions((REPO_ROOT / AGENT).read_text())
        stage = found.index("FROM ${PYTHON_IMAGE}:${PYTHON_VERSION} AS proxy-tools")
        download = next(index for index, line in enumerate(found) if "-o /usr/share/licenses/envoy/LICENSE " in line)
        self.assertIn("ARG ENVOY_VERSION", found[stage:download])
        self.assertFalse([line for line in found[stage:download] if line.startswith("FROM ") and line != found[stage]])

    def test_uv_in_the_agent_image(self):
        """uv's pin is a floor, so its license comes from the tag of the uv that ships, not from an ARG."""
        text = (REPO_ROOT / AGENT).read_text()

        def wrong(changed: str) -> list[str]:
            found = instructions(changed)
            runs = [line + " " for line in found if line.startswith("RUN ") and "/usr/share/licenses/uv/" in line]
            if len(runs) != 1:
                return [f"{len(runs)} RUN instructions write uv's license, expected 1"]
            run, faults_found = runs[0], []
            if 'uv_version="$(/usr/local/bin/uv --version | cut -d\' \' -f2)" && ' not in run:
                faults_found.append("the tag is not the version of the uv in the image")
            for name, arg in (("LICENSE-APACHE", "UV_LICENSE_APACHE_SHA256"), ("LICENSE-MIT", "UV_LICENSE_MIT_SHA256")):
                file = f"{LICENSES_ROOT}/uv/{name}"
                if f'-o {file} "https://raw.githubusercontent.com/astral-sh/uv/${{uv_version}}/{name}" ' not in run:
                    faults_found.append(f"{name} is not downloaded from the release tag")
                if not stops_the_run(run, f'echo "${{{arg}}} {file}" | sha256sum -c -') or digest(found, arg) is None:
                    faults_found.append(f"{name} is not checked against a pinned {arg}")
                if f"test -s {file} " not in run:
                    faults_found.append(f"the RUN does not prove {file} is there")
            return faults_found

        self.assertEqual(wrong(text), [])
        broken = {
            "a branch": text.replace("astral-sh/uv/${uv_version}/LICENSE-MIT", "astral-sh/uv/main/LICENSE-MIT"),
            "the pinned version, not the one that ships": text.replace("/usr/local/bin/uv --version | cut -d' ' -f2", "echo 0.0.0"),
            "no digest check": text.replace('echo "${UV_LICENSE_APACHE_SHA256}  /usr/share/licenses/uv/LICENSE-APACHE" | sha256sum -c - && ', ""),
            "a digest check whose failure passes": text.replace('LICENSE-MIT" | sha256sum -c - && ', 'LICENSE-MIT" | sha256sum -c - || true && '),
            "a digest check in a group whose failure passes": text.replace(
                'echo "${UV_LICENSE_MIT_SHA256}  /usr/share/licenses/uv/LICENSE-MIT" | sha256sum -c - && ',
                '{ echo "${UV_LICENSE_MIT_SHA256}  /usr/share/licenses/uv/LICENSE-MIT" | sha256sum -c - || true; } && ',
            ),
            "no pinned digest": re.sub(r"(?m)^ARG UV_LICENSE_MIT_SHA256=.*$", "ARG UV_LICENSE_MIT_SHA256", text),
            "no proof": text.replace("test -s /usr/share/licenses/uv/LICENSE-APACHE", "true"),
        }
        for name, changed in broken.items():
            with self.subTest(name):
                self.assertNotEqual(changed, text)
                self.assertNotEqual(wrong(changed), [])

    def test_the_agent_image_proves_the_licenses_that_stay_in_place(self):
        """Node's is there only when hermes-cleaned replaced Hermes' binary: this check is what fails the build when it did not."""
        text = (REPO_ROOT / AGENT).read_text()

        def unproved(changed: str) -> list[str]:
            run = next(line for line in instructions(changed) if "/usr/share/licenses/uv/" in line)
            return [path for path in STAY_IN_PLACE if not stops_the_run(run, f"test -s {path}")]

        self.assertEqual(unproved(text), [])
        for path in STAY_IN_PLACE:
            with self.subTest(path=path):
                self.assertIn(f"`{path}`", DOCS_PAGE.read_text())
                check = f"test -s {path}"
                self.assertEqual(text.count(check), 2 if path == NODE_LICENSE else 1)
                # The last one of the file: the one of the notices RUN.
                before, _, after = text.rpartition(check)
                run = next(line for line in instructions(text) if "/usr/share/licenses/uv/" in line)
                # A `|| true` after a check is `(… && check) || true` to the shell: it passes every check before it too.
                up_to = [p for p in STAY_IN_PLACE if run.index(f"test -s {p}") <= run.index(check)]
                for name, changed, want in (
                    ("no check", before + "true" + after, [path]),
                    ("a check whose failure passes", before + check + " || true" + after, up_to),
                    ("a later command whose failure passes", before + check + " && echo later || true" + after, up_to),
                    ("a later command that sets the status", before + check + " && echo later ; true" + after, up_to),
                ):
                    with self.subTest(name):
                        self.assertEqual(unproved(changed), want)

    def test_the_docs_name_each_directory(self):
        docs = DOCS_PAGE.read_text()
        self.assertIn(f"`{LICENSES_ROOT}/kubectl/`", docs)
        self.assertIn(f"`{LICENSES_ROOT}/<tool>/LICENSE`", docs)
        self.assertIn(f"`{LICENSES_ROOT}/uv/`", docs)
        for tool in (*SANDBOX_TOOLS, *CREDENTIAL_PROXY_TOOLS):
            with self.subTest(tool=tool.name):
                self.assertTrue(f"`{tool.name}`" in docs or f"`{LICENSES_ROOT}/{tool.name}/`" in docs, f"the docs page does not name {tool.name}")


if __name__ == "__main__":
    unittest.main()
