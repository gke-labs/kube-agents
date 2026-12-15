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
directory, and a RUN proves them. The steps that collect them have no network.
The same RUN opens /usr/share/licenses to every user (a `COPY --chmod=0644`
made it with that mode) and reads each tool's files as a user that is not
root. Held here too, and that the stage saves the
source of tofu (OpenTofu has the Mozilla Public License 2.0) and the image
proves its one zip file.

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
#: The option of a RUN that takes its network away: go-licenses asks the host of each module path for an address otherwise.
NO_NETWORK = "--network=none"
#: The command that opens the notices root to every user, and the one that reads each tool's files as a user that is not root.
OPEN_ROOT = f"chmod 0755 {LICENSES_ROOT}"
AS_NOBODY = "setpriv --reuid=nobody --regid=nogroup --clear-groups sh -c "
READ_AS_NOBODY = (
    AS_NOBODY + f"'for tool in yq helm leeway tofu; do cat {LICENSES_ROOT}/$tool/README {LICENSES_ROOT}/$tool/LICENSE {LICENSES_ROOT}/$tool/third_party/go/LICENSE >/dev/null || exit 1; done"
    + f" && head -c 4 {LICENSES_ROOT}/tofu/source/opentofu-v*.zip >/dev/null'"
)
#: In a tool's directory: the files that prove its notices are there, beside the license of its own module.
NOTICES_PROOFS = ("README", "third_party/go/LICENSE")
#: Each tool the sandbox image compiles from source, and the Go module of the tool.
COMPILED_TOOL_MODULES = {
    "yq": "github.com/mikefarah/yq/v4",
    "helm": "helm.sh/helm/v3",
    "leeway": "github.com/go-steer/leeway",
    "tofu": "github.com/opentofu/opentofu",
}
#: The tools whose source the image has beside the notices, with the option that saves it and the proof of its one zip file.
SOURCE_OPTION = "--source"
TOOLS_WITH_SOURCE = {"tofu": f'set -- {LICENSES_ROOT}/tofu/source/opentofu-v*.zip && test "$#" -eq 1 && test -s "$1"'}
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
        "dpkg -i /tmp/gh.deb ",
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
    """`command` is in the RUN, and each time what follows it is `&&` or the end of the RUN, so its failure fails the build."""
    ends = [match.end() for match in re.finditer(re.escape(command), run)]
    return bool(ends) and all(THEN_OR_END.match(run, end) for end in ends)


def whole_root_chmods(text: str) -> list[str]:
    """Each command that changes modes under the whole notices root: a recursive chmod, or a `find … -exec chmod`, of the root or a directory above it."""
    found = []
    for instruction in instructions(text):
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
            if recursive and any((operand.strip("\"'").rstrip("/") or "/") in ROOT_AND_PARENTS for operand in operands):
                found.append(command.strip())
    return found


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
        f"RUN {NO_NETWORK} --mount=type=bind,from={tool}-builder,source=/out,target=/mnt/out "
        f"--mount=type=bind,from={tool}-builder,source={BUILDER_MODULE_CACHE},target=/mnt/modules "
        f"/licenses/binary_notices.sh {SOURCE_OPTION + ' ' if tool in TOOLS_WITH_SOURCE else ''}/mnt/out/{tool} {NOTICES_OUT}/{tool}"
    )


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
    with_network = [line[:60] for line in stage if line.startswith("RUN ") and "binary_notices.sh" in line and not line.startswith(f"RUN {NO_NETWORK} ")]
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
    elif tool in TOOLS_WITH_SOURCE and not stops_the_run(runs[0], TOOLS_WITH_SOURCE[tool]):
        wrong.append(f"the RUN does not prove the one zip file of the source of {tool}")
    if len(runs) == 1 and not (stops_the_run(runs[0], OPEN_ROOT) and stops_the_run(runs[0], READ_AS_NOBODY) and runs[0].index(OPEN_ROOT) < runs[0].index(AS_NOBODY)):
        wrong.append(f"the RUN does not open {LICENSES_ROOT} to every user and then read the notices as a user that is not root")
    # A recursive chmod of a tool's directory in a later layer holds each of its files a second time.
    for line in after:
        for command in COMMAND_END.split(line):
            words = command.split()
            if "chmod" in words and any(RECURSIVE_OPTION.fullmatch(word) for word in words) and any(word.startswith(f"{LICENSES_ROOT}/{tool}") for word in words):
                wrong.append(f"a later layer changes the modes of the notices of {tool}: {command.strip()}")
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
                        "a branch, not the release": text.replace(download.url, VERSION_IN_URL.sub("master", download.url)),
                        "no digest check": text.replace(f'echo "${{{download.digest_arg}}}  {download.file}" | sha256sum -c -', "true"),
                        "no pinned digest": re.sub(rf"(?m)^ARG {download.digest_arg}=.*$", f"ARG {download.digest_arg}", text),
                    }
                    for name, changed in broken.items():
                        with self.subTest(name, download=download.file):
                            self.assertNotEqual(changed, text)
                            self.assertNotEqual(faults(changed, tool), [])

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
                    "no proof of the README": text.replace(f"test -s {LICENSES_ROOT}/{tool}/README", "true"),
                    "a script that the stage does not take": text.replace("hack/licenses/binary_notices.sh ", ""),
                    "a later chmod of the directory": text + f"RUN chmod -R go=rX {LICENSES_ROOT}/{tool}\n",
                    "a network in the collection": text.replace(f"RUN {NO_NETWORK} \\\n    --mount=type=bind,from={tool}-builder", f"RUN --mount=type=bind,from={tool}-builder"),
                    "a toolchain that Go may download": text.replace(f"AS {NOTICES_STAGE}\n{NOTICES_TOOLCHAIN_PIN}\n", f"AS {NOTICES_STAGE}\n"),
                    "a root that only root enters": text.replace(f"    {OPEN_ROOT} && \\\n", ""),
                    "no read as another user": text.replace(f" && \\\n    {AS_NOBODY}", f" && \\\n    sh -c "),
                    "a read as another user whose failure passes": text.replace(" >/dev/null || exit 1; done", " >/dev/null || true; done"),
                    "a read that leaves a tool out": text.replace("for tool in yq helm leeway tofu; do cat", "for tool in " + " ".join(name for name in COMPILED_TOOL_MODULES if name != tool) + "; do cat"),
                    "no stage": text.replace(NOTICES_STAGE_FROM, NOTICES_STAGE_FROM.replace(NOTICES_STAGE, "other")),
                }
                for name, changed in broken.items():
                    with self.subTest(name):
                        self.assertNotEqual(changed, text)
                        self.assertNotEqual(module_notices_faults(changed, tool, module), [])

    def test_the_image_has_the_source_of_tofu(self):
        text = (REPO_ROOT / SANDBOX).read_text()
        docs = DOCS_PAGE.read_text()
        for tool, proof in TOOLS_WITH_SOURCE.items():
            with self.subTest(tool=tool):
                module = COMPILED_TOOL_MODULES[tool]
                self.assertEqual(module_notices_faults(text, tool, module), [])
                self.assertIn(f"`{LICENSES_ROOT}/{tool}/source/`", docs)
                broken = {
                    "no source": text.replace(f"binary_notices.sh {SOURCE_OPTION} /mnt/out/{tool}", f"binary_notices.sh /mnt/out/{tool}"),
                    "no proof": text.replace(proof, "true"),
                    "a proof whose failure passes": text.replace(proof, f"{{ {proof} || true; }}"),
                    "no read of the source as another user": text.replace(f" && head -c 4 {LICENSES_ROOT}/{tool}/source/opentofu-v*.zip >/dev/null'", "'"),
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
                for name, changed in {"no check": before + "true" + after, "a check whose failure passes": before + check + " || true" + after}.items():
                    with self.subTest(name):
                        self.assertEqual(unproved(changed), [path])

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
