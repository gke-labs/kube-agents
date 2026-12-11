"""Each tool an image downloads as a release file ships its license files.

A tool that is not a Debian package has no /usr/share/doc/<package>/copyright,
so the build puts its license under /usr/share/licenses/<tool>/. Held here,
for each such tool: the instruction that installs the tool also writes that
directory and fails when the license file is empty or absent; a license that
is its own download comes from the release's version (the URL carries the
tool's version ARG, no branch name) and is checked against a pinned digest;
and the docs name the directory. scripts/check_dockerfile_sources.py holds,
for every Dockerfile, that a download has a `sha256sum -c` in its RUN at all.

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
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
SANDBOX = "deploy/sandbox/Dockerfile"


class Tool(typing.NamedTuple):
    name: str
    #: Text of the RUN that installs the tool's program, or, for a program a
    #: COPY brings from a build stage, of the RUN that proves it runs.
    installed_by: str
    #: The license file the build proves is there, under /usr/share/licenses/<name>/.
    license_file: str = "LICENSE"
    #: For a license that is its own download: the URL as the Dockerfile
    #: writes it, the file the download writes, and the ARG of its digest.
    url: str | None = None
    download: str | None = None
    digest_arg: str | None = None
    #: For a license that a COPY brings from a build stage: that instruction.
    copy: str | None = None


SANDBOX_TOOLS = (
    # yq is compiled from its source archive (tests/test_sandbox_yq_from_source.py
    # holds that archive's digest), and its LICENSE is the file of that archive.
    Tool(
        "yq",
        "yq --version ",
        copy="COPY --from=yq-source --chmod=0644 /src/yq/LICENSE /usr/share/licenses/yq/LICENSE",
    ),
    Tool(
        "kubectl",
        "-o /usr/local/libexec/kubectl ",
        url="https://dl.k8s.io/v${KUBECTL_VERSION}/kubernetes.tar.gz",
        download="/tmp/kubernetes.tar.gz",
        digest_arg="KUBERNETES_TAR_SHA256",
    ),
    Tool("helm", "/usr/local/bin/helm "),
    Tool("leeway", "-C /usr/local/bin leeway "),
    Tool("tofu", "-C /usr/local/bin tofu "),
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


def faults(text: str, tool: Tool) -> list[str]:
    found = instructions(text)
    runs = [instruction for instruction in found if instruction.startswith("RUN ") and tool.installed_by in instruction + " "]
    if len(runs) != 1:
        return [f"{len(runs)} RUN instructions install {tool.name}, expected 1"]
    run = runs[0] + " "
    directory = f"{LICENSES_ROOT}/{tool.name}"
    wrong = []
    if f"test -s {directory}/{tool.license_file} " not in run:
        wrong.append(f"the RUN that installs {tool.name} does not prove {directory}/{tool.license_file} is there")
    if tool.copy is not None and tool.copy not in found:
        wrong.append(f"{tool.name}'s license is not copied by: {tool.copy}")
    if tool.url is None:
        return wrong
    if f'-o {tool.download} "{tool.url}" ' not in run:
        wrong.append(f"{tool.name}'s license is not downloaded from {tool.url}")
    # One space, where the Dockerfile has sha256sum's two: the reader folds runs of white space.
    if f'echo "${{{tool.digest_arg}}} {tool.download}" | sha256sum -c - ' not in run:
        wrong.append(f"{tool.name}'s license download is not checked against {tool.digest_arg}")
    defaults = [line.split("=", 1)[1] for line in found if line.startswith(f"ARG {tool.digest_arg}=")]
    if len(defaults) != 1 or not SHA256_HEX.fullmatch(defaults[0]):
        wrong.append(f"ARG {tool.digest_arg} is not one SHA-256 digest")
    return wrong


class ImageToolNoticesTest(unittest.TestCase):
    def test_sandbox_tools(self):
        text = (REPO_ROOT / SANDBOX).read_text()
        for tool in SANDBOX_TOOLS:
            with self.subTest(tool=tool.name):
                self.assertEqual(faults(text, tool), [])
                self.assertNotEqual(faults(text.replace(f"test -s {LICENSES_ROOT}/{tool.name}/LICENSE", "true"), tool), [])
                if tool.copy is not None:
                    self.assertNotEqual(faults(text.replace(tool.copy, "RUN true"), tool), [])
                    self.assertNotEqual(faults(text.replace("--from=yq-source ", "--from=base "), tool), [])
                if tool.url is None:
                    continue
                version_arg = re.search(r"\$\{\w+_VERSION\}", tool.url).group(0)
                broken = {
                    "a branch, not the release": text.replace(tool.url, tool.url.replace("v" + version_arg, "master")),
                    "no digest check": text.replace(f'echo "${{{tool.digest_arg}}}  {tool.download}" | sha256sum -c - && ', ""),
                    "no pinned digest": re.sub(rf"(?m)^ARG {tool.digest_arg}=.*$", f"ARG {tool.digest_arg}", text),
                }
                for name, changed in broken.items():
                    with self.subTest(name):
                        self.assertNotEqual(changed, text)
                        self.assertNotEqual(faults(changed, tool), [])

    def test_the_kubectl_notices_are_the_release_license_tree(self):
        text = (REPO_ROOT / SANDBOX).read_text()
        self.assertIn(
            "tar -xzf /tmp/kubernetes.tar.gz --no-same-owner --strip-components=2 -C /usr/share/licenses/kubectl kubernetes/LICENSES",
            text,
        )
        self.assertIn("test -d /usr/share/licenses/kubectl/vendor", text)

    def test_the_docs_name_each_directory(self):
        docs = DOCS_PAGE.read_text()
        self.assertIn(f"`{LICENSES_ROOT}/kubectl/`", docs)
        self.assertIn(f"`{LICENSES_ROOT}/<tool>/LICENSE`", docs)
        for tool in SANDBOX_TOOLS:
            with self.subTest(tool=tool.name):
                self.assertIn(f"`{tool.name}`", docs)


if __name__ == "__main__":
    unittest.main()
