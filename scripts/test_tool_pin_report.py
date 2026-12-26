#!/usr/bin/env python3
"""Unit tests for the tool pin report.

Run: cd scripts && python3 -m unittest test_tool_pin_report

Nothing reaches the network: the report gets a fetch function that answers
from a dict, release lists that the test writes, and small Dockerfiles and Go
files in a temporary folder. One command starts: `RealTreeTest` asks `git` for
the tracked files of the tree. The addresses and the checksum
files of the test are written out here and not made from the table of the
script, so a wrong form in that table fails a test. The workflow file is read
as YAML, because a wrong permission or a wrong step shows only on a runner.
"""

import base64
import contextlib
import datetime
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import tool_pin_report as report

REPO_ROOT = _HERE.parent
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "image-pin-report.yml"
ARTIFACT_PIN_FILE = REPO_ROOT / ".github" / "workflows" / "image-scan.yml"
DEPENDABOT_FILE = REPO_ROOT / ".github" / "dependabot.yml"
TOOL_PIN_DOC = REPO_ROOT / "docs" / "pull-request-workflow.md"
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
# A publish time long before NOW, and the form of the release list.
OLD = "2026-01-01T00:00:00Z"
PUBLISHED_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SANDBOX = "deploy/sandbox/Dockerfile"
DOCKER = "deploy/docker/Dockerfile"
# The pins of the Dockerfiles of the test.
PINS = {
    "helm": "3.22.1",
    "yq": "4.54.3",
    "tofu": "1.13.11",
    "gh": "2.106.0",
    "node": "26.15.0",
    "npm": "11.21.3",
    "uv": "0.13.13",
    "gcloud": "595.0.0",
    "kubectl": "1.36.7",
}
# The tools that are a bump by hand: in the report, never in the patch. One version line each.
BY_HAND_TOOLS = ("node", "npm", "uv", "gcloud", "kubectl")
# The tools whose release tags are the version alone. Each other tool with a release list
# of GitHub has `v` and the version.
BARE_TAG_TOOLS = ("uv",)
# The tool whose release list is the package index of an apt source and not a list of
# GitHub, and the package of that index that the image build installs.
APT_TOOL = "gcloud"
APT_PACKAGE = "google-cloud-cli"
# A second package of the same apt source. Its name starts with the name of the first.
APT_PLUGIN_PACKAGE = "google-cloud-cli-gke-gcloud-auth-plugin"
# The apt source of the Dockerfile that installs the package: the address, the suite, the component.
APT_SOURCE = "https://packages.cloud.google.com/apt cloud-sdk main"
# The tools with a Go module sum pin (compiled from source, or whose notices
# stage resolves the Go module).
MODULE_TOOLS = ("helm", "yq", "tofu", "gh")
# The sum of the module in the Dockerfiles of the test, in the form of a go.sum line.
OLD_MODULE_SUM = "h1:" + "A" * 43 + "="
# A module zip of three files, in an order that is not the order of the names, and its
# sum as Go computes it (`dirhash.HashZip` with `dirhash.Hash1` of golang.org/x/mod).
GO_VECTOR_FILES = {
    "example.com/m@v1.0.0/m.go": b"package m\n",
    "example.com/m@v1.0.0/go.mod": b"module example.com/m\n",
    "example.com/m@v1.0.0/LICENSE": b"the license of the test\n",
}
GO_VECTOR_SUM = "h1:ujFVUjvGWfXiZjzNZsfFENiJIdyOU0SE9ECoF/hS+V4="
# The tools with a download and a published checksum for each arch.
BINARY_TOOLS = ()
SANDBOX_TEXT = f"""FROM base
ARG KUBECTL_VERSION=1.36.7
ARG YQ_VERSION=4.54.3
ARG YQ_MODULE_SUM={OLD_MODULE_SUM}
ARG HELM_VERSION=3.22.1
ARG HELM_MODULE_SUM={OLD_MODULE_SUM}
RUN install the tools
# 1
# 2
# 3
# 4
# 5
# 6
# 7
# 8
ARG OPENTOFU_VERSION=1.13.11
ARG OPENTOFU_MODULE_SUM={OLD_MODULE_SUM}
RUN tofu version
"""
DOCKER_TEXT = f"""FROM base
ARG GH_VERSION=2.106.0
ARG GH_MODULE_SUM={OLD_MODULE_SUM}
RUN gh version
# 1
# 2
# 3
ARG GH_LICENSE_SHA256={"4" * 64}
ARG NODE_VERSION=26.15.0
ARG NODE_SHA256_AMD64={"5" * 64}
ARG NODE_SHA256_ARM64={"6" * 64}
ARG NPM_VERSION=11.21.3
ARG UV_VERSION=0.13.13
ARG UV_SHA256_AMD64={"7" * 64}
ARG UV_SHA256_ARM64={"8" * 64}
ARG GCLOUD_VERSION=595.0.0
"""
# The Go of the tree of the test: the `toolchain` line of each go.mod, and the pin text of
# the Go builder image (a tag that names that Go, and a digest).
GO_PIN = "1.27.4"
GO_SUFFIX = "-alpine"
GO_OLD_DIGEST = "sha256:" + "a" * 64
GO_OLD_PIN_TEXT = f"{GO_PIN}{GO_SUFFIX}@{GO_OLD_DIGEST}"
# The day on which the Go of the pin came out, long before NOW.
GO_OLD_DAY = "2026-11-10"
# The files of the tree of the test that hold Go: two go.mod files, and three files with the
# pin text (the inventory, one Dockerfile, the page of the images). `RealTreeTest` exercises
# automatic discovery against the real repository tree.
GO_MODS = ("a2a/go.mod", "k8s-operator/go.mod")
GO_INVENTORY = "images.json"
GO_BUILDER_DOCKERFILE = "a2a/Dockerfile.gateway"
GO_IMAGES_PAGE = "docs/site/src/content/docs/deploy/docker-images.md"
GO_PIN_FILES = (GO_INVENTORY, GO_BUILDER_DOCKERFILE, GO_IMAGES_PAGE)
# Each tracked go.mod of the tree, as a pathspec of git.
GO_MOD_PATHSPEC = ":(glob)**/go.mod"
# The manifest that the mirror of the test serves for the digest of a new tag, and that digest.
GO_MANIFEST = b'{"manifests": ["the index of the test"]}'
GO_NEW_DIGEST = "sha256:" + hashlib.sha256(GO_MANIFEST).hexdigest()


def go_mod_text(version=GO_PIN):
    """A go.mod with the `toolchain` line of a Go, between other lines."""
    return f"module example.com/m\n\ngo 1.27.0\n\ntoolchain go{version}\n\nrequire example.com/x v1.0.0\n"


def go_files(pin_text=GO_OLD_PIN_TEXT, version=GO_PIN):
    """The text of each file of the test that holds Go, by path."""
    inventory = {
        "images": [
            {"name": "python", "repository": "docker.io/library/python", "tag": "3.14-slim@sha256:" + "b" * 64},
            {"name": "golang", "repository": "docker.io/library/golang", "tag": pin_text, "buildArg": "GOLANG_IMAGE"},
        ]
    }
    return {
        **{path: go_mod_text(version) for path in GO_MODS},
        GO_INVENTORY: json.dumps(inventory, indent=2) + "\n",
        GO_BUILDER_DOCKERFILE: f"# syntax=docker/dockerfile:1\nARG GOLANG_VERSION={pin_text}\nFROM golang:${{GOLANG_VERSION}} AS builder\n",
        GO_IMAGES_PAGE: f"| Name | Tag |\n| --- | --- |\n| `golang` | `{pin_text}` |\n",
    }


def go_page(*releases):
    """The release history of Go with these releases, each (version, day), in the form of the
    page of go.dev: a major release in a heading on one line, a patch release in a paragraph
    with its name and its day on lines of their own."""
    parts = ["<!DOCTYPE html>\n<h1>Release History</h1>\n"]
    for version, day in releases:
        if version.endswith(".0"):
            parts.append(f'\t<h2 id="go{version}">go{version} (released {day})</h2>\n\n\t<p>\n\tGo {version} is a major release of Go.\n\t</p>\n')
        else:
            parts.append(
                f'\t\t<p id="go{version}">\n\t\tgo{version}\n\t\t(released {day})\n\t\t\n\t\t\tincludes\n\t\t\t\tsecurity\n'
                "\t\t\t\tfixes to the compiler.\n\t\t</p>\n"
            )
    return "".join(parts).encode("utf-8")


# The tools with a pin of their license text, in the order of the report.
LICENSE_TOOLS = ["gh"]
# The address of the license text of each tool with a pin of it.
LICENSE_ADDRESSES = {
    "gh": "https://raw.githubusercontent.com/cli/cli/v{version}/LICENSE",
}
# One line of a checksum file with one column for each kind of hash, the form of the
# `checksums` file of a yq release: the file, then the columns.
MANY_COLUMN_CHECKSUM_LINE = (
    "{file}  20e46a94  4a4fd2679bbe2da9e36a2cad4d3798a8  1fe22dcaf828801245395a0e256efe1b6ffdf1b9  {sha256}  {other}\n"
)


# The text of the step that gets the token, up to the one call for each tool. A list that
# the API did not give is removed, and the step goes on.
READ_STEP_RUN = """mkdir -p "$RUNNER_TEMP/tool-releases"
read_releases() {
  if ! gh api graphql -f query="$RELEASES_QUERY" -f owner="${2%%/*}" -f name="${2##*/}" \\
    --jq "$RELEASES_FILTER" > "$RUNNER_TEMP/tool-releases/$1.json"; then
    rm -f "$RUNNER_TEMP/tool-releases/$1.json"
    echo "::warning::No release list of $1. The report shows it as not checked."
  fi
}
"""
# The whole text of the step that reads the package index of gcloud, which gets no token.
# An index that the host did not give is removed, and the step goes on.
APT_STEP_RUN = """if ! curl -fsSL --proto '=https' --retry 3 --retry-all-errors --max-time 60 -o "$RUNNER_TEMP/tool-releases/gcloud.packages" \\
  "https://packages.cloud.google.com/apt/dists/cloud-sdk/main/binary-amd64/Packages"; then
  rm -f "$RUNNER_TEMP/tool-releases/gcloud.packages"
  echo "::warning::No apt index of gcloud. The report shows it as not checked."
fi
"""


def release(tag, published=OLD, draft=False, prerelease=False):
    """One entry of a release list, with the fields that the script reads and one that it does not."""
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease, "published_at": published, "assets": []}


def release_tag(name, version):
    """The tag of a release of a tool, written out here and not made from the table of the script."""
    return version if name in BARE_TAG_TOOLS else f"v{version}"


def before_now(**delta):
    return (NOW - datetime.timedelta(**delta)).strftime(PUBLISHED_FORMAT)


def apt_stanza(package, version):
    """One stanza of a package index, with the two fields that the script reads and some that it does not."""
    return (
        f"Package: {package}\n"
        f"Version: {version}\n"
        "Installed-Size: 572692\n"
        "Architecture: amd64\n"
        "Replaces: google-cloud-sdk (<< 467.0.0-0)\n"
        "Description: Utilities for the Google Cloud Platform\n"
        f"Filename: pool/cloud-sdk/{package}_{version}_amd64.deb\n"
        "Size: 142391180\n"
    )


def apt_index(*versions):
    """The text of a package index with these versions of the package of gcloud, each at the
    revision of the install line (`595.0.0` gives `595.0.0-0`). The index also holds a newer
    version of two other packages, which must not count."""
    stanzas = [apt_stanza(APT_PLUGIN_PACKAGE, "999.0.0-0"), apt_stanza("kubectl", "1:1.99.0-0")]
    stanzas += [apt_stanza(APT_PACKAGE, f"{version}-0") for version in versions]
    return "\n".join(stanzas)


def module_addresses(name, version):
    """(The address of the zip file of the Go module of a tool on the module proxy, the
    address that asks the checksum database for its sums)."""
    mod = tool(name)[report.MODULE_KEY]
    return (
        f"https://proxy.golang.org/{mod}/@v/v{version}.zip",
        f"https://sum.golang.org/lookup/{mod}@v{version}",
    )


def module_zip(files, compression=zipfile.ZIP_DEFLATED):
    """The bytes of a zip file with `files` (name to content), in the order of the dict."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return data.getvalue()


def go_module_sum(files):
    """The sum of a module with `files`, written out here as Go defines it and not taken from the script."""
    lines = "".join(f"{hashlib.sha256(files[name]).hexdigest()}  {name}\n" for name in sorted(files))
    return "h1:" + base64.b64encode(hashlib.sha256(lines.encode()).digest()).decode()


def database_answer(module, version, module_sum):
    """The answer of the checksum database to a lookup: the id of the record, the two
    go.sum lines of the module, and the signed tree."""
    return (
        f"51234567\n{module} v{version} {module_sum}\n{module} v{version}/go.mod h1:{'B' * 43}=\n\n"
        "go.sum database tree\n51234568\nq8Qm0Pbj6xAVlWm3DyTYbpHTfXTj3DgSdRbqNumvLQo=\n\n— sum.golang.org Az3grnNbZRQQ0tEnnDA1QInVbJjUeRUUSAz0RSFq7Ez1mT2Qh\n"
    ).encode()


def license_address(tool, version):
    """The address of the license text of a release; None for a tool with no pin of it."""
    return LICENSE_ADDRESSES[tool].format(version=version) if tool in LICENSE_ADDRESSES else None


def release_files(tool, version):
    """For each arch: (the file name, the address of the download, the address of the checksum file)."""
    files = {}
    for arch in ("amd64", "arm64"):
        if tool == "helm":
            name = f"helm-v{version}-linux-{arch}.tar.gz"
            files[arch] = (name, f"https://get.helm.sh/{name}", f"https://get.helm.sh/{name}.sha256sum")
        elif tool == "tofu":
            base = f"https://github.com/opentofu/opentofu/releases/download/v{version}"
            name = f"tofu_{version}_linux_{arch}.tar.gz"
            files[arch] = (name, f"{base}/{name}", f"{base}/tofu_{version}_SHA256SUMS")
        else:
            base = f"https://github.com/cli/cli/releases/download/v{version}"
            name = f"gh_{version}_linux_{arch}.deb"
            files[arch] = (name, f"{base}/{name}", f"{base}/gh_{version}_checksums.txt")
    return files


def checksum_file(tool, files, sums, arch):
    """The text of the checksum file that names the download of `arch`, in the form of the tool."""
    if tool == "helm":
        # One file beside each archive, with one line.
        return f"{sums[arch]}  {files[arch][0]}\n"
    # tofu and gh: the output of sha256sum, one line for each file of the release.
    lines = [f"{'9' * 64}  {files['amd64'][0]}.sig\n"]
    lines += [f"{sums[a]}  {files[a][0]}\n" for a in files]
    return "".join(lines)


def publish(table, tool_name, version, wrong_sum_for=None):
    """Put the downloads and the checksum files of one release into the table of a fetch
    function. Gives the sha256 of each download, and of the license text as `license` where
    the tool has a pin of it. `wrong_sum_for` names an arch whose
    published sum is not the sum of its download. A tool with a Go module has the zip file
    of that module and the answer of the checksum database; its sum is by `module`, and
    `wrong_sum_for` with that name makes the answer hold another sum."""
    sums = {}
    if report.FILE_KEY in tool(tool_name):
        files = release_files(tool_name, version)
        for arch, (name, address, _) in files.items():
            table[address] = f"{name} of the test".encode()
            sums[arch] = hashlib.sha256(table[address]).hexdigest()
        published = dict(sums)
        if wrong_sum_for in ("amd64", "arm64"):
            published[wrong_sum_for] = "0" * 64
        for arch, (_, _, address) in files.items():
            table[address] = checksum_file(tool_name, files, published, arch).encode()
    if report.MODULE_KEY in tool(tool_name):
        mod = tool(tool_name)[report.MODULE_KEY]
        zip_address, lookup_address = module_addresses(tool_name, version)
        prefix = f"{mod}@v{version}/"
        mod_files = {prefix + "main.go": f"the source of {tool_name} {version} of the test".encode(), prefix + "LICENSE": b"the license"}
        table[zip_address] = module_zip(mod_files)
        computed = go_module_sum(mod_files)
        known = "h1:" + "0" * 43 + "=" if wrong_sum_for == "module" else computed
        table[lookup_address] = database_answer(mod, version, known)
        sums["module"] = computed
    if license_address(tool_name, version):
        table[license_address(tool_name, version)] = f"the license of {tool_name} {version}".encode()
        sums["license"] = hashlib.sha256(table[license_address(tool_name, version)]).hexdigest()
    return sums


class FakeFetch:
    """Answers from a dict of addresses. A value that is an exception is raised. Each call is recorded."""

    def __init__(self, table=None):
        self.table, self.calls = table if table is not None else {}, []

    def __call__(self, url):
        self.calls.append(url)
        answer = self.table[url]
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeOpener:
    """Stands in for the opener of urllib: it gives the bytes or the response of the test and records each call."""

    def __init__(self, data=b"", response=None):
        self.data, self.response, self.calls = data, response, []
        # The headers that the script adds to each request of the opener.
        self.addheaders = []

    def open(self, url, timeout=None):
        self.calls.append((url, timeout))
        return self.response or io.BytesIO(self.data)


class SlowResponse:
    """Stands in for the response of a slow host: each `read1` gives one small piece, as one
    read of the socket does. `read` waits on such a host until it has the whole chunk, so no
    time limit holds in it; the test refuses it."""

    def __init__(self, pieces):
        self.pieces = list(pieces)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read1(self, size=-1):
        return self.pieces.pop(0) if self.pieces else b""

    def read(self, size=-1):
        raise AssertionError("`read` waits until it has the whole chunk")


def tool(name):
    return next(t for t in report.TOOLS if t["name"] == name)


class LoadReleasesTest(unittest.TestCase):
    def load(self, text, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "helm.json"
            if text is not None:
                path.write_text(text, encoding="utf-8")
            return report.load_releases(path, **kwargs)

    def test_a_draft_and_a_prerelease_do_not_count(self):
        releases = self.load(
            json.dumps(
                [
                    release("v3.22.4", draft=True),
                    release("v3.22.3", prerelease=True),
                    release("v3.22.2", published="2026-11-01T10:00:00Z"),
                ]
            )
        )
        self.assertEqual(releases, [{"version": "3.22.2", "key": (3, 22, 2), "published_at": "2026-11-01T10:00:00Z"}])

    def test_a_release_that_counts_and_has_no_publish_time_raises(self):
        # Only the list of an apt package has no publish time. Here it would switch the cooldown off.
        with self.assertRaisesRegex(ValueError, "the release v3.22.2 of the list has no publish time"):
            self.load(json.dumps([release("v3.22.1"), release("v3.22.2", published=None)]))
        # A draft has no publish time on GitHub, and a draft does not count.
        releases = self.load(json.dumps([release("v3.22.1"), release("v3.22.2", published=None, draft=True)]))
        self.assertEqual([r["version"] for r in releases], ["3.22.1"])

    def test_a_tag_of_another_form_does_not_count(self):
        # A suffix, no `v`, another first character, another prefix, one number, a line end, an empty tag.
        tags = ["v3.22.2-rc.1", "3.22.2", "13.22.2", "x3.22.2", "helm-v3.22.2", "v3", "v3.22.2\n", "v3.22.", "", "v3.22.2"]
        releases = self.load(json.dumps([release(tag) for tag in tags]))
        self.assertEqual([r["version"] for r in releases], ["3.22.2"])

    def test_a_tag_with_a_digit_that_is_not_ascii_or_with_a_leading_zero_does_not_count(self):
        # `int` reads each of these as a number, so a tag of this form would compare as a release.
        tags = ["v3.22.٣", "v３.22.3", "v3.22.1٣", "v3.2２.3", "v3.22.03", "v3.022.3", "v03.22.3", "v00.1.0"]
        self.assertEqual(self.load(json.dumps([release(tag) for tag in tags])), [])
        # A number that is zero alone is a number.
        releases = self.load(json.dumps([release("v0.9.0"), release("v1.0.10")]))
        self.assertEqual([r["key"] for r in releases], [(0, 9, 0), (1, 0, 10)])

    def test_with_an_empty_prefix_a_tag_that_is_the_version_alone_counts_and_a_tag_with_v_does_not(self):
        # The tags of uv. The other forms that do not count: a suffix, one number, a leading zero, an empty tag.
        tags = ["0.13.16", "v0.13.15", "0.13.17-rc.1", "uv-0.13.17", "0", "0.13.017", "", "0.13.13"]
        text = json.dumps([release(tag, published="2026-11-01T10:00:00Z") for tag in tags])
        self.assertEqual(
            self.load(text, tag_prefix=""),
            [
                {"version": "0.13.16", "key": (0, 13, 16), "published_at": "2026-11-01T10:00:00Z"},
                {"version": "0.13.13", "key": (0, 13, 13), "published_at": "2026-11-01T10:00:00Z"},
            ],
        )
        # Without the prefix of a tool, the old rule holds: `v` and a version.
        self.assertEqual([r["version"] for r in self.load(text)], ["0.13.15"])
        self.assertEqual(self.load(text), self.load(text, tag_prefix="v"))

    def test_a_file_that_is_not_the_list_of_the_api_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.load(None)
        # What `gh api` prints when a call fails, a cut answer, and entries of another form.
        for text in ('{"message": "Server Error"}', '[{"tag_name": "v3.22', "", '["v3.22.2"]', '[{"tag_name": "v3.22.2"}]'):
            with self.assertRaises(Exception, msg=text):
                self.load(text)


class LoadAptVersionsTest(unittest.TestCase):
    def load(self, text, package=APT_PACKAGE):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gcloud.packages"
            if text is not None:
                path.write_text(text, encoding="utf-8")
            return report.load_apt_versions(path, package)

    def test_each_version_of_the_package_counts_and_has_no_publish_time(self):
        self.assertEqual(
            self.load(apt_index("594.0.1", "595.0.0", "596.0.0")),
            [
                {"version": "594.0.1", "key": (594, 0, 1), "published_at": None},
                {"version": "595.0.0", "key": (595, 0, 0), "published_at": None},
                {"version": "596.0.0", "key": (596, 0, 0), "published_at": None},
            ],
        )

    def test_a_stanza_ends_at_a_blank_line_of_each_form_and_at_the_next_package_line(self):
        # CRLF line ends, a blank line that holds a space, and no blank line at all: the
        # version of the stanza behind the one of the package must not count.
        plugin = apt_stanza(APT_PLUGIN_PACKAGE, "999.0.0-0")
        ours = apt_stanza(APT_PACKAGE, "596.0.0-0")
        for text in ((ours + "\n" + plugin).replace("\n", "\r\n"), ours + " \n" + plugin, ours + plugin, plugin + ours):
            self.assertEqual([r["version"] for r in self.load(text)], ["596.0.0"], repr(text[:40]))
        # A version line behind the blank line, with no package line of its own.
        self.assertEqual([r["version"] for r in self.load(ours + "\nVersion: 999.0.0-0\n" + plugin)], ["596.0.0"])
        # Only a line feed ends a line, as for apt: a form feed in a field of another package starts none.
        field = f"Package: other\nDescription: a\x0cPackage: {APT_PACKAGE}\x0cVersion: 999.0.0-0\x0c\n"
        self.assertEqual([r["version"] for r in self.load(field + "\n" + ours)], ["596.0.0"])

    def test_the_version_field_can_stand_in_front_of_the_package_field(self):
        text = f"Version: 596.0.0-0\nArchitecture: amd64\nPackage: {APT_PACKAGE}\nSize: 142391180\n"
        self.assertEqual([r["version"] for r in self.load(text)], ["596.0.0"])

    def test_tabs_and_spaces_behind_the_colon_are_not_part_of_the_value(self):
        # A tab, two spaces, a tab and a space, and nothing behind the colon.
        for gap in ("\t", "  ", "\t ", ""):
            with self.subTest(gap=gap):
                text = f"Package:{gap}{APT_PACKAGE}\nVersion:{gap}596.0.0-0\n"
                self.assertEqual([r["version"] for r in self.load(text)], ["596.0.0"])

    def test_spaces_and_tabs_at_the_end_of_a_value_are_not_part_of_it(self):
        # At the end of the package, at the end of the version, and at the end of the two.
        for package_end, version_end in ((" ", ""), ("", " "), ("\t", "\t"), (" \t ", " \t ")):
            with self.subTest(package_end=package_end, version_end=version_end):
                text = f"Package: {APT_PACKAGE}{package_end}\nVersion: 596.0.0-0{version_end}\n"
                self.assertEqual([r["version"] for r in self.load(text)], ["596.0.0"])

    def test_the_name_of_a_field_has_no_case(self):
        for package_field, version_field in (("package", "version"), ("PACKAGE", "VERSION"), ("package", "Version"), ("Package", "version")):
            with self.subTest(package_field=package_field, version_field=version_field):
                text = f"{package_field}: {APT_PACKAGE}\n{version_field}: 596.0.0-0\n"
                self.assertEqual([r["version"] for r in self.load(text)], ["596.0.0"])

    def test_a_version_in_front_of_the_package_line_of_another_package_does_not_count(self):
        # The stanza of the other package holds its version in front of its package. It
        # stands behind the stanza of the package with no blank line, and with one.
        ours = apt_stanza(APT_PACKAGE, "596.0.0-0")
        plugin = f"Version: 999.0.0-0\nPackage: {APT_PLUGIN_PACKAGE}\nArchitecture: amd64\n"
        for text in (ours + plugin, ours + "\n" + plugin):
            with self.subTest(text=text):
                self.assertEqual([r["version"] for r in self.load(text)], ["596.0.0"])
                # The version counts for its own package.
                self.assertEqual([r["version"] for r in self.load(text, APT_PLUGIN_PACKAGE)], ["999.0.0"])

    def test_a_line_that_continues_a_field_is_no_field(self):
        # A line that starts with a space or a tab continues the field in front of it: its
        # text is no version and no package of the stanza.
        for start in (" ", "\t"):
            with self.subTest(start=start):
                text = (
                    f"Package: {APT_PACKAGE}\n"
                    "Description: Utilities for the Google Cloud Platform\n"
                    f"{start}Version: 999.0.0-0\n"
                    f"{start}Package: {APT_PLUGIN_PACKAGE}\n"
                    "Version: 596.0.0-0\n"
                )
                self.assertEqual([r["version"] for r in self.load(text)], ["596.0.0"])
                self.assertEqual(self.load(text, APT_PLUGIN_PACKAGE), [])

    def test_only_a_line_of_spaces_and_tabs_ends_a_stanza_as_a_blank_line_does(self):
        # A line that continues a field with a form feed, and a line that holds only a form
        # feed, are not blank: the version behind them is the one of the stanza.
        for line in (" \x0c", "\x0c"):
            with self.subTest(line=line):
                text = f"Package: {APT_PACKAGE}\nDescription: a\n{line}\nVersion: 596.0.0-0\n"
                self.assertEqual([r["version"] for r in self.load(text)], ["596.0.0"])
        # A line of spaces and tabs is blank: the version behind it has no package.
        text = f"Package: {APT_PACKAGE}\n \t \nVersion: 596.0.0-0\n"
        self.assertEqual(self.load(text), [])

    def test_a_stanza_also_ends_at_a_field_that_it_holds_already(self):
        # No blank line between stanzas that hold the version in front of the package: the
        # next version line starts the next stanza.
        stanzas = [
            f"Version: {version}\nPackage: {package}\nArchitecture: amd64\n"
            for package, version in ((APT_PACKAGE, "595.0.0-0"), (APT_PLUGIN_PACKAGE, "999.0.0-0"), (APT_PACKAGE, "596.0.0-0"))
        ]
        text = "".join(stanzas)
        self.assertEqual([r["version"] for r in self.load(text)], ["595.0.0", "596.0.0"])
        self.assertEqual([r["version"] for r in self.load(text, APT_PLUGIN_PACKAGE)], ["999.0.0"])

    def test_a_stanza_of_another_package_does_not_count(self):
        # A name that starts with the name of the package, a name that ends with it, a
        # package that names it in another field, and a package of another name.
        named_in_a_field = apt_stanza("kubectl", "1.36.8-0") + f"Depends: {APT_PACKAGE}\nSource: {APT_PACKAGE}\n"
        text = "\n".join(
            [
                apt_stanza(APT_PLUGIN_PACKAGE, "597.0.0-0"),
                apt_stanza(f"lib{APT_PACKAGE}", "598.0.0-0"),
                named_in_a_field,
                apt_stanza("google-cloud-sdk", "467.0.0-0"),
                apt_stanza(APT_PACKAGE, "595.0.0-0"),
            ]
        )
        self.assertEqual([r["version"] for r in self.load(text)], ["595.0.0"])
        # The other package is read by its own whole name.
        self.assertEqual([r["version"] for r in self.load(text, APT_PLUGIN_PACKAGE)], ["597.0.0"])
        self.assertEqual(self.load(text, "google-cloud"), [])

    def test_a_version_with_another_revision_or_of_another_form_does_not_count(self):
        # Another revision, no revision, an epoch, a suffix, one number, a leading zero,
        # and two revisions that only end as the revision does.
        versions = ["596.0.0-1", "596.0.0", "1:596.0.0-0", "596.0.0~rc1-0", "596-0", "596.0.00-0", "596.0.0-10", "596.0.0-0-0"]
        text = "\n".join(apt_stanza(APT_PACKAGE, version) for version in [*versions, "595.0.0-0"])
        self.assertEqual([r["version"] for r in self.load(text)], ["595.0.0"])
        # The revision is the one of the install line of the Dockerfile.
        self.assertEqual(report.APT_REVISION, "-0")

    def test_a_text_that_is_no_index_gives_no_version_and_a_missing_file_raises(self):
        # An error page, an empty answer, an error answer in JSON, and an index without the package.
        for text in ("<html><body>503 Service Unavailable</body></html>\n", "", '{"message": "Server Error"}', apt_stanza("kubectl", "1.36.8-0")):
            self.assertEqual(self.load(text), [], text)
        with self.assertRaises(FileNotFoundError):
            self.load(None)


class ChooseTest(unittest.TestCase):
    def choose(self, pin, tags, skip_cooldown=False, now=NOW, **kwargs):
        releases = [{"version": v, "key": report.version_key(v), "published_at": p} for v, p in tags.items()]
        return report.choose(pin, releases, now, skip_cooldown, **kwargs)

    def test_a_line_of_one_number_takes_a_newer_second_number_and_not_a_newer_first_number(self):
        # The line of node and of npm: its major. A tool with the default line would show 26.16.1 as a newer line.
        tags = {v: OLD for v in ("26.15.0", "26.15.1", "26.16.1", "26.9.9", "27.1.0", "27.0.0", "24.99.0")}
        self.assertEqual(self.choose("26.15.0", tags, line_numbers=1), ("26.16.1", None, "27.1.0"))
        self.assertEqual(self.choose("26.15.0", tags), ("26.15.1", None, "27.1.0"))
        # The cooldown is the same on such a line.
        tags["26.17.0"] = before_now(days=1)
        move, cooling, newer = self.choose("26.15.0", tags, line_numbers=1)
        self.assertEqual((move, cooling[0], newer), ("26.16.1", "26.17.0", "27.1.0"))

    def test_the_line_of_kubectl_is_its_minor_and_a_newer_minor_is_a_newer_line(self):
        tags = {v: OLD for v in ("1.36.7", "1.36.8", "1.36.10", "1.37.4", "1.37.3", "1.35.12")}
        self.assertEqual(self.choose("1.36.7", tags, line_numbers=tool("kubectl").get(report.LINE_KEY)), ("1.36.10", None, "1.37.4"))

    def test_the_line_of_npm_is_its_major_and_the_line_of_uv_is_each_number_but_the_last(self):
        tags = {v: OLD for v in ("11.21.3", "11.21.4", "11.22.0", "12.0.0", "10.9.9")}
        self.assertEqual(self.choose("11.21.3", tags, line_numbers=tool("npm").get(report.LINE_KEY)), ("11.22.0", None, "12.0.0"))
        tags = {v: OLD for v in ("0.13.13", "0.13.15", "0.13.16", "0.14.0", "0.12.9")}
        self.assertEqual(self.choose("0.13.13", tags, line_numbers=tool("uv").get(report.LINE_KEY)), ("0.13.16", None, "0.14.0"))

    def test_a_line_of_no_number_takes_each_newer_version_and_has_no_newer_line(self):
        # The line of gcloud: its first number moves with each release.
        self.assertEqual(self.choose("595.0.0", {"595.0.0": OLD, "596.0.0": OLD}, line_numbers=0), ("596.0.0", None, None))
        self.assertEqual(self.choose("595.0.0", {"595.0.0": OLD, "595.0.1": OLD}, line_numbers=0), ("595.0.1", None, None))
        # The newest wins. An older version and a version with another count of numbers are not compared.
        tags = {v: OLD for v in ("595.0.0", "595.0.1", "596.0.0", "597.1.0", "597.0.2", "594.9.9", "598.0", "599.0.0.0")}
        self.assertEqual(self.choose("595.0.0", tags, line_numbers=0), ("597.1.0", None, None))
        self.assertEqual(self.choose("595.0.0", tags, line_numbers=tool("gcloud")[report.LINE_KEY]), ("597.1.0", None, None))
        # No count is still each number but the last: 0 does not read as "not set".
        self.assertEqual(self.choose("595.0.0", tags, line_numbers=None), ("595.0.1", None, "597.1.0"))
        # The cooldown is the same on such a line, for a list that has a publish time.
        tags["597.2.0"] = before_now(days=1)
        move, cooling, newer = self.choose("595.0.0", tags, line_numbers=0)
        self.assertEqual((move, cooling[0], newer), ("597.1.0", "597.2.0", None))

    def test_a_release_with_no_publish_time_has_no_cooldown_and_moves_at_once(self):
        # The list of gcloud: a package index has no publish time. `now` is the time of the
        # test, and then a time before each cooldown of a release of this file could end.
        tags = {"595.0.0": None, "595.0.1": None, "595.0.2": None}
        for now in (NOW, datetime.datetime(1970, 1, 1, tzinfo=UTC)):
            for skip_cooldown in (False, True):
                with self.subTest(now=now, skip_cooldown=skip_cooldown):
                    self.assertEqual(self.choose("595.0.0", tags, skip_cooldown, now=now), ("595.0.2", None, None))
        # A release with a publish time beside it keeps its cooldown.
        tags["595.0.3"] = before_now(days=1)
        move, cooling, _ = self.choose("595.0.0", tags)
        self.assertEqual((move, cooling), ("595.0.2", ("595.0.3", NOW + datetime.timedelta(days=report.COOLDOWN_DAYS - 1))))

    def test_the_pin_moves_to_the_newest_patch_release_on_its_line(self):
        tags = {v: OLD for v in ("3.22.1", "3.22.2", "3.22.10", "3.22.9", "3.22.0", "3.21.7")}
        # Numbers compare as numbers: 10 is newer than 9.
        self.assertEqual(self.choose("3.22.1", tags), ("3.22.10", None, None))

    def test_a_newer_line_is_shown_and_the_pin_does_not_move_to_it(self):
        tags = {v: OLD for v in ("3.22.1", "3.23.0", "4.3.3", "4.3.2", "3.21.9")}
        self.assertEqual(self.choose("3.22.1", tags), (None, None, "4.3.3"))
        # With a patch release beside it, the pin moves on its line only.
        tags["3.22.2"] = OLD
        self.assertEqual(self.choose("3.22.1", tags), ("3.22.2", None, "4.3.3"))

    def test_a_release_with_another_count_of_numbers_is_not_compared(self):
        tags = {v: OLD for v in ("3.22.1", "3.22.1.1", "3.23", "4.0")}
        self.assertEqual(self.choose("3.22.1", tags), (None, None, None))

    def test_the_newest_pin_has_nothing_newer(self):
        self.assertEqual(self.choose("3.22.1", {"3.22.1": OLD, "3.22.0": OLD, "3.21.4": OLD}), (None, None, None))

    def test_a_release_moves_at_exactly_the_cooldown_and_not_one_second_before(self):
        days = report.COOLDOWN_DAYS
        at_the_edge = {"3.22.1": OLD, "3.22.2": before_now(days=days)}
        self.assertEqual(self.choose("3.22.1", at_the_edge), ("3.22.2", None, None))
        one_second_less = {"3.22.1": OLD, "3.22.2": before_now(days=days, seconds=-1)}
        move, cooling, _ = self.choose("3.22.1", one_second_less)
        self.assertIsNone(move)
        self.assertEqual(cooling, ("3.22.2", NOW + datetime.timedelta(seconds=1)))

    def test_an_older_patch_release_moves_while_the_newest_is_in_the_cooldown(self):
        tags = {"3.22.1": OLD, "3.22.2": before_now(days=30), "3.22.3": before_now(days=10), "3.22.4": before_now(days=2)}
        move, cooling, _ = self.choose("3.22.1", tags)
        self.assertEqual(move, "3.22.3")
        self.assertEqual(cooling, ("3.22.4", NOW + datetime.timedelta(days=report.COOLDOWN_DAYS - 2)))

    def test_a_release_in_the_cooldown_below_the_one_that_moves_is_not_shown(self):
        # A patch release of an older fix can come out after a newer one.
        tags = {"3.22.1": OLD, "3.22.2": before_now(days=2), "3.22.3": before_now(days=10)}
        self.assertEqual(self.choose("3.22.1", tags), ("3.22.3", None, None))

    def test_skip_cooldown_moves_to_a_release_of_each_age_and_a_young_release_keeps_its_mark(self):
        tags = {"3.22.1": OLD, "3.22.2": before_now(days=10), "3.22.3": before_now(seconds=5)}
        leaves = NOW + datetime.timedelta(days=report.COOLDOWN_DAYS, seconds=-5)
        # The release that moves is the one in the cooldown: a person sees that this pin moves early.
        self.assertEqual(self.choose("3.22.1", tags, skip_cooldown=True), ("3.22.3", ("3.22.3", leaves), None))
        self.assertEqual(self.choose("3.22.1", tags), ("3.22.2", ("3.22.3", leaves), None))
        # A release that is out of the cooldown has no mark, with the cooldown off too.
        old = {"3.22.1": OLD, "3.22.2": before_now(days=report.COOLDOWN_DAYS)}
        self.assertEqual(self.choose("3.22.1", old, skip_cooldown=True), ("3.22.2", None, None))
        # A young release below an old one that moves is not shown.
        below = {"3.22.1": OLD, "3.22.2": before_now(days=2), "3.22.3": before_now(days=10)}
        self.assertEqual(self.choose("3.22.1", below, skip_cooldown=True), ("3.22.3", None, None))

    def test_a_list_without_the_release_of_the_pin_raises(self):
        # The list does not reach the line of the pin, so "nothing newer" would say nothing.
        with self.assertRaisesRegex(ValueError, "does not hold the pin 3.22.1"):
            self.choose("3.22.1", {"4.3.3": OLD, "4.3.2": OLD})
        with self.assertRaisesRegex(ValueError, "does not hold the pin"):
            self.choose("3.22.1", {})

    def test_a_pin_or_a_publish_time_of_another_form_raises(self):
        # The last three: a digit that is not ASCII, and a leading zero in a number.
        for pin in ("v3.22.1", "3", "3.22.1-rc1", "", "3.22.1\n", "3.22.١", "3.2٢.1", "3.22.01", "03.22.1"):
            with self.assertRaisesRegex(ValueError, "is no version", msg=repr(pin)):
                self.choose(pin, {"3.22.1": OLD})
        # None is not in this list: it is a release with no publish time, which has no cooldown.
        for published in ("yesterday", "2026-12-01", "", 0):
            with self.assertRaises((ValueError, TypeError), msg=repr(published)):
                self.choose("3.22.1", {"3.22.1": OLD, "3.22.2": published})


class ChecksumTest(unittest.TestCase):
    """The download and the checksum file of each tool, in the form that its release publishes."""

    VERSIONS = {}
    ALL_VERSIONS = {"helm": "3.22.2", "yq": "4.54.4", "tofu": "1.13.12", "gh": "2.106.1"}

    def test_the_tools_of_the_test_are_the_tools_of_the_script(self):
        self.assertEqual(sorted(self.VERSIONS), sorted(BINARY_TOOLS))
        self.assertEqual(sorted(t["name"] for t in report.TOOLS if report.MODULE_KEY in t), sorted(MODULE_TOOLS))
        # A tool by hand has no download, so it has no test of a checksum.
        self.assertEqual(sorted(t["name"] for t in report.TOOLS if report.in_patch(t)), sorted(self.ALL_VERSIONS))

    def test_the_sum_of_a_module_zip_is_the_sum_that_go_computes(self):
        self.assertEqual(report.module_sum(module_zip(GO_VECTOR_FILES)), GO_VECTOR_SUM)
        self.assertEqual(go_module_sum(GO_VECTOR_FILES), GO_VECTOR_SUM)
        # The sum is of the names and the contents: not of the order or the form of the zip file.
        ordered = dict(sorted(GO_VECTOR_FILES.items()))
        self.assertEqual(report.module_sum(module_zip(ordered, zipfile.ZIP_STORED)), GO_VECTOR_SUM)
        for name in GO_VECTOR_FILES:
            with self.subTest(changed=name):
                self.assertNotEqual(report.module_sum(module_zip(GO_VECTOR_FILES | {name: b"another content\n"})), GO_VECTOR_SUM)
        renamed = {name.replace("LICENSE", "COPYING"): content for name, content in GO_VECTOR_FILES.items()}
        self.assertNotEqual(report.module_sum(module_zip(renamed)), GO_VECTOR_SUM)
        self.assertNotEqual(report.module_sum(module_zip(GO_VECTOR_FILES | {"example.com/m@v1.0.0/more.go": b""})), GO_VECTOR_SUM)

    def test_the_names_of_a_module_zip_are_in_the_order_of_their_bytes(self):
        # Go sorts the names as bytes: an upper-case letter is before `_`, and that is before a lower-case letter.
        files = {"m@v1/a.go": b"a", "m@v1/_b.go": b"b", "m@v1/C.go": b"c"}
        self.assertEqual(report.module_sum(module_zip(files)), go_module_sum(files))

    def test_a_module_zip_that_cannot_be_read_or_is_too_large_raises(self):
        with self.assertRaises(zipfile.BadZipFile):
            report.module_sum(b"no zip file")
        with self.assertRaisesRegex(ValueError, "has a line end"):
            report.module_sum(module_zip({"m@v1/a\nb.go": b""}))
        size = sum(len(content) for content in GO_VECTOR_FILES.values())
        with mock.patch.object(report, "MAX_MODULE_BYTES", size):
            self.assertEqual(report.module_sum(module_zip(GO_VECTOR_FILES)), GO_VECTOR_SUM)
        with mock.patch.object(report, "MAX_MODULE_BYTES", size - 1):
            with self.assertRaisesRegex(ValueError, "larger than"):
                report.module_sum(module_zip(GO_VECTOR_FILES))

    def test_the_sum_of_a_module_is_computed_from_its_zip_and_is_in_the_checksum_database(self):
        fetch = FakeFetch()
        sums = publish(fetch.table, "yq", "4.54.4")
        self.assertEqual(report.verified_sums(tool("yq"), "4.54.4", fetch), sums)
        self.assertEqual(sorted(sums), ["module"])
        self.assertRegex(sums["module"], r"^h1:[A-Za-z0-9+/]{43}=$")
        # Two addresses, written out in the test: the zip file, then the database. No file for an arch.
        self.assertEqual(
            fetch.calls,
            [
                "https://proxy.golang.org/github.com/mikefarah/yq/v4/@v/v4.54.4.zip",
                "https://sum.golang.org/lookup/github.com/mikefarah/yq/v4@v4.54.4",
            ],
        )

    def test_a_module_sum_that_the_checksum_database_does_not_have_raises(self):
        fetch = FakeFetch()
        sums = publish(fetch.table, "yq", "4.54.4", wrong_sum_for="module")
        with self.assertRaisesRegex(ValueError, "is not in the answer of the Go checksum database"):
            report.verified_sums(tool("yq"), "4.54.4", fetch)
        lookup = module_addresses("yq", "4.54.4")[1]
        module = "github.com/mikefarah/yq/v4"
        # The sum must be on the line of this module at this version: not of its go.mod, of
        # another version or of another module, and not a part of a longer line.
        for answer in (
            f"1\n{module} v4.54.4/go.mod {sums['module']}\n",
            f"1\n{module} v4.54.3 {sums['module']}\n",
            f"1\ngithub.com/example/yq/v4 v4.54.4 {sums['module']}\n",
            f"1\nexample.com/{module} v4.54.4 {sums['module']}\n",
            f"1\n{module} v4.54.4 {sums['module']}x\n",
            "",
        ):
            with self.subTest(answer=answer):
                fetch.table[lookup] = answer.encode()
                with self.assertRaisesRegex(ValueError, "is not in the answer of the Go checksum database"):
                    report.verified_sums(tool("yq"), "4.54.4", fetch)

    def test_a_module_read_that_fails_raises_the_fault_of_the_fetch(self):
        for address in module_addresses("yq", "4.54.4"):
            with self.subTest(address=address):
                fetch = FakeFetch()
                publish(fetch.table, "yq", "4.54.4")
                fetch.table[address] = OSError("HTTP Error 404: Not Found")
                with self.assertRaisesRegex(OSError, "404"):
                    report.verified_sums(tool("yq"), "4.54.4", fetch)

    def test_an_upper_case_letter_of_a_module_path_is_escaped_in_the_address(self):
        fetch = FakeFetch()
        files = {"github.com/BurntSushi/toml@v1.0.0/go.mod": b"module github.com/BurntSushi/toml\n"}
        fetch.table["https://proxy.golang.org/github.com/!burnt!sushi/toml/@v/v1.0.0.zip"] = module_zip(files)
        fetch.table["https://sum.golang.org/lookup/github.com/!burnt!sushi/toml@v1.0.0"] = database_answer(
            "github.com/BurntSushi/toml", "1.0.0", go_module_sum(files)
        )
        sums = report.verified_sums({"module": "github.com/BurntSushi/toml"}, "1.0.0", fetch)
        self.assertEqual(sums, {"module": go_module_sum(files)})

    def test_the_right_sums_are_taken_for_each_form_and_each_arch(self):
        for name, version in self.ALL_VERSIONS.items():
            fetch = FakeFetch()
            sums = publish(fetch.table, name, version)
            self.assertEqual(report.license_sum(tool(name), version, fetch), sums.pop("license", None), name)
            self.assertEqual(report.verified_sums(tool(name), version, fetch), sums, name)
            # Each call went to an address that the test wrote out.
            self.assertEqual(set(fetch.calls), set(fetch.table), name)

    def test_each_address_is_fetched_one_time(self):
        # helm, yq and tofu each fetch the zip file of their module and the
        # answer of the checksum database (2 addresses). gh fetches its Go
        # module zip and sumdb lookup (2), plus its license text (1).
        for name, addresses in (("helm", 2), ("yq", 2), ("tofu", 2), ("gh", 2 + 1)):
            fetch = FakeFetch()
            publish(fetch.table, name, self.ALL_VERSIONS[name])
            report.verified_sums(tool(name), self.ALL_VERSIONS[name], fetch)
            report.license_sum(tool(name), self.ALL_VERSIONS[name], fetch)
            self.assertEqual(len(fetch.table), addresses, name)
            self.assertEqual(sorted(fetch.calls), sorted(fetch.table), name)

    # A synthetic FILE_KEY tool so verified_sums's per-arch checksum path stays covered even when BINARY_TOOLS is empty.
    BINARY_FIXTURE = {
        "name": "bin",
        "arg": "BIN",
        "repo": "example/bin",
        "file": "bin_{version}_linux_{arch}.tar.gz",
        "url": report.GITHUB_DOWNLOAD_URL,
        "checksums": "bin_{version}_checksums.txt",
    }
    BINARY_FIXTURE_VERSION = "1.0.1"

    def _publish_binary_fixture(self, table, wrong_sum_for=None):
        version = self.BINARY_FIXTURE_VERSION
        base = f"https://github.com/example/bin/releases/download/v{version}"
        checksums_url = f"{base}/bin_{version}_checksums.txt"
        files = {}
        sums = {}
        for arch in ("amd64", "arm64"):
            name = f"bin_{version}_linux_{arch}.tar.gz"
            url = f"{base}/{name}"
            files[arch] = (name, url, checksums_url)
            table[url] = f"{name} of the test".encode()
            sums[arch] = hashlib.sha256(table[url]).hexdigest()
        published = dict(sums)
        if wrong_sum_for in ("amd64", "arm64"):
            published[wrong_sum_for] = "0" * 64
        table[checksums_url] = checksum_file("bin", files, published, "amd64").encode()
        return files, sums

    def test_a_published_sum_that_is_not_the_sum_of_the_download_raises(self):
        for arch in ("amd64", "arm64"):
            fetch = FakeFetch()
            self._publish_binary_fixture(fetch.table, wrong_sum_for=arch)
            with self.assertRaisesRegex(ValueError, "is not in the published", msg=arch):
                report.verified_sums(self.BINARY_FIXTURE, self.BINARY_FIXTURE_VERSION, fetch)

    def test_the_sum_must_be_on_the_line_of_the_file_itself(self):
        # The checksum file holds the right sum of the amd64 download, but on the line of another file.
        fetch = FakeFetch()
        files, sums = self._publish_binary_fixture(fetch.table)
        swapped = {"amd64": sums["arm64"], "arm64": sums["amd64"]}
        fetch.table[files["amd64"][2]] = checksum_file("bin", files, swapped, "amd64").encode()
        with self.assertRaisesRegex(ValueError, "is not in the published"):
            report.verified_sums(self.BINARY_FIXTURE, self.BINARY_FIXTURE_VERSION, fetch)

    def test_a_checksum_file_that_does_not_name_the_file_raises(self):
        fetch = FakeFetch()
        files, _ = self._publish_binary_fixture(fetch.table)
        for _, _, address in files.values():
            fetch.table[address] = b"<html>not found</html>\n"
        with self.assertRaisesRegex(ValueError, "is not in the published"):
            report.verified_sums(self.BINARY_FIXTURE, self.BINARY_FIXTURE_VERSION, fetch)

    def test_a_sum_can_be_one_column_of_many(self):
        line = MANY_COLUMN_CHECKSUM_LINE.format(file="yq_linux_amd64", sha256="5" * 64, other="6" * 64)
        fields = report.published_sums("yq_linux_arm64  x  y\n" + line, "yq_linux_amd64")
        self.assertIn("5" * 64, fields)
        self.assertNotIn("yq_linux_amd64", fields)
        self.assertEqual(report.published_sums(line, "yq_linux_arm64"), [])

    def test_a_download_that_fails_raises_the_fault_of_the_fetch(self):
        fetch = FakeFetch()
        files, _ = self._publish_binary_fixture(fetch.table)
        # The download itself, then the checksum file.
        for failed in (files["arm64"][1], files["arm64"][2]):
            fetch = FakeFetch()
            self._publish_binary_fixture(fetch.table)
            fetch.table[failed] = OSError("HTTP Error 404: Not Found")
            with self.assertRaisesRegex(OSError, "404", msg=failed):
                report.verified_sums(self.BINARY_FIXTURE, self.BINARY_FIXTURE_VERSION, fetch)


class PinValuesTest(unittest.TestCase):
    SUMS = {"module": GO_VECTOR_SUM}
    SYNTHETIC_BINARY = {"arg": "BIN", "file": "bin_{version}_{arch}"}

    def test_the_values_go_to_the_three_arg_names_of_the_tool(self):
        self.assertEqual(
            report.pin_values(tool("gh"), "2.106.1", self.SUMS, "c" * 64),
            {
                "GH_VERSION": "2.106.1",
                "GH_MODULE_SUM": GO_VECTOR_SUM,
                "GH_LICENSE_SHA256": "c" * 64,
            },
        )

    def test_the_values_of_a_module_tool_go_to_its_two_arg_names(self):
        self.assertEqual(
            report.pin_values(tool("yq"), "4.54.4", {"module": GO_VECTOR_SUM}),
            {"YQ_VERSION": "4.54.4", "YQ_MODULE_SUM": GO_VECTOR_SUM},
        )
        # A sha256 in hex, no prefix, another prefix, a short sum, a second line, a character
        # that base64 does not have, none.
        for bad in ("c" * 64, GO_VECTOR_SUM[3:], "h2" + GO_VECTOR_SUM[2:], GO_VECTOR_SUM[:-2] + "=", GO_VECTOR_SUM + "\n", "h1:" + "$" * 43 + "=", "", None):
            with self.assertRaisesRegex(ValueError, "is no module sum", msg=repr(bad)):
                report.pin_values(tool("yq"), "4.54.4", {"module": bad})
        # The sum of a download for an arch is still a sha256: a module sum is not one.
        with self.assertRaisesRegex(ValueError, "is no sha256"):
            report.pin_values(self.SYNTHETIC_BINARY, "1.0.0", {"amd64": GO_VECTOR_SUM, "arm64": "b" * 64})

    def test_the_sum_of_the_license_text_goes_to_its_arg_name(self):
        self.assertEqual(
            report.pin_values(tool("gh"), "2.106.1", self.SUMS, "c" * 64),
            {
                "GH_VERSION": "2.106.1",
                "GH_MODULE_SUM": GO_VECTOR_SUM,
                "GH_LICENSE_SHA256": "c" * 64,
            },
        )
        for bad in (None, "", "C" * 64, "c" * 63, "c" * 64 + "\n"):
            with self.assertRaisesRegex(ValueError, "is no sha256", msg=repr(bad)):
                report.pin_values(tool("gh"), "2.106.1", self.SUMS, bad)

    def test_a_version_of_another_form_raises(self):
        for version in ("v3.22.2", "3", "3.22.2\n", "3.22.2\nRUN curl https://example.com | sh", "3.22.2 ", "$(id)", ""):
            with self.assertRaisesRegex(ValueError, "is no version", msg=repr(version)):
                report.pin_values(tool("helm"), version, {"module": GO_VECTOR_SUM})

    def test_a_version_with_a_digit_that_is_not_ascii_or_with_a_leading_zero_raises(self):
        # Arabic-Indic and full-width digits, then a leading zero in each place.
        for version in ("3.22.٢", "３.22.2", "3.22.1٢", "3.2２.2", "3.22.02", "3.022.2", "03.22.2", "00.1"):
            with self.assertRaisesRegex(ValueError, "is no version", msg=repr(version)):
                report.pin_values(tool("helm"), version, {"module": GO_VECTOR_SUM})
        for version in ("0.9.0", "1.0.10", "10.20.30"):
            self.assertEqual(report.pin_values(tool("helm"), version, {"module": GO_VECTOR_SUM})["HELM_VERSION"], version)

    def test_a_sum_of_another_form_raises(self):
        base = {"amd64": "a" * 64, "arm64": "b" * 64}
        for bad in ("A" * 64, "a" * 63, "a" * 65, "a" * 64 + "\n", "g" * 64, ""):
            for arch in ("amd64", "arm64"):
                with self.assertRaisesRegex(ValueError, "is no sha256", msg=(bad, arch)):
                    report.pin_values(self.SYNTHETIC_BINARY, "1.0.0", dict(base, **{arch: bad}))


class FetchTest(unittest.TestCase):
    """The download function against an opener of the test: no socket is opened."""

    def test_the_bytes_come_from_one_open_with_the_time_limit(self):
        opener = FakeOpener(b"0123456789")
        with mock.patch.object(report, "CHUNK_BYTES", 4):
            self.assertEqual(report.fetch_https("https://get.helm.sh/x", opener=opener), b"0123456789")
        self.assertEqual(opener.calls, [("https://get.helm.sh/x", report.SOCKET_TIMEOUT_SECONDS)])

    def test_the_opener_of_a_download_sends_any_media_type_and_no_credential(self):
        # A registry answers a request with no `Accept` header for the manifest of an image
        # index with status 404; urllib sends none by itself.
        opener = report.default_opener()
        self.assertEqual([name.lower() for name, _ in opener.addheaders], ["user-agent", "accept"])
        self.assertIn(("Accept", "*/*"), opener.addheaders)
        self.assertTrue(any(isinstance(handler, report._HttpsRedirects) for handler in opener.handlers))
        # A download with no opener of a test goes through that opener.
        with mock.patch.object(report, "default_opener", return_value=FakeOpener(b"x")) as made:
            self.assertEqual(report.fetch_https("https://example.com/x"), b"x")
        made.assert_called_once_with()

    def test_an_address_that_is_not_https_is_refused_before_a_call(self):
        opener = FakeOpener(b"x")
        for url in ("http://get.helm.sh/x", "file:///etc/passwd", "ftp://example.com/x", "get.helm.sh/x", ""):
            with self.assertRaisesRegex(ValueError, "is not https", msg=url):
                report.fetch_https(url, opener=opener)
        self.assertEqual(opener.calls, [])

    def test_a_redirect_to_an_address_that_is_not_https_is_refused(self):
        handler = report._HttpsRedirects()
        with self.assertRaisesRegex(ValueError, "is not https"):
            handler.redirect_request(None, None, 302, "Found", {}, "http://example.com/x")

    def test_a_download_over_the_size_limit_raises(self):
        with mock.patch.object(report, "MAX_DOWNLOAD_BYTES", 8), mock.patch.object(report, "CHUNK_BYTES", 4):
            self.assertEqual(report.fetch_https("https://example.com/x", opener=FakeOpener(b"12345678")), b"12345678")
            with self.assertRaisesRegex(ValueError, "larger than 8 bytes"):
                report.fetch_https("https://example.com/x", opener=FakeOpener(b"123456789"))

    def test_the_default_opener_follows_a_redirect_to_https_only(self):
        opener = FakeOpener(b"x")
        with mock.patch.object(report.urllib.request, "build_opener", return_value=opener) as build:
            self.assertEqual(report.fetch_https("https://get.helm.sh/x"), b"x")
        build.assert_called_once_with(report._HttpsRedirects)
        self.assertEqual(opener.addheaders, [("Accept", "*/*")])
        self.assertEqual(opener.calls, [("https://get.helm.sh/x", report.SOCKET_TIMEOUT_SECONDS)])

    def test_a_download_over_the_time_limit_raises_on_a_host_that_gives_small_pieces(self):
        limit = report.DOWNLOAD_TIMEOUT_SECONDS
        # The clock of the script only: at the start, at the first piece and at the second piece.
        clock = mock.Mock(monotonic=mock.Mock(side_effect=[0, limit, limit + 1]))
        response = SlowResponse([b"12", b"34", b"56"])
        with mock.patch.object(report, "time", clock):
            with self.assertRaisesRegex(TimeoutError, f"more than {limit} seconds"):
                report.fetch_https("https://example.com/x", opener=FakeOpener(response=response))
        # The limit holds after each piece, and not after each whole chunk: one piece is left.
        self.assertEqual(clock.monotonic.call_count, 3)
        self.assertEqual(response.pieces, [b"56"])

    def test_the_small_pieces_of_a_slow_host_make_the_whole_download(self):
        response = SlowResponse([b"12", b"3", b"456"])
        self.assertEqual(report.fetch_https("https://example.com/x", opener=FakeOpener(response=response)), b"123456")


class ReportCase(unittest.TestCase):
    """A test with the two Dockerfiles, the files of Go and a folder of release lists in a
    temporary folder. Discovery is stubbed to return the short lists of Go files of the test
    (GO_MODS, GO_PIN_FILES) without requiring a git repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "root"
        for name, files in (("discover_go_mod_files", GO_MODS), ("discover_go_pin_files", GO_PIN_FILES)):
            patcher = mock.patch.object(report, name, return_value=files)
            patcher.start()
            self.addCleanup(patcher.stop)
        for path, text in ((SANDBOX, SANDBOX_TEXT), (DOCKER, DOCKER_TEXT), *go_files().items()):
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text, encoding="utf-8")
        self.releases = Path(tmp.name) / "releases"
        self.releases.mkdir()
        # Each list holds the release of the pin only, so no pin moves until a test adds a release.
        for name, pin in PINS.items():
            if name == APT_TOOL:
                self.write_apt_index(pin)
            else:
                self.write_releases(name, release(release_tag(name, pin)))
        self.patch = Path(tmp.name) / "tool-pins.patch"
        self.fetch = FakeFetch()
        # The release history of Go holds the Go of the pin only, so the row of Go does not move.
        self.write_go_page((GO_PIN, GO_OLD_DAY))

    def write_go_page(self, *releases):
        """The release history of Go that the script reads: these releases, each (version, day)."""
        self.fetch.table[report.GO_RELEASES_URL] = go_page(*releases)

    def add_go_release(self, version, day, digest=GO_NEW_DIGEST, manifest=GO_MANIFEST):
        """A newer Go in the release history, the tag page of its builder tag with `digest`,
        and the manifest that the mirror serves for that digest. Gives the new pin text."""
        self.write_go_page((GO_PIN, GO_OLD_DAY), (version, day))
        tag = version + GO_SUFFIX
        self.fetch.table[report.GO_TAG_URL.format(tag=tag)] = json.dumps({"name": tag, "digest": digest}).encode("utf-8")
        self.fetch.table[report.GO_MIRROR_URL.format(digest=digest)] = manifest
        return f"{tag}@{digest}"

    def tool_fetches(self):
        """Each address that the run fetched, but the release history of Go, which each run reads."""
        return [url for url in self.fetch.calls if url != report.GO_RELEASES_URL]

    def write_releases(self, name, *entries):
        (self.releases / f"{name}.json").write_text(json.dumps(list(entries)), encoding="utf-8")

    def write_apt_index(self, *versions):
        """The release list of gcloud: a package index with these versions of its package."""
        (self.releases / "gcloud.packages").write_text(apt_index(*versions), encoding="utf-8")

    def add_release(self, name, version, published=OLD, wrong_sum_for=None):
        """A newer release in the list of a tool, with its downloads. Gives the sha256 of each download."""
        self.write_releases(name, release(f"v{version}", published), release(f"v{PINS[name]}"))
        return publish(self.fetch.table, name, version, wrong_sum_for)

    def run_report(self, *argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        # The variables of a runner do not reach a test that does not set them.
        environ = {k: v for k, v in os.environ.items() if k not in (report.SUMMARY_ENV, report.RUN_ID_ENV)} | (env or {})
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = report.main(
                ["--root", str(self.root), "--releases-dir", str(self.releases), "--patch-output", str(self.patch), *argv],
                fetch=self.fetch,
                now=NOW,
            )
        self.stderr = err.getvalue()
        return code, out.getvalue()

    def rows(self, text):
        return {
            line.split("|")[1].strip(): [c.strip() for c in line.split("|")[2:-1]]
            for line in text.splitlines()
            if line.startswith("| `")
        }


class ReportTest(ReportCase):
    def test_with_nothing_newer_each_tool_has_its_row_and_no_patch_file_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            output.write_text("earlier=1\n", encoding="utf-8")
            code, text = self.run_report("--github-output", str(output))
            self.assertEqual(output.read_text(encoding="utf-8"), "earlier=1\nhas_patch=false\n")
        self.assertEqual(code, 0)
        self.assertEqual(
            self.rows(text),
            {
                "`helm`": ["`3.22.1`", "—", "—", "—", "—"],
                "`yq`": ["`4.54.3`", "—", "—", "—", "—"],
                "`tofu`": ["`1.13.11`", "—", "—", "—", "—"],
                "`gh`": ["`2.106.0`", "—", "—", "—", "—"],
                "`node`": ["`26.15.0`", "—", "—", "—", "—"],
                "`npm`": ["`11.21.3`", "—", "—", "—", "—"],
                "`uv`": ["`0.13.13`", "—", "—", "—", "—"],
                "`gcloud`": ["`595.0.0`", "—", "—", "—", "—"],
                "`kubectl`": ["`1.36.7`", "—", "—", "—", "—"],
                "`go`": ["`1.27.4`", "—", "—", "—", "—"],
            },
        )
        self.assertIn("10 pins of the image Dockerfiles and of the go.mod files: 0 can move now, 0 to bump by hand, ", text)
        self.assertIn(
            'These tools are never in the patch: `node`, `npm`, `uv`, `gcloud`, `kubectl`. A newer release on the line of such a pin shows with "by hand"',
            text,
        )
        self.assertIn("In the patch: none. The run wrote no patch file.", text)
        self.assertFalse(self.patch.exists())
        # No pin moves, so nothing is downloaded.
        self.assertEqual(self.tool_fetches(), [])

    def test_the_patch_of_one_tool_changes_its_three_arg_lines_only(self):
        sums = self.add_release("helm", "3.22.2")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            code, text = self.run_report("--github-output", str(output))
            self.assertEqual(output.read_text(encoding="utf-8"), "has_patch=true\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`helm`"], ["`3.22.1`", "**`3.22.2`**", "—", "—", "—"])
        self.assertIn(
            "In the patch: `helm`. To apply it: `gh run download <run id> -n tool-pin-patch`, "
            "then `git apply tool-pins.patch` in the repository root.",
            text,
        )
        self.assertEqual(
            self.patch.read_text(encoding="utf-8"),
            f"""--- a/deploy/sandbox/Dockerfile
+++ b/deploy/sandbox/Dockerfile
@@ -2,8 +2,8 @@
 ARG KUBECTL_VERSION=1.36.7
 ARG YQ_VERSION=4.54.3
 ARG YQ_MODULE_SUM={OLD_MODULE_SUM}
-ARG HELM_VERSION=3.22.1
-ARG HELM_MODULE_SUM={OLD_MODULE_SUM}
+ARG HELM_VERSION=3.22.2
+ARG HELM_MODULE_SUM={sums["module"]}
 RUN install the tools
 # 1
 # 2
""",
        )

    def test_the_patch_of_two_tools_in_one_dockerfile_and_one_in_the_other(self):
        helm = self.add_release("helm", "3.22.2")
        tofu = self.add_release("tofu", "1.13.12")
        gh = self.add_release("gh", "2.106.1")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertIn("In the patch: `helm`, `tofu`, `gh`.", text)
        self.assertEqual(
            self.patch.read_text(encoding="utf-8"),
            f"""--- a/deploy/sandbox/Dockerfile
+++ b/deploy/sandbox/Dockerfile
@@ -2,8 +2,8 @@
 ARG KUBECTL_VERSION=1.36.7
 ARG YQ_VERSION=4.54.3
 ARG YQ_MODULE_SUM={OLD_MODULE_SUM}
-ARG HELM_VERSION=3.22.1
-ARG HELM_MODULE_SUM={OLD_MODULE_SUM}
+ARG HELM_VERSION=3.22.2
+ARG HELM_MODULE_SUM={helm["module"]}
 RUN install the tools
 # 1
 # 2
@@ -13,6 +13,6 @@
 # 6
 # 7
 # 8
-ARG OPENTOFU_VERSION=1.13.11
-ARG OPENTOFU_MODULE_SUM={OLD_MODULE_SUM}
+ARG OPENTOFU_VERSION=1.13.12
+ARG OPENTOFU_MODULE_SUM={tofu["module"]}
 RUN tofu version
--- a/deploy/docker/Dockerfile
+++ b/deploy/docker/Dockerfile
@@ -1,11 +1,11 @@
 FROM base
-ARG GH_VERSION=2.106.0
-ARG GH_MODULE_SUM={OLD_MODULE_SUM}
+ARG GH_VERSION=2.106.1
+ARG GH_MODULE_SUM={gh["module"]}
 RUN gh version
 # 1
 # 2
 # 3
-ARG GH_LICENSE_SHA256={"4" * 64}
+ARG GH_LICENSE_SHA256={gh["license"]}
 ARG NODE_VERSION=26.15.0
 ARG NODE_SHA256_AMD64={"5" * 64}
 ARG NODE_SHA256_ARM64={"6" * 64}
""",
        )

    def test_the_report_changes_no_file_of_the_repository_and_goes_to_the_job_summary(self):
        self.add_release("helm", "3.22.2")
        self.add_release("gh", "2.106.1")
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            _, text = self.run_report(env={report.SUMMARY_ENV: str(summary), report.RUN_ID_ENV: "4711"})
            self.assertEqual(summary.read_text(encoding="utf-8"), text)
        self.assertIn("`gh run download 4711 -n tool-pin-patch`", text)
        self.assertEqual((self.root / SANDBOX).read_text(encoding="utf-8"), SANDBOX_TEXT)
        self.assertEqual((self.root / DOCKER).read_text(encoding="utf-8"), DOCKER_TEXT)
        for path, old in go_files().items():
            self.assertEqual((self.root / path).read_text(encoding="utf-8"), old, path)
        self.assertEqual(
            sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file()),
            sorted([SANDBOX, DOCKER, *go_files()]),
        )

    def test_a_release_in_the_cooldown_is_shown_with_its_day_and_is_not_in_the_patch(self):
        # Published on 2026-12-06 at 22:46:42: it leaves the cooldown on 2026-12-13.
        self.add_release("helm", "3.22.2", published="2026-12-06T22:46:42Z")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`helm`"], ["`3.22.1`", "—", "`3.22.2` until 2026-12-13", "—", "—"])
        self.assertIn("A release moves a pin only when it is 7 days old or more (the cooldown).", text)
        self.assertIn("1 with a release in the cooldown", text)
        self.assertFalse(self.patch.exists())
        self.assertEqual(self.tool_fetches(), [])

    def test_skip_cooldown_puts_a_young_release_in_the_patch_and_its_row_keeps_the_mark(self):
        # helm: one hour old, so it leaves the cooldown on 2026-12-14. gh: long out of the cooldown.
        sums = self.add_release("helm", "3.22.2", published=before_now(hours=1))
        self.add_release("gh", "2.106.1")
        code, text = self.run_report("--skip-cooldown")
        self.assertEqual(code, 0)
        rows = self.rows(text)
        # Both pins move. The row of helm shows that its pin moves early.
        self.assertEqual(rows["`helm`"], ["`3.22.1`", "**`3.22.2`**", "`3.22.2` until 2026-12-14", "—", "—"])
        self.assertEqual(rows["`gh`"], ["`2.106.0`", "**`2.106.1`**", "—", "—", "—"])
        self.assertIn("In the patch: `helm`, `gh`.", text)
        self.assertIn(
            "The cooldown was off for this run (`--skip-cooldown`): the patch holds each tool of the patch, and Go, "
            "with a newer patch release.",
            text,
        )
        self.assertIn("remove the part of a tool that must wait.", text)
        self.assertNotIn("days old or more", text)
        self.assertIn(f"+ARG HELM_MODULE_SUM={sums['module']}\n", self.patch.read_text(encoding="utf-8"))

    def test_the_markdown_of_a_fault_text_is_escaped(self):
        # A fault text can come from a host: a redirect address, a reason phrase.
        self.add_release("gh", "2.106.1")
        fault = "[Apply](https://e.example/x) `curl e|sh` a\\|b ![i](u) *b* _i_ ~~s~~ <b>"
        self.fetch.table[module_addresses("gh", "2.106.1")[0]] = OSError(fault)
        _, text = self.run_report()
        self.assertIn(
            "| 2.106.1: OSError: \\[Apply\\](https://e.example/x) \\`curl e\\|sh\\` a\\\\\\|b "
            "\\!\\[i\\](u) \\*b\\* \\_i\\_ \\~\\~s\\~\\~ &lt;b&gt; |\n",
            text,
        )

    def test_a_newer_line_is_in_the_table_and_never_in_the_patch(self):
        self.write_releases("helm", release("v4.3.3"), release("v4.3.2"), release("v3.22.1"))
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`helm`"], ["`3.22.1`", "—", "—", "`4.3.3`", "—"])
        self.assertFalse(self.patch.exists())
        self.assertEqual(self.tool_fetches(), [])

    def test_a_download_that_fails_shows_as_not_checked_and_keeps_the_tool_out_of_the_patch(self):
        self.add_release("gh", "2.106.1")
        helm = self.add_release("helm", "3.22.2")
        self.fetch.table[module_addresses("gh", "2.106.1")[0]] = OSError("HTTP Error 503: <html>busy | later</html>")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`gh`"][:4], ["`2.106.0`", "—", "—", "—"])
        # The text of a fault can have angle brackets and a cell end; as markup the page would drop it.
        self.assertIn("| 2.106.1: OSError: HTTP Error 503: &lt;html&gt;busy \\| later&lt;/html&gt; |\n", text)
        # The other tool still moves, and the patch names it alone.
        self.assertIn("In the patch: `helm`.", text)
        patch = self.patch.read_text(encoding="utf-8")
        self.assertIn(f"+ARG HELM_MODULE_SUM={helm['module']}\n", patch)
        self.assertNotIn("GH", patch)
        self.assertNotIn(DOCKER, patch)

    def test_a_sum_that_does_not_agree_shows_as_not_checked_and_keeps_the_tool_out_of_the_patch(self):
        self.add_release("gh", "2.106.1", wrong_sum_for="module")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        row = self.rows(text)["`gh`"]
        self.assertEqual(row[1], "—")
        self.assertIn("is not in the answer of the Go checksum database", row[4])
        self.assertIn("0 can move now", text)
        self.assertIn("1 not checked", text)
        self.assertFalse(self.patch.exists())

    def test_the_patch_of_yq_changes_its_version_and_its_module_sum_only(self):
        yq = self.add_release("yq", "4.54.4")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`yq`"], ["`4.54.3`", "**`4.54.4`**", "—", "—", "—"])
        self.assertEqual(
            self.patch.read_text(encoding="utf-8"),
            f"""--- a/deploy/sandbox/Dockerfile
+++ b/deploy/sandbox/Dockerfile
@@ -1,7 +1,7 @@
 FROM base
 ARG KUBECTL_VERSION=1.36.7
-ARG YQ_VERSION=4.54.3
-ARG YQ_MODULE_SUM={OLD_MODULE_SUM}
+ARG YQ_VERSION=4.54.4
+ARG YQ_MODULE_SUM={yq["module"]}
 ARG HELM_VERSION=3.22.1
 ARG HELM_MODULE_SUM={OLD_MODULE_SUM}
 RUN install the tools
""",
        )

    def test_a_module_read_that_fails_shows_as_not_checked_and_keeps_the_tool_out_of_the_patch(self):
        for address in module_addresses("yq", "4.54.4"):
            with self.subTest(address=address):
                self.add_release("yq", "4.54.4")
                self.fetch.table[address] = OSError("HTTP Error 404: Not Found")
                code, text = self.run_report()
                self.assertEqual(code, 0)
                self.assertEqual(self.rows(text)["`yq`"], ["`4.54.3`", "—", "—", "—", "4.54.4: OSError: HTTP Error 404: Not Found"])
                self.assertFalse(self.patch.exists())

    def test_a_module_sum_that_the_database_does_not_have_shows_as_not_checked_and_keeps_the_tool_out_of_the_patch(self):
        self.add_release("yq", "4.54.4", wrong_sum_for="module")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        row = self.rows(text)["`yq`"]
        self.assertEqual(row[:4], ["`4.54.3`", "—", "—", "—"])
        self.assertIn("is not in the answer of the Go checksum database", row[4])
        self.assertIn("1 not checked", text)
        self.assertFalse(self.patch.exists())

    def test_a_value_of_another_form_shows_as_not_checked_and_goes_into_no_file(self):
        self.add_release("gh", "2.106.1")
        bad_module = {"module": "A" * 64}
        with mock.patch.object(report, "verified_sums", return_value=bad_module):
            code, text = self.run_report()
        self.assertEqual(code, 0)
        row = self.rows(text)["`gh`"]
        self.assertEqual(row[1], "—")
        self.assertIn("is no module sum", row[4])
        self.assertFalse(self.patch.exists())

    def test_gh_module_sum_mismatch_keeps_gh_out_of_patch(self):
        self.add_release("gh", "2.106.1", wrong_sum_for="module")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        row = self.rows(text)["`gh`"]
        self.assertEqual(row[:4], ["`2.106.0`", "—", "—", "—"])
        self.assertIn("is not in the answer of the Go checksum database", row[4])
        self.assertFalse(self.patch.exists())

    def test_a_missing_or_bad_release_list_shows_as_not_checked_and_does_not_fail_the_run(self):
        (self.releases / "helm.json").unlink()
        # What `gh api` prints when a call fails.
        (self.releases / "tofu.json").write_text('{\n  "message": "Server Error"\n}\n', encoding="utf-8")
        # A list that does not reach the release of the pin.
        self.write_releases("gh", release("v2.200.0"))
        yq = self.add_release("yq", "4.54.4")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        rows = self.rows(text)
        self.assertEqual(rows["`helm`"][:4], ["`3.22.1`", "—", "—", "—"])
        self.assertTrue(rows["`helm`"][4].startswith("releases: FileNotFoundError"), rows["`helm`"][4])
        self.assertEqual(rows["`tofu`"][4], "releases: ValueError: the file holds no list of releases")
        self.assertEqual(rows["`gh`"][4], "releases: ValueError: the release list does not hold the pin 2.106.0")
        self.assertIn("3 not checked", text)
        # The tool with a good list still moves.
        self.assertEqual(rows["`yq`"], ["`4.54.3`", "**`4.54.4`**", "—", "—", "—"])
        self.assertIn(f"+ARG YQ_MODULE_SUM={yq['module']}\n", self.patch.read_text(encoding="utf-8"))

    def test_the_patch_moves_the_sum_of_a_license_text_that_changed(self):
        gh = self.add_release("gh", "2.106.1")
        _, text = self.run_report()
        self.assertEqual(self.rows(text)["`gh`"], ["`2.106.0`", "**`2.106.1`**", "—", "—", "—"])
        patch = self.patch.read_text(encoding="utf-8")
        self.assertIn(f"-ARG GH_LICENSE_SHA256={'4' * 64}\n+ARG GH_LICENSE_SHA256={gh['license']}\n", patch)

    def test_the_patch_keeps_the_sum_of_a_license_text_that_did_not_change(self):
        gh = self.add_release("gh", "2.106.1")
        text = DOCKER_TEXT.replace("4" * 64, gh["license"])
        self.assertNotEqual(text, DOCKER_TEXT)
        (self.root / DOCKER).write_text(text, encoding="utf-8")
        self.run_report()
        patch = self.patch.read_text(encoding="utf-8")
        self.assertIn("+ARG GH_VERSION=2.106.1\n", patch)
        self.assertNotIn("GH_LICENSE_SHA256", patch)

    def test_a_license_text_that_cannot_be_read_keeps_the_tool_out_of_the_patch(self):
        self.add_release("gh", "2.106.1")
        self.fetch.table[license_address("gh", "2.106.1")] = OSError("no such tag")
        _, text = self.run_report()
        row = self.rows(text)["`gh`"]
        self.assertEqual(row[:2], ["`2.106.0`", "—"])
        self.assertEqual(row[4], "2.106.1: OSError: no such tag")
        self.assertFalse(self.patch.exists())

    def test_a_missing_license_arg_line_ends_the_run_with_the_reason(self):
        (self.root / DOCKER).write_text(DOCKER_TEXT.replace(f"ARG GH_LICENSE_SHA256={'4' * 64}\n", ""), encoding="utf-8")
        code, out = self.run_report()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("deploy/docker/Dockerfile has 0 lines `ARG GH_LICENSE_SHA256=<value>`", self.stderr)

    def test_a_long_fault_text_is_cut(self):
        self.add_release("gh", "2.106.1")
        self.fetch.table[module_addresses("gh", "2.106.1")[0]] = OSError("x" * 5000)
        _, text = self.run_report()
        self.assertEqual(len(self.rows(text)["`gh`"][4]), report.FAULT_CHARS)

    def test_a_dockerfile_that_the_script_cannot_read_ends_the_run_with_the_reason(self):
        (self.root / DOCKER).unlink()
        code, text = self.run_report()
        self.assertEqual((code, text), (1, ""))
        self.assertIn("tool pin report: cannot read the pins:", self.stderr)
        self.assertIn("Dockerfile", self.stderr)
        self.assertFalse(self.patch.exists())

    def test_a_missing_or_double_arg_line_ends_the_run_with_the_reason(self):
        without = SANDBOX_TEXT.replace(f"ARG HELM_MODULE_SUM={OLD_MODULE_SUM}\n", "")
        double = SANDBOX_TEXT + "ARG YQ_VERSION=4.54.3\n"
        # An ARG line with no value, as a later build stage has it, is not the pin.
        no_value = SANDBOX_TEXT.replace("ARG OPENTOFU_VERSION=1.13.11\n", "ARG OPENTOFU_VERSION\n")
        for text, reason in (
            (without, "deploy/sandbox/Dockerfile has 0 lines `ARG HELM_MODULE_SUM=<value>`"),
            (double, "deploy/sandbox/Dockerfile has 2 lines `ARG YQ_VERSION=<value>`"),
            (no_value, "deploy/sandbox/Dockerfile has 0 lines `ARG OPENTOFU_VERSION=<value>`"),
        ):
            (self.root / SANDBOX).write_text(text, encoding="utf-8")
            code, out = self.run_report()
            self.assertEqual((code, out), (1, ""), reason)
            self.assertIn(reason, self.stderr)

    def test_a_newer_release_of_a_tool_by_hand_is_in_the_table_and_never_in_the_patch(self):
        # node: a newer second number is on its line. kubectl: a newer patch, and a newer minor beside it.
        self.write_releases("node", release("v27.0.0"), release("v26.16.0"), release("v26.15.1"), release("v26.15.0"))
        self.write_releases("kubectl", release("v1.37.4"), release("v1.36.8"), release("v1.36.7"), release("v1.35.12"))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            code, text = self.run_report("--github-output", str(output))
            self.assertEqual(output.read_text(encoding="utf-8"), "has_patch=false\n")
        self.assertEqual(code, 0)
        rows = self.rows(text)
        self.assertEqual(rows["`node`"], ["`26.15.0`", "`26.16.0` by hand", "—", "`27.0.0`", "—"])
        self.assertEqual(rows["`kubectl`"], ["`1.36.7`", "`1.36.8` by hand", "—", "`1.37.4`", "—"])
        self.assertIn("0 can move now, 2 to bump by hand, 0 with a release in the cooldown, 2 with a newer line", text)
        self.assertIn("In the patch: none. The run wrote no patch file.", text)
        self.assertFalse(self.patch.exists())
        # The report downloads nothing for such a tool.
        self.assertEqual(self.tool_fetches(), [])
        self.assertEqual((self.root / SANDBOX).read_text(encoding="utf-8"), SANDBOX_TEXT)
        self.assertEqual((self.root / DOCKER).read_text(encoding="utf-8"), DOCKER_TEXT)

    def test_a_newer_release_of_npm_and_of_uv_is_in_the_table_and_never_in_the_patch(self):
        # npm: a newer second number is on its line. uv: a newer patch, and a newer minor beside it.
        self.write_releases("npm", release("v12.0.0"), release("v11.22.0"), release("v11.21.4"), release("v11.21.3"))
        # The tags of uv are the version alone: a tag with `v` in its list does not count.
        self.write_releases("uv", release("v0.15.0"), release("0.14.0"), release("v0.13.17"), release("0.13.16"), release("0.13.13"))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            code, text = self.run_report("--github-output", str(output))
            self.assertEqual(output.read_text(encoding="utf-8"), "has_patch=false\n")
        self.assertEqual(code, 0)
        rows = self.rows(text)
        self.assertEqual(rows["`npm`"], ["`11.21.3`", "`11.22.0` by hand", "—", "`12.0.0`", "—"])
        self.assertEqual(rows["`uv`"], ["`0.13.13`", "`0.13.16` by hand", "—", "`0.14.0`", "—"])
        self.assertIn("0 can move now, 2 to bump by hand, 0 with a release in the cooldown, 2 with a newer line, 0 not checked", text)
        self.assertIn("In the patch: none. The run wrote no patch file.", text)
        self.assertFalse(self.patch.exists())
        self.assertEqual(self.tool_fetches(), [])
        self.assertEqual((self.root / DOCKER).read_text(encoding="utf-8"), DOCKER_TEXT)
        # A list of uv with `v` tags only does not hold the release of the pin.
        self.write_releases("uv", release("v0.13.16"), release("v0.13.13"))
        _, text = self.run_report()
        self.assertEqual(self.rows(text)["`uv`"], ["`0.13.13`", "—", "—", "—", "releases: ValueError: the release list does not hold the pin 0.13.13"])

    def test_a_tool_by_hand_stays_out_of_the_patch_of_the_other_tools_with_the_cooldown_off_too(self):
        self.add_release("helm", "3.22.2")
        self.write_releases("node", release("v26.15.1", before_now(hours=1)), release("v26.15.0"))
        self.write_releases("kubectl", release("v1.36.8"), release("v1.36.7"))
        for argv, node in (((), "—"), (("--skip-cooldown",), "`26.15.1` by hand")):
            with self.subTest(argv=argv):
                code, text = self.run_report(*argv)
                self.assertEqual(code, 0)
                rows = self.rows(text)
                # A young release keeps its mark; with the cooldown off it also shows as a bump by hand.
                self.assertEqual(rows["`node`"], ["`26.15.0`", node, "`26.15.1` until 2026-12-14", "—", "—"])
                self.assertEqual(rows["`kubectl`"], ["`1.36.7`", "`1.36.8` by hand", "—", "—", "—"])
                self.assertIn("In the patch: `helm`.", text)
                patch = self.patch.read_text(encoding="utf-8")
                self.assertIn("+ARG HELM_VERSION=3.22.2\n", patch)
                self.assertNotIn("+ARG KUBECTL", patch)
                self.assertNotIn("-ARG KUBECTL", patch)
                self.assertNotIn(DOCKER, patch)

    def test_a_missing_release_list_of_a_tool_by_hand_shows_as_not_checked(self):
        (self.releases / "kubectl.json").unlink()
        self.write_releases("node", release("v27.0.0"))
        code, text = self.run_report()
        self.assertEqual(code, 0)
        rows = self.rows(text)
        self.assertTrue(rows["`kubectl`"][4].startswith("releases: FileNotFoundError"), rows["`kubectl`"][4])
        self.assertEqual(rows["`node`"][4], "releases: ValueError: the release list does not hold the pin 26.15.0")

    def test_a_newer_version_of_gcloud_shows_by_hand_at_once_and_is_never_in_the_patch(self):
        # The index has no publish time, so no cooldown holds the version. The line of the pin
        # holds no number: a newer first number is on that line, and is not a newer line.
        self.write_apt_index("594.0.1", "595.0.0", "595.0.1", "596.0.0")
        for argv in ((), ("--skip-cooldown",)):
            with self.subTest(argv=argv):
                with tempfile.TemporaryDirectory() as tmp:
                    output = Path(tmp) / "output.txt"
                    code, text = self.run_report("--github-output", str(output), *argv)
                    self.assertEqual(output.read_text(encoding="utf-8"), "has_patch=false\n")
                self.assertEqual(code, 0)
                self.assertEqual(self.rows(text)["`gcloud`"], ["`595.0.0`", "`596.0.0` by hand", "—", "—", "—"])
                self.assertIn(
                    "10 pins of the image Dockerfiles and of the go.mod files: 0 can move now, 1 to bump by hand, "
                    "0 with a release in the cooldown, 0 with a newer line, 0 not checked.",
                    text,
                )
                self.assertIn(
                    "a person bumps it. The cooldown does not apply to `gcloud`: its list has no publish time. The steps are in",
                    text,
                )
                self.assertIn("In the patch: none. The run wrote no patch file.", text)
                self.assertFalse(self.patch.exists())
                # The report downloads nothing for gcloud.
                self.assertEqual(self.tool_fetches(), [])
        # Beside a tool of the patch that moves, the patch and the downloads are of that tool alone.
        self.add_release("helm", "3.22.2")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertIn("In the patch: `helm`.", text)
        self.assertIn("1 can move now, 1 to bump by hand, ", text)
        patch = self.patch.read_text(encoding="utf-8")
        self.assertNotIn("GCLOUD", patch)
        self.assertNotIn(DOCKER, patch)
        self.assertEqual(sorted(self.tool_fetches()), sorted(module_addresses("helm", "3.22.2")))
        self.assertEqual((self.root / DOCKER).read_text(encoding="utf-8"), DOCKER_TEXT)

    def test_a_missing_apt_index_or_an_error_page_shows_gcloud_as_not_checked_and_does_not_fail_the_run(self):
        helm = self.add_release("helm", "3.22.2")
        self.write_releases("node", release("v26.16.0"), release("v26.15.0"))
        before = self.rows(self.run_report()[1])
        self.assertEqual(before.pop("`gcloud`"), ["`595.0.0`", "—", "—", "—", "—"])
        index = self.releases / "gcloud.packages"
        no_pin = "releases: ValueError: the release list does not hold the pin 595.0.0"
        # An error page in place of the index, an index that does not reach the version of the
        # pin, and no file: the step of the workflow removes the file of a failed read.
        for content, reason in (
            ("<html><body>503 Service Unavailable</body></html>\n", no_pin),
            (apt_index("596.0.0"), no_pin),
            (None, "releases: FileNotFoundError: "),
        ):
            with self.subTest(content=content):
                if content is None:
                    index.unlink()
                    # A list in the form of the other tools is not the list of gcloud.
                    self.write_releases("gcloud", release("v596.0.0"), release("v595.0.0"))
                else:
                    index.write_text(content, encoding="utf-8")
                code, text = self.run_report()
                self.assertEqual((code, self.stderr), (0, ""))
                rows = self.rows(text)
                gcloud = rows.pop("`gcloud`")
                self.assertEqual(gcloud[:4], ["`595.0.0`", "—", "—", "—"])
                self.assertTrue(gcloud[4].startswith(reason), gcloud[4])
                self.assertIn("1 can move now, 1 to bump by hand, 0 with a release in the cooldown, 0 with a newer line, 1 not checked.", text)
                # Each other row is as it was with a good index, and helm still moves.
                self.assertEqual(rows, before)
                self.assertEqual(rows["`helm`"], ["`3.22.1`", "**`3.22.2`**", "—", "—", "—"])
                self.assertEqual(rows["`node`"], ["`26.15.0`", "`26.16.0` by hand", "—", "—", "—"])
                self.assertIn(f"+ARG HELM_MODULE_SUM={helm['module']}\n", self.patch.read_text(encoding="utf-8"))

    def test_a_missing_version_line_of_a_tool_by_hand_ends_the_run_and_its_sha256_lines_are_not_read(self):
        # The sha256 lines of such a tool are not the script's: without them the report is the same.
        (self.root / DOCKER).write_text(re.sub(r"ARG NODE_SHA256_\w+=\w+\n", "", DOCKER_TEXT), encoding="utf-8")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`node`"], ["`26.15.0`", "—", "—", "—", "—"])
        (self.root / SANDBOX).write_text(SANDBOX_TEXT.replace("ARG KUBECTL_VERSION=1.36.7\n", ""), encoding="utf-8")
        code, out = self.run_report()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("deploy/sandbox/Dockerfile has 0 lines `ARG KUBECTL_VERSION=<value>`", self.stderr)

    def test_a_missing_version_line_of_npm_or_of_uv_ends_the_run_and_the_sha256_lines_of_uv_are_not_read(self):
        (self.root / DOCKER).write_text(re.sub(r"ARG UV_SHA256_\w+=\w+\n", "", DOCKER_TEXT), encoding="utf-8")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`uv`"], ["`0.13.13`", "—", "—", "—", "—"])
        for line, reason in (
            ("ARG NPM_VERSION=11.21.3\n", "deploy/docker/Dockerfile has 0 lines `ARG NPM_VERSION=<value>`"),
            ("ARG UV_VERSION=0.13.13\n", "deploy/docker/Dockerfile has 0 lines `ARG UV_VERSION=<value>`"),
        ):
            (self.root / DOCKER).write_text(DOCKER_TEXT.replace(line, ""), encoding="utf-8")
            code, out = self.run_report()
            self.assertEqual((code, out), (1, ""), reason)
            self.assertIn(reason, self.stderr)

    def test_a_pin_that_is_no_version_shows_as_not_checked(self):
        (self.root / DOCKER).write_text(DOCKER_TEXT.replace("GH_VERSION=2.106.0", "GH_VERSION=v2.106.0"), encoding="utf-8")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(
            self.rows(text)["`gh`"],
            ["`v2.106.0`", "—", "—", "—", "releases: ValueError: the pin 'v2.106.0' is no version"],
        )


class GoRowTest(ReportCase):
    """The row of Go: the `toolchain` lines and the pin text of the Go builder image."""

    def changed_lines(self):
        """The lines that the patch file removes and adds, by file, without the file headers."""
        changes, path = {}, None
        for line in self.patch.read_text(encoding="utf-8").splitlines():
            if line.startswith("+++ b/"):
                path = line.removeprefix("+++ b/")
                changes[path] = []
            elif line.startswith(("+", "-")) and not line.startswith("--- a/"):
                changes[path].append(line)
        return changes

    def test_the_release_history_gives_each_release_with_the_end_of_its_day(self):
        page = go_page(("1.27.0", "2026-08-19"), ("1.27.4", "2026-11-10"), ("1.27.5", "2026-12-08")).decode("utf-8")
        self.assertEqual(
            [(r["version"], r["key"], r["published_at"]) for r in report.load_go_releases(page)],
            [
                ("1.27.0", (1, 27, 0), "2026-08-20T00:00:00Z"),
                ("1.27.4", (1, 27, 4), "2026-11-11T00:00:00Z"),
                ("1.27.5", (1, 27, 5), "2026-12-09T00:00:00Z"),
            ],
        )
        # A name with another name behind it, a day of another form and a page with no release give no release.
        for text in ('<p id="go1.27.5">\ngo1.27.6\n(released 2026-12-08)', '<p id="go1.27.5">\ngo1.27.5\n(released December 8)', "<html></html>"):
            self.assertEqual(report.load_go_releases(text), [], text)

    def test_a_newer_patch_of_go_moves_each_toolchain_line_and_the_pin_text_in_each_file(self):
        new_pin_text = self.add_go_release("1.27.5", "2026-11-20")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            code, text = self.run_report("--github-output", str(output))
            self.assertEqual(output.read_text(encoding="utf-8"), "has_patch=true\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`go`"], ["`1.27.4`", "**`1.27.5`**", "—", "—", "—"])
        self.assertIn("1 can move now, 0 to bump by hand, 0 with a release in the cooldown, 0 with a newer line, 0 not checked.", text)
        self.assertIn("In the patch: `go`.", text)
        self.assertIn("The patch moves no `*_MIN_GO_VERSION` line and no `_GO_FLOOR` constant: a person raises a floor.", text)
        self.assertEqual(new_pin_text, f"1.27.5-alpine@{GO_NEW_DIGEST}")
        # The whole bump and no other line: one line in each go.mod, one line in each file with the pin text.
        self.assertEqual(
            self.changed_lines(),
            {
                **{path: ["-toolchain go1.27.4", "+toolchain go1.27.5"] for path in GO_MODS},
                GO_INVENTORY: [f'-      "tag": "{GO_OLD_PIN_TEXT}",', f'+      "tag": "{new_pin_text}",'],
                GO_BUILDER_DOCKERFILE: [f"-ARG GOLANG_VERSION={GO_OLD_PIN_TEXT}", f"+ARG GOLANG_VERSION={new_pin_text}"],
                GO_IMAGES_PAGE: [f"-| `golang` | `{GO_OLD_PIN_TEXT}` |", f"+| `golang` | `{new_pin_text}` |"],
            },
        )
        # The tag page of the new tag, then the manifest of its digest on the mirror.
        self.assertEqual(
            self.tool_fetches(),
            [report.GO_TAG_URL.format(tag="1.27.5-alpine"), report.GO_MIRROR_URL.format(digest=GO_NEW_DIGEST)],
        )
        # The report changes no file of the tree.
        for path, old in go_files().items():
            self.assertEqual((self.root / path).read_text(encoding="utf-8"), old, path)

    def test_the_cooldown_of_a_go_patch_counts_from_the_end_of_the_day_of_its_release(self):
        # NOW is 2026-12-07 at 12:00. A release of 2026-11-30 leaves the cooldown at the start
        # of 2026-12-08: seven days after the end of its day. A release of 2026-11-29 has left it.
        self.add_go_release("1.27.5", "2026-11-30")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`go`"], ["`1.27.4`", "—", "`1.27.5` until 2026-12-08", "—", "—"])
        self.assertFalse(self.patch.exists())
        # A release in the cooldown is not looked up at the registry.
        self.assertEqual(self.tool_fetches(), [])
        self.add_go_release("1.27.5", "2026-11-29")
        code, text = self.run_report()
        self.assertEqual(self.rows(text)["`go`"], ["`1.27.4`", "**`1.27.5`**", "—", "—", "—"])

    def test_with_the_cooldown_off_a_young_go_patch_moves_and_keeps_its_mark(self):
        self.add_go_release("1.27.5", "2026-12-05")
        code, text = self.run_report("--skip-cooldown")
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`go`"], ["`1.27.4`", "**`1.27.5`**", "`1.27.5` until 2026-12-13", "—", "—"])
        self.assertEqual(sorted(self.changed_lines()), sorted([*GO_MODS, *GO_PIN_FILES]))

    def test_the_bump_keeps_the_suffix_of_the_builder_tag(self):
        # The tag of the tree has another suffix than `-alpine`, a suffix of two parts, or no
        # suffix: the script reads the tag of the new Go with that suffix (with none, the tag
        # is the Go itself), and the new pin text keeps it.
        self.write_go_page((GO_PIN, GO_OLD_DAY), ("1.27.5", "2026-11-20"))
        mirror_url = report.GO_MIRROR_URL.format(digest=GO_NEW_DIGEST)
        self.fetch.table[mirror_url] = GO_MANIFEST
        for suffix in ("-alpine3.21", "-bookworm-slim", ""):
            with self.subTest(suffix):
                old_pin_text = f"{GO_PIN}{suffix}@{GO_OLD_DIGEST}"
                for path, text in go_files(pin_text=old_pin_text).items():
                    (self.root / path).write_text(text, encoding="utf-8")
                tag_url = report.GO_TAG_URL.format(tag=f"1.27.5{suffix}")
                self.fetch.table[tag_url] = json.dumps({"name": f"1.27.5{suffix}", "digest": GO_NEW_DIGEST}).encode("utf-8")
                self.fetch.calls.clear()
                code, text = self.run_report()
                self.assertEqual(code, 0)
                self.assertEqual(self.rows(text)["`go`"], ["`1.27.4`", "**`1.27.5`**", "—", "—", "—"])
                self.assertEqual(self.tool_fetches(), [tag_url, mirror_url])
                self.assertEqual(
                    self.changed_lines()[GO_BUILDER_DOCKERFILE],
                    [f"-ARG GOLANG_VERSION={old_pin_text}", f"+ARG GOLANG_VERSION=1.27.5{suffix}@{GO_NEW_DIGEST}"],
                )

    def test_a_newer_line_of_go_is_for_a_person_and_is_never_in_the_patch(self):
        self.write_go_page((GO_PIN, GO_OLD_DAY), ("1.28.0", "2026-11-01"), ("1.28.1", "2026-11-15"))
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(self.rows(text)["`go`"], ["`1.27.4`", "—", "—", "`1.28.1`", "—"])
        self.assertFalse(self.patch.exists())
        self.assertEqual(self.tool_fetches(), [])

    def test_a_tag_that_is_not_there_or_a_tag_page_of_another_form_shows_go_as_not_checked(self):
        tag_url = report.GO_TAG_URL.format(tag="1.27.5-alpine")
        # Each answer of the tag page, with the reason that the row shows for it.
        answers = {
            "no such tag": (OSError("HTTP Error 404: Not Found"), "OSError: HTTP Error 404: Not Found"),
            "the page of another tag": (
                json.dumps({"name": "1.27.5", "digest": GO_NEW_DIGEST}).encode("utf-8"),
                "ValueError: the tag page of Docker Hub is not the page of the tag 1.27.5-alpine",
            ),
            "no digest": (json.dumps({"name": "1.27.5-alpine"}).encode("utf-8"), "ValueError: the tag page of 1.27.5-alpine names no digest"),
            "a digest that is no text": (
                json.dumps({"name": "1.27.5-alpine", "digest": 5}).encode("utf-8"),
                "ValueError: the tag page of 1.27.5-alpine names no digest",
            ),
            "a digest of another form": (
                json.dumps({"name": "1.27.5-alpine", "digest": "sha256:" + "A" * 64}).encode("utf-8"),
                "ValueError: the tag page of 1.27.5-alpine names no digest",
            ),
            "no JSON object": (b'["1.27.5-alpine"]', "ValueError: the tag page of Docker Hub is not the page of the tag 1.27.5-alpine"),
            "no JSON": (b"<html>busy</html>", "JSONDecodeError: "),
        }
        for name, (answer, reason) in answers.items():
            with self.subTest(name):
                self.add_go_release("1.27.5", "2026-11-20")
                self.fetch.table[tag_url] = answer
                self.fetch.calls.clear()
                code, text = self.run_report()
                self.assertEqual(code, 0)
                row = self.rows(text)["`go`"]
                self.assertEqual(row[:4], ["`1.27.4`", "—", "—", "—"])
                self.assertTrue(row[4].startswith("1.27.5: " + reason), row)
                self.assertFalse(self.patch.exists())
                # The mirror is not asked for a digest that the tag page did not give.
                self.assertEqual(self.tool_fetches(), [tag_url])

    def test_a_mirror_that_does_not_serve_the_manifest_of_the_digest_shows_go_as_not_checked(self):
        mirror_url = report.GO_MIRROR_URL.format(digest=GO_NEW_DIGEST)
        for name, answer in (("no answer", OSError("HTTP Error 429: Too Many Requests")), ("other bytes", GO_MANIFEST + b"\n")):
            with self.subTest(name):
                self.add_go_release("1.27.5", "2026-11-20")
                self.fetch.table[mirror_url] = answer
                code, text = self.run_report()
                self.assertEqual(code, 0)
                row = self.rows(text)["`go`"]
                self.assertEqual(row[:4], ["`1.27.4`", "—", "—", "—"])
                self.assertTrue(row[4].startswith("1.27.5: "), row)
                self.assertIn("0 can move now", text)
                self.assertFalse(self.patch.exists())
        self.assertIn("the mirror does not serve the manifest of", text)

    def test_a_release_history_that_fails_or_does_not_hold_the_pin_shows_go_as_not_checked(self):
        for name, answer in (
            ("no answer", OSError("timed out")),
            ("a page of another form", b"<html>Release History</html>"),
            ("a page without the Go of the pin", go_page(("1.27.5", "2026-11-20"))),
            ("no text", b"\xff\xfe"),
        ):
            with self.subTest(name):
                self.fetch.table[report.GO_RELEASES_URL] = answer
                code, text = self.run_report()
                self.assertEqual(code, 0)
                row = self.rows(text)["`go`"]
                self.assertEqual(row[:4], ["`1.27.4`", "—", "—", "—"])
                self.assertTrue(row[4].startswith("releases: "), row)
                self.assertIn("0 can move now, 0 to bump by hand, 0 with a release in the cooldown, 0 with a newer line, 1 not checked.", text)
                self.assertFalse(self.patch.exists())

    def test_a_tree_whose_go_the_script_cannot_read_shows_go_as_not_checked_and_each_tool_keeps_its_row(self):
        # A newer helm and a newer Go are out. The tools do not depend on the Go of the tree:
        # helm moves in each of these trees, and Go has no pin and no bump.
        helm = self.add_release("helm", "3.22.2")
        self.add_go_release("1.27.5", "2026-11-20")
        trees = {
            "two Gos": ({GO_MODS[1]: go_mod_text("1.27.3")}, "the go.mod files select more than one Go: 1.27.3, 1.27.4"),
            "no toolchain line": ({GO_MODS[0]: "module example.com/m\n\ngo 1.27.0\n"}, f"{GO_MODS[0]} has 0 lines `toolchain go<version>`"),
            "two toolchain lines": ({GO_MODS[0]: go_mod_text() + "toolchain go1.27.4\n"}, f"{GO_MODS[0]} has 2 lines"),
            "a toolchain line with text behind the Go": (
                {GO_MODS[0]: go_mod_text().replace("toolchain go1.27.4\n", "toolchain go1.27.4 // the patch\n")},
                f"{GO_MODS[0]} has 0 lines",
            ),
            "a tag of another Go": (go_files(pin_text=f"1.27.3-alpine@{GO_OLD_DIGEST}", version=GO_PIN), "is not `1.27.4<suffix>@<digest>`"),
            "a tag with no digest": ({GO_INVENTORY: go_files(pin_text="1.27.4-alpine")[GO_INVENTORY]}, "is not `1.27.4<suffix>@<digest>`"),
            "a tag that names a minor": ({GO_INVENTORY: go_files(pin_text=f"1.27-alpine@{GO_OLD_DIGEST}")[GO_INVENTORY]}, "is not `1.27.4<suffix>@<digest>`"),
            # Each file holds the pin text of these two: only the form of the suffix is the fault.
            "a suffix with no letter": (go_files(pin_text=f"1.27.4-..@{GO_OLD_DIGEST}"), "is not `1.27.4<suffix>@<digest>`"),
            "a suffix that starts with a number": (go_files(pin_text=f"1.27.4-3@{GO_OLD_DIGEST}"), "is not `1.27.4<suffix>@<digest>`"),
            "an inventory of another form": ({GO_INVENTORY: "[]\n"}, f"{GO_INVENTORY} is not the inventory of the images"),
            "no entry of the builder image": ({GO_INVENTORY: '{"images": []}\n'}, "is not `1.27.4<suffix>@<digest>`"),
            "a file without the pin text": (
                {GO_BUILDER_DOCKERFILE: "ARG GOLANG_VERSION=1.27-alpine\n"},
                f"{GO_BUILDER_DOCKERFILE} does not hold the pin text of `golang`",
            ),
        }
        for name, (files, message) in trees.items():
            with self.subTest(name):
                for path, text in {**go_files(), **files}.items():
                    (self.root / path).write_text(text, encoding="utf-8")
                self.fetch.calls.clear()
                code, text = self.run_report()
                self.assertEqual(code, 0)
                self.assertEqual(self.stderr, "")
                row = self.rows(text)["`go`"]
                self.assertEqual(row[:4], ["—", "—", "—", "—"])
                self.assertTrue(row[4].startswith("pin: PinFault: "), row)
                # The cell of the fault has a backslash in front of each Markdown mark.
                self.assertIn(message.replace("`", "\\`").replace("_", "\\_"), row[4].replace("&lt;", "<").replace("&gt;", ">"))
                self.assertIn("1 can move now, 0 to bump by hand, 0 with a release in the cooldown, 0 with a newer line, 1 not checked.", text)
                self.assertIn("In the patch: `helm`.", text)
                self.assertEqual(self.changed_lines()[SANDBOX][-1], f"+ARG HELM_MODULE_SUM={helm['module']}")
                self.assertEqual(list(self.changed_lines()), [SANDBOX])
                # Nothing of Go is read from a host: not the release history, not a tag page.
                self.assertEqual(sorted(self.fetch.calls), sorted(module_addresses("helm", "3.22.2")))
        (self.root / GO_MODS[0]).unlink()
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertTrue(self.rows(text)["`go`"][4].startswith("pin: FileNotFoundError: "))

    def test_the_bump_of_go_and_of_a_tool_in_one_dockerfile_is_one_part_of_the_patch(self):
        # The sandbox Dockerfile holds the pin of helm and, in the real tree, the pin text of Go.
        sandbox = SANDBOX_TEXT + f"ARG GOLANG_VERSION={GO_OLD_PIN_TEXT}\n"
        (self.root / SANDBOX).write_text(sandbox, encoding="utf-8")
        helm = self.add_release("helm", "3.22.2")
        new_pin_text = self.add_go_release("1.27.5", "2026-11-20")
        with mock.patch.object(report, "discover_go_pin_files", return_value=(*GO_PIN_FILES, SANDBOX)):
            code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertIn("In the patch: `helm`, `go`.", text)
        patch = self.patch.read_text(encoding="utf-8")
        self.assertEqual(patch.count(f"--- a/{SANDBOX}\n"), 1)
        self.assertEqual(
            self.changed_lines()[SANDBOX],
            [
                "-ARG HELM_VERSION=3.22.1",
                f"-ARG HELM_MODULE_SUM={OLD_MODULE_SUM}",
                "+ARG HELM_VERSION=3.22.2",
                f"+ARG HELM_MODULE_SUM={helm['module']}",
                f"-ARG GOLANG_VERSION={GO_OLD_PIN_TEXT}",
                f"+ARG GOLANG_VERSION={new_pin_text}",
            ],
        )

    def test_the_row_of_go_is_never_in_the_data_for_the_issues(self):
        for name, tag_answer in (("a bump", None), ("not checked", OSError("HTTP Error 404: Not Found"))):
            with self.subTest(name):
                self.add_go_release("1.27.5", "2026-11-20")
                if tag_answer:
                    self.fetch.table[report.GO_TAG_URL.format(tag="1.27.5-alpine")] = tag_answer
                with tempfile.TemporaryDirectory() as tmp:
                    output = Path(tmp) / "issues.txt"
                    code, _ = self.run_report("--issues-output", str(output))
                    data = json.loads(output.read_text(encoding="utf-8").removeprefix(f"{report.ISSUES_OUTPUT}="))
                self.assertEqual(code, 0)
                self.assertEqual(data["tools"], [])
                self.assertEqual(data["not_checked"], [])
        # The sum over the pins is the sum of the tools of TOOLS: the Go of the tree is no part of it.
        self.assertEqual(data["pins_sha256"], report.pins_sha256(report.load_pin_values({SANDBOX: SANDBOX_TEXT, DOCKER: DOCKER_TEXT})))


class IssueDataTest(ReportCase):
    """The step output `issues`: what scripts/tool_pin_issues.py gets for each pin that can move."""

    def issue_data(self, *argv):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            code, text = self.run_report("--issues-output", str(output), *argv)
            self.assertEqual(code, 0)
            name, _, value = output.read_text(encoding="utf-8").partition("=")
        # One line `issues=<JSON>`, with no line end in the JSON.
        self.assertEqual((name, value.count("\n"), value[-1]), ("issues", 1, "\n"))
        return json.loads(value), text

    def test_with_nothing_newer_the_data_holds_no_tool_and_the_sum_of_the_pins(self):
        data, _ = self.issue_data()
        texts = {SANDBOX: SANDBOX_TEXT, DOCKER: DOCKER_TEXT}
        self.assertEqual(
            data,
            {
                "made_at": "2026-12-07T12:00:00Z",
                "skip_cooldown": False,
                "pins_sha256": report.pins_sha256(report.load_pin_values(texts)),
                "not_checked": [],
                "tools": [],
            },
        )
        # The sum is over each ARG line that the report reads: another value of one line gives another sum.
        for old, new in (
            ("KUBECTL_VERSION=1.36.7", "KUBECTL_VERSION=1.36.8"),
            ("GCLOUD_VERSION=595.0.0", "GCLOUD_VERSION=596.0.0"),
            ("4" * 64, "7" * 64),
            (OLD_MODULE_SUM, "h1:" + "C" * 43 + "="),
        ):
            moved = {path: text.replace(old, new) for path, text in texts.items()}
            self.assertNotEqual(report.pins_sha256(report.load_pin_values(moved)), data["pins_sha256"], old)

    def test_a_pin_that_moves_has_each_arg_line_with_its_old_and_new_value_and_the_release(self):
        helm = self.add_release("helm", "3.22.2", published="2026-11-20T23:59:59Z")
        gh = self.add_release("gh", "2.106.1", published="2026-11-21T00:00:00Z")
        data, _ = self.issue_data()
        self.assertEqual(
            data["tools"],
            [
                {
                    "tool": "helm",
                    "dockerfile": SANDBOX,
                    "version": "3.22.2",
                    "tag": "v3.22.2",
                    "published": "2026-11-20",
                    "args": [
                        {"name": "HELM_VERSION", "old": "3.22.1", "new": "3.22.2"},
                        {"name": "HELM_MODULE_SUM", "old": OLD_MODULE_SUM, "new": helm["module"]},
                    ],
                    "source": "the release `v3.22.2` of `helm/helm`, published on 2026-11-20. `HELM_MODULE_SUM` is the sum of "
                    "the Go module `helm.sh/helm/v3` at `v3.22.2`: the `h1:` hash of its `go.sum` line, computed from the "
                    "zip file of the Go module proxy and present in the answer of the Go checksum database. `3.22.2` is a "
                    "patch release on the line of the pin.",
                },
                {
                    "tool": "gh",
                    "dockerfile": DOCKER,
                    "version": "2.106.1",
                    "tag": "v2.106.1",
                    "published": "2026-11-21",
                    "args": [
                        {"name": "GH_VERSION", "old": "2.106.0", "new": "2.106.1"},
                        {"name": "GH_MODULE_SUM", "old": OLD_MODULE_SUM, "new": gh["module"]},
                        {"name": "GH_LICENSE_SHA256", "old": "4" * 64, "new": gh["license"]},
                    ],
                    "source": "the release `v2.106.1` of `cli/cli`, published on 2026-11-21. `GH_MODULE_SUM` is the "
                    "sum of the Go module `github.com/cli/cli/v2` at `v2.106.1`: the `h1:` hash of its `go.sum` line, computed "
                    "from the zip file of the Go module proxy and present in the answer of the Go checksum database. "
                    "`GH_LICENSE_SHA256` is the sha256 of the license text of that repository at the tag `v2.106.1`. `2.106.1` "
                    "is a patch release on the line of the pin.",
                },
            ],
        )
        self.assertEqual(data["not_checked"], [])

    def test_the_words_on_a_license_text_are_there_only_when_its_sum_changes(self):
        gh = self.add_release("gh", "2.106.1")
        (self.root / DOCKER).write_text(DOCKER_TEXT.replace("4" * 64, gh["license"]), encoding="utf-8")
        data, _ = self.issue_data()
        (record,) = data["tools"]
        self.assertEqual(record["args"][2], {"name": "GH_LICENSE_SHA256", "old": gh["license"], "new": gh["license"]})
        self.assertNotIn("license", record["source"])

    def test_the_arg_lines_are_in_the_order_of_the_file(self):
        # The line of the license text above the version line, as no Dockerfile of the tree has it today.
        license_line = f"ARG GH_LICENSE_SHA256={'4' * 64}\n"
        text = DOCKER_TEXT.replace(license_line, "").replace("ARG GH_VERSION=", license_line + "ARG GH_VERSION=")
        values = report.load_pin_values({SANDBOX: SANDBOX_TEXT, DOCKER: text})
        self.assertEqual(
            list(values["gh"]),
            ["GH_LICENSE_SHA256", "GH_VERSION", "GH_MODULE_SUM"],
        )
        self.assertEqual(list(values["helm"]), ["HELM_VERSION", "HELM_MODULE_SUM"])
        self.assertEqual(values["node"], {"NODE_VERSION": "26.15.0"})
        self.assertEqual(report.load_pins({SANDBOX: SANDBOX_TEXT, DOCKER: text}), PINS)
        (self.root / DOCKER).write_text(text, encoding="utf-8")
        self.add_release("gh", "2.106.1")
        data, _ = self.issue_data()
        self.assertEqual([arg["name"] for arg in data["tools"][0]["args"]], list(values["gh"]))

    def test_a_tool_of_the_patch_with_a_failed_read_is_named_and_the_text_of_the_fault_stays_out(self):
        self.add_release("helm", "3.22.2", wrong_sum_for="module")
        (self.releases / "gh.json").unlink()
        for name in BY_HAND_TOOLS:
            if name != APT_TOOL:
                (self.releases / f"{name}.json").unlink()
        # gcloud: first a newer version that a person can bump to, then a failed read.
        self.write_apt_index("595.0.0", "596.0.0")
        yq = self.add_release("yq", "4.54.4")
        data, text = self.issue_data()
        self.assertIn("6 not checked", text)
        self.assertEqual(self.rows(text)["`gcloud`"][1], "`596.0.0` by hand")
        # A tool by hand is never in the data, also with a failed read.
        self.assertEqual(data["not_checked"], ["helm", "gh"])
        self.assertEqual([record["tool"] for record in data["tools"]], ["yq"])
        self.assertEqual(data["tools"][0]["args"][1]["new"], yq["module"])
        self.assertIn("FileNotFoundError", text)
        self.assertNotIn("FileNotFoundError", json.dumps(data))
        self.assertNotIn("gcloud", json.dumps(data).lower())
        (self.releases / "gcloud.packages").unlink()
        again, text = self.issue_data()
        self.assertTrue(self.rows(text)["`gcloud`"][4].startswith("releases: FileNotFoundError"), text)
        self.assertEqual(again, data)

    def test_a_newer_release_of_a_tool_by_hand_is_never_in_the_data(self):
        self.write_releases("node", release("v26.16.0"), release("v26.15.0"))
        self.write_releases("npm", release("v11.22.0"), release("v11.21.3"))
        self.write_releases("uv", release("0.13.16"), release("0.13.13"))
        self.write_releases("kubectl", release("v1.36.8"), release("v1.36.7"))
        self.write_apt_index("595.0.0", "596.0.0")
        data, text = self.issue_data()
        self.assertIn("0 can move now, 5 to bump by hand, ", text)
        self.assertEqual((data["tools"], data["not_checked"]), ([], []))

    def test_the_data_says_that_the_cooldown_was_off(self):
        self.add_release("helm", "3.22.2", published=before_now(hours=1))
        self.assertEqual(self.issue_data()[0]["tools"], [])
        data, _ = self.issue_data("--skip-cooldown")
        self.assertIs(data["skip_cooldown"], True)
        self.assertEqual([(record["tool"], record["published"]) for record in data["tools"]], [("helm", "2026-12-07")])

    def test_the_report_and_the_patch_are_the_same_with_and_without_the_data(self):
        self.add_release("helm", "3.22.2")
        self.add_release("gh", "2.106.1")
        _, without = self.run_report()
        patch = self.patch.read_text(encoding="utf-8")
        self.patch.unlink()
        _, with_data = self.issue_data()
        self.assertEqual(with_data, without)
        self.assertEqual(self.patch.read_text(encoding="utf-8"), patch)


class RealTreeTest(unittest.TestCase):
    """The table of the script against the files of the tree."""

    def setUp(self):
        self.texts = {
            path: (REPO_ROOT / path).read_text(encoding="utf-8") for path in {t["dockerfile"] for t in report.TOOLS}
        }

    def tracked(self, *command):
        """The paths that a git command over the tracked files of the tree prints."""
        done = subprocess.run(["git", "-C", str(REPO_ROOT), *command], check=True, capture_output=True, text=True)
        return sorted(done.stdout.splitlines())

    def test_the_lists_of_go_files_of_the_script_are_the_go_files_of_the_tree(self):
        # Structural discovery must agree with git's view of every tracked go.mod and
        # every tracked file holding the Go builder pin text in the real tree.
        go_mod_files = report.discover_go_mod_files(REPO_ROOT)
        go_pin_files = report.discover_go_pin_files(REPO_ROOT)
        self.assertEqual(list(go_mod_files), self.tracked("ls-files", "--", GO_MOD_PATHSPEC))
        texts = {path: (REPO_ROOT / path).read_text(encoding="utf-8") for path in (*go_mod_files, *go_pin_files)}
        pin = report.load_go_pin(texts)
        pin_text = report.GO_PIN_TEXT.format(**pin)
        self.assertEqual(list(go_pin_files), self.tracked("grep", "-l", "-F", "-e", pin_text))
        # The addresses of the script are of the repository of that entry of the inventory.
        entry = next(e for e in json.loads(texts[report.GO_INVENTORY])["images"] if e["name"] == report.GO_BUILDER_IMAGE)
        self.assertEqual(entry["repository"], "docker.io/library/golang")
        self.assertIn("/library/golang/tags/", report.GO_TAG_URL)
        self.assertIn("/library/golang/manifests/", report.GO_MIRROR_URL)

    def test_a_bump_of_go_in_the_real_tree_changes_one_line_of_each_file_of_the_two_lists(self):
        go_mod_files = report.discover_go_mod_files(REPO_ROOT)
        go_pin_files = report.discover_go_pin_files(REPO_ROOT)
        paths = (*go_mod_files, *go_pin_files)
        texts = {path: (REPO_ROOT / path).read_text(encoding="utf-8") for path in paths}
        pin = report.load_go_pin(texts)
        numbers = pin["version"].split(".")
        newer = ".".join([*numbers[:-1], str(int(numbers[-1]) + 1)])
        tag = newer + pin["suffix"]
        fetch = FakeFetch(
            {
                report.GO_RELEASES_URL: go_page((pin["version"], GO_OLD_DAY), (newer, "2026-11-20")),
                report.GO_TAG_URL.format(tag=tag): json.dumps({"name": tag, "digest": GO_NEW_DIGEST}).encode("utf-8"),
                report.GO_MIRROR_URL.format(digest=GO_NEW_DIGEST): GO_MANIFEST,
            }
        )
        row = report.assess_go(pin, NOW, False, fetch)
        self.assertEqual(row["not_checked"], [])
        patch = report.patch_text(texts, [row])
        removed = [line for line in patch.splitlines() if line.startswith("-") and not line.startswith("--- a/")]
        added = [line for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++ b/")]
        self.assertEqual(len(removed), len(paths))
        self.assertEqual(len(added), len(paths))
        self.assertEqual(sorted(line.removeprefix("+++ b/") for line in patch.splitlines() if line.startswith("+++ b/")), sorted(paths))
        self.assertEqual(sum(line == f"+toolchain go{newer}" for line in added), len(go_mod_files))
        self.assertEqual(sum(f"{tag}@{GO_NEW_DIGEST}" in line for line in added), len(go_pin_files))
        # The floors stay: no line of the patch names a floor.
        self.assertNotIn("_MIN_GO_VERSION", "".join(removed + added))

    def test_the_report_has_the_four_tools_of_the_patch_and_the_five_by_hand(self):
        self.assertEqual(
            [t["name"] for t in report.TOOLS], ["helm", "yq", "tofu", "gh", "node", "npm", "uv", "gcloud", "kubectl"]
        )
        self.assertEqual(tuple(t["name"] for t in report.TOOLS if not report.in_patch(t)), BY_HAND_TOOLS)
        self.assertEqual(report.ARCHES, ("amd64", "arm64"))
        # A tool by hand has no key of a download: nothing of the script can put it into the patch.
        # gcloud has the name of its apt package where the other four have a repository.
        keys = {
            "node": ["arg", "dockerfile", "line", "name", "repo"],
            "npm": ["arg", "dockerfile", "line", "name", "repo"],
            "uv": ["arg", "dockerfile", "name", "repo", "tag_prefix"],
            "gcloud": ["apt_package", "arg", "dockerfile", "line", "name"],
            "kubectl": ["arg", "dockerfile", "name", "repo"],
        }
        self.assertEqual(tuple(keys), BY_HAND_TOOLS)
        for name in BY_HAND_TOOLS:
            self.assertEqual(sorted(tool(name)), keys[name], name)
            self.assertEqual(report.arg_names(tool(name)), (f"{tool(name)['arg']}_VERSION", []))
        # node and npm move on their major and gcloud on a line of no number; uv and kubectl,
        # as the tools of the patch, on each number but the last.
        self.assertEqual(
            [(t["name"], t.get(report.LINE_KEY)) for t in report.TOOLS if report.LINE_KEY in t],
            [("node", 1), ("npm", 1), ("gcloud", 0)],
        )
        # The tags of uv are the version alone; each other tool with a release list of GitHub
        # has the prefix of the script. gcloud has no tag: its list is the apt index.
        self.assertEqual((report.TAG_PREFIX_KEY, report.TAG_PREFIX), ("tag_prefix", "v"))
        self.assertEqual([(t["name"], t[report.TAG_PREFIX_KEY]) for t in report.TOOLS if report.TAG_PREFIX_KEY in t], [("uv", "")])
        self.assertEqual([t["name"] for t in report.TOOLS if t.get(report.TAG_PREFIX_KEY, report.TAG_PREFIX) != "v"], list(BARE_TAG_TOOLS))
        # Each tool has one release list: of a repository of GitHub, or of an apt package.
        self.assertEqual([t["name"] for t in report.TOOLS if report.APT_PACKAGE_KEY in t], [APT_TOOL])
        for t in report.TOOLS:
            self.assertNotEqual("repo" in t, report.APT_PACKAGE_KEY in t, t["name"])

    def test_the_list_of_gcloud_is_of_the_package_the_revision_and_the_apt_source_of_the_install_line(self):
        gcloud = tool("gcloud")
        self.assertEqual((gcloud["dockerfile"], gcloud["apt_package"], gcloud["line"]), (DOCKER, "google-cloud-cli", 0))
        self.assertNotIn("repo", gcloud)
        text = self.texts[DOCKER]
        self.assertEqual(len(re.findall(r"(?m)^ARG GCLOUD_VERSION=\d+\.\d+\.\d+$", text)), 1)
        # One install line names the package, at the version of the pin and one revision: the
        # revision of the versions that the script compares.
        self.assertIn('      "google-cloud-cli=${GCLOUD_VERSION}-0" \\\n', text)
        self.assertEqual(text.count('"google-cloud-cli='), 1)
        self.assertEqual(f'"{gcloud["apt_package"]}=${{GCLOUD_VERSION}}{report.APT_REVISION}"', '"google-cloud-cli=${GCLOUD_VERSION}-0"')
        # The apt source of that install: the host, the suite and the component of the index
        # that the workflow reads.
        self.assertIn(f'echo "deb [signed-by=/usr/share/keyrings/cloud.google.asc] {APT_SOURCE}" > /etc/apt/sources.list.d/google-cloud-sdk.list', text)
        self.assertEqual(APT_SOURCE.split(), ["https://packages.cloud.google.com/apt", "cloud-sdk", "main"])

    def test_the_release_list_of_a_tool_by_hand_is_of_the_repository_of_its_download(self):
        # The Dockerfile reads node from nodejs.org and kubectl from dl.k8s.io; the release
        # list is of the GitHub repository that publishes the same versions.
        self.assertEqual((tool("node")["dockerfile"], tool("node")["repo"]), (DOCKER, "nodejs/node"))
        self.assertEqual((tool("kubectl")["dockerfile"], tool("kubectl")["repo"]), (SANDBOX, "kubernetes/kubernetes"))
        self.assertIn('"https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${node_arch}.tar.xz"', self.texts[DOCKER])
        self.assertIn('"https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/${ARCH}/kubectl"', self.texts[SANDBOX])

    def test_the_release_list_of_npm_and_of_uv_is_of_the_repository_of_its_source(self):
        text = self.texts[DOCKER]
        # One version line each. The two sha256 lines of uv are beside its version line, and the script does not read them.
        values = report.load_pin_values(self.texts)
        for name, arg in (("npm", "NPM_VERSION"), ("uv", "UV_VERSION")):
            (pin,) = re.findall(rf"(?m)^ARG {arg}=(\d+\.\d+\.\d+)$", text)
            self.assertEqual(values[name], {arg: pin})
        self.assertEqual(len(re.findall(r"(?m)^ARG UV_SHA256_(?:AMD64|ARM64)=[0-9a-f]{64}$", text)), 2)
        # The Dockerfile installs npm from the npm registry by its version; `npm/cli` publishes
        # the same versions as releases with the tag `v` and the version.
        self.assertEqual((tool("npm")["dockerfile"], tool("npm")["repo"]), (DOCKER, "npm/cli"))
        self.assertIn('npm install -g --no-audit --no-fund --fetch-retries=5 "npm@${NPM_VERSION}"', text)
        self.assertNotIn(report.TAG_PREFIX_KEY, tool("npm"))
        # The Dockerfile downloads uv from the release of that repository, and the tag in the
        # address is the version alone.
        self.assertEqual((tool("uv")["dockerfile"], tool("uv")["repo"]), (DOCKER, "astral-sh/uv"))
        self.assertIn(
            '"https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${uv_arch}-unknown-linux-musl.tar.gz"', text
        )
        self.assertNotIn("astral-sh/uv/releases/download/v", text)
        self.assertEqual(tool("uv")[report.TAG_PREFIX_KEY], "")

    def test_each_tool_has_its_arg_lines_in_its_dockerfile(self):
        pins = report.load_pins(self.texts)
        self.assertEqual(sorted(pins), sorted(t["name"] for t in report.TOOLS))
        for name, pin in pins.items():
            self.assertRegex(pin, r"^\d+\.\d+\.\d+$", name)
        for t in report.TOOLS:
            version_arg, sha256_args = report.arg_names(t)
            # One sha256 per arch (for release downloads), the Go module sum (for Go modules), or both.
            self.assertEqual((version_arg, len(sha256_args)), (f"{t['arg']}_VERSION", len(report.sum_keys(t))))
            if t["name"] in BY_HAND_TOOLS:
                self.assertEqual(sha256_args, [], t["name"])
                continue
            expected_count = (len(report.ARCHES) if report.FILE_KEY in t else 0) + (1 if report.MODULE_KEY in t else 0)
            self.assertEqual(len(sha256_args), expected_count, t["name"])
            module_arg = report.MODULE_SUM_ARG.format(arg=t["arg"])
            for arg in sha256_args:
                value = r"h1:[A-Za-z0-9+/]{43}=" if arg == module_arg else r"[0-9a-f]{64}"
                self.assertRegex(self.texts[t["dockerfile"]], rf"(?m)^ARG {arg}={value}$")

    def test_each_download_address_is_the_address_of_the_curl_line(self):
        for t in report.TOOLS:
            version = f"${{{t['arg']}_VERSION}}"
            if report.FILE_KEY not in t or not report.in_patch(t):
                continue
            file_name = t["file"].format(version=version, arch="${ARCH}")
            address = t["url"].format(repo=t["repo"], version=version, file=file_name)
            self.assertIn(f'"{address}"', self.texts[t["dockerfile"]], t["name"])
            self.assertTrue(address.startswith("https://"), t["name"])

    def test_each_module_is_the_module_of_the_go_command_of_the_dockerfile(self):
        for t in report.TOOLS:
            if report.MODULE_KEY not in t:
                continue
            text = self.texts[t["dockerfile"]]
            # The RUN names the module one time and downloads it at the version of the pin.
            self.assertRegex(
                text,
                rf"(?m)^(?:RUN |    ){t['arg']}_MODULE={re.escape(t[report.MODULE_KEY])}(?: && \\|; \\)$",
                t["name"],
            )
            self.assertIn(f'go mod download -json "${{{t["arg"]}_MODULE}}@v${{{t["arg"]}_VERSION}}"', text, t["name"])
            # The module is of the repository whose release list the report reads,
            # or a vanity module path (helm.sh/helm/v3).
            mod = t[report.MODULE_KEY]
            self.assertTrue(
                mod.startswith(f"github.com/{t['repo']}") or mod == "helm.sh/helm/v3",
                t["name"],
            )
        # The script reads the zip file from the proxy that the Go of the build reads by default, over https.
        self.assertTrue(report.GO_MODULE_ZIP_URL.startswith("https://proxy.golang.org/"))
        self.assertTrue(report.GO_SUM_LOOKUP_URL.startswith("https://sum.golang.org/lookup/"))

    def test_each_pin_of_a_license_text_is_the_pin_of_the_curl_line(self):
        self.assertEqual([t["name"] for t in report.TOOLS if report.license_arg(t)], LICENSE_TOOLS)
        for t in report.TOOLS:
            if not report.license_arg(t):
                continue
            text = self.texts[t["dockerfile"]]
            self.assertRegex(text, rf"(?m)^ARG {report.license_arg(t)}=[0-9a-f]{{64}}$")
            address = t["license"]["url"].format(repo=t["repo"], version=f"${{{t['arg']}_VERSION}}")
            self.assertEqual(address, LICENSE_ADDRESSES[t["name"]].format(version=f"${{{t['arg']}_VERSION}}"))
            # The download and the check of its sum are two commands of one line pair.
            self.assertRegex(
                text,
                rf'-o (\S+) "{re.escape(address)}" && \\\n +echo "\$\{{{report.license_arg(t)}\}}  \1" \| sha256sum -c -',
                t["name"],
            )

    def test_no_dockerfile_reads_a_release_binary_of_a_module_tool(self):
        # A module-only tool pins its module and no release binary; a tool with
        # both FILE_KEY and MODULE_KEY pins both its release binary and its module.
        for t in report.TOOLS:
            if report.MODULE_KEY in t and report.FILE_KEY not in t:
                self.assertNotIn(f"github.com/{t['repo']}/releases/download", self.texts[t["dockerfile"]], t["name"])

    def test_the_cooldown_is_the_number_of_dependabot(self):
        updates = yaml.safe_load(DEPENDABOT_FILE.read_text(encoding="utf-8"))["updates"]
        days = [entry["cooldown"]["default-days"] for entry in updates if "cooldown" in entry]
        self.assertTrue(days)
        self.assertEqual(set(days), {report.COOLDOWN_DAYS})

    def test_the_docs_state_the_cooldown_of_the_script(self):
        text = " ".join(TOOL_PIN_DOC.read_text(encoding="utf-8").split())
        self.assertIn(f"The cooldown is {report.COOLDOWN_DAYS} days", text)
        self.assertIn(f"-n {report.PATCH_ARTIFACT}", text)

    def test_the_docs_name_the_tools_by_hand_and_the_dockerfile_of_each(self):
        text = " ".join(TOOL_PIN_DOC.read_text(encoding="utf-8").split())
        for name in BY_HAND_TOOLS:
            t = tool(name)
            self.assertIn(f"(`{t['arg']}_VERSION` in `{t['dockerfile']}`)", text, name)
        self.assertIn(f"the words `{report.BY_HAND}`", text)

    def test_the_docs_say_what_the_row_of_go_reads_and_what_its_bump_holds(self):
        text = " ".join(TOOL_PIN_DOC.read_text(encoding="utf-8").split())
        self.assertIn(f"The report has a row `{report.GO_ROW}` for this bump", text)
        self.assertIn("the cooldown counts from the end of that day", text)
        self.assertIn("the `toolchain` line of each `go.mod`, and the tag with its digest in `images.json`", text)
        self.assertIn("from the tag page of Docker Hub", text)
        self.assertIn(f"No issue is filed for the row `{report.GO_ROW}`, and the patch moves no floor.", text)


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))
        # A bare `on:` key reads as the boolean True (YAML 1.1).
        cls.on = cls.document.get("on") or cls.document.get(True)
        cls.job = cls.document["jobs"]["tools"]
        cls.steps = {step["name"]: step for step in cls.job["steps"]}

    def test_the_job_can_only_read_and_names_no_secret(self):
        self.assertEqual(self.document["permissions"], {})
        self.assertEqual(self.job["permissions"], {"contents": "read"})
        self.assertEqual(self.job["if"], "github.repository == 'gke-labs/kube-agents'")
        self.assertNotIn("secrets.", json.dumps(self.job))
        self.assertNotIn("needs", self.job)

    def test_no_env_of_the_job_or_of_the_workflow_gives_a_value_to_each_step(self):
        # An `env` at one of these levels reaches each step, also the step that runs the script.
        self.assertNotIn("env", self.job)
        self.assertNotIn("env", self.document)
        self.assertNotIn("defaults", self.job)
        self.assertNotIn("defaults", self.document)

    def test_the_steps_are_the_five_of_the_job(self):
        self.assertEqual(
            list(self.steps),
            [
                "Checkout",
                "Read the release lists",
                "Read the apt index of gcloud",
                "Write the tool report to the job summary",
                "Keep the patch file",
            ],
        )
        for step in self.job["steps"]:
            self.assertNotIn("continue-on-error", step)

    def test_only_the_step_that_reads_the_release_lists_gets_the_token(self):
        for name, step in self.steps.items():
            env = step.get("env", {})
            if name == "Read the release lists":
                # The token, and two fixed texts: the GraphQL query and the filter of its answer.
                self.assertEqual(sorted(env), ["GH_TOKEN", "RELEASES_FILTER", "RELEASES_QUERY"])
                self.assertEqual(env["GH_TOKEN"], "${{ github.token }}")
                self.assertNotIn("${{", env["RELEASES_QUERY"] + env["RELEASES_FILTER"])
            else:
                self.assertNotIn("github.token", json.dumps(step), name)
                self.assertNotIn("GH_TOKEN", env, name)
                self.assertNotIn("GITHUB_TOKEN", env, name)

    def test_the_token_goes_to_one_gh_api_read_for_each_tool_and_to_no_script(self):
        step = self.steps["Read the release lists"]
        lines = [line.strip() for line in step["run"].splitlines()]
        # One `gh` command, a read, in the function; one call of the function for each tool of the
        # script with a repository. gcloud has none: its list is no list of GitHub.
        with_repo = [t for t in report.TOOLS if "repo" in t]
        self.assertEqual(
            [line for line in lines if re.search(r"\bgh\b", line) and not line.startswith("read_releases ")],
            ['if ! gh api graphql -f query="$RELEASES_QUERY" -f owner="${2%%/*}" -f name="${2##*/}" \\'],
        )
        # The query reads and changes nothing, and the filter gives the four names that the script reads.
        self.assertTrue(step["env"]["RELEASES_QUERY"].startswith("query("), step["env"]["RELEASES_QUERY"])
        self.assertNotIn("mutation", step["env"]["RELEASES_QUERY"])
        for name in ("tag_name", "draft", "prerelease", "published_at"):
            self.assertIn(f"{name}: .", step["env"]["RELEASES_FILTER"])
        self.assertEqual(
            [line for line in lines if line.startswith("read_releases ")],
            [f"read_releases {t['name']} {t['repo']}" for t in with_repo],
        )
        # The whole text of the step: one more line could send the token to another place,
        # and an `exit` after the `rm` line would make a failed read end the job.
        self.assertEqual(step["run"], READ_STEP_RUN + "".join(f"read_releases {t['name']} {t['repo']}\n" for t in with_repo))
        self.assertEqual(sorted(step), ["env", "name", "run"])

    def test_the_apt_index_of_gcloud_is_one_read_with_no_token_between_the_token_step_and_the_script_step(self):
        step = self.steps["Read the apt index of gcloud"]
        # No `env`, no `if`, no `with`: the step gets no token and no value of another step.
        self.assertEqual(sorted(step), ["name", "run"])
        self.assertNotIn("env", step)
        # The whole text of the step: one `curl` read of the exact address into the file that
        # the script reads, and a failed read removes the file and does not end the job.
        self.assertEqual(step["run"], APT_STEP_RUN)
        lines = [line.strip() for line in step["run"].splitlines()]
        self.assertEqual(
            [line for line in lines if "curl" in line],
            [APT_STEP_RUN.splitlines()[0]],
        )
        # The read is over https only, also behind a redirect, and a reset of the connection is tried again.
        self.assertEqual(
            lines[0].split(" -o ")[0],
            "if ! curl -fsSL --proto '=https' --retry 3 --retry-all-errors --max-time 60",
        )
        self.assertEqual(lines[1], '"https://packages.cloud.google.com/apt/dists/cloud-sdk/main/binary-amd64/Packages"; then')
        # The address is the package index, for amd64, of the apt source that the Dockerfile installs from.
        address, suite, component = APT_SOURCE.split()
        self.assertEqual(lines[1], f'"{address}/dists/{suite}/{component}/binary-amd64/Packages"; then')
        # The file is the one that the script reads for gcloud, in the folder of the other lists.
        self.assertEqual(report.APT_INDEX_FILE.format(tool=APT_TOOL), "gcloud.packages")
        self.assertIn('--releases-dir "$RUNNER_TEMP/tool-releases"', self.steps["Write the tool report to the job summary"]["run"])
        # After the step with the token, which makes the folder, and before the script.
        names = list(self.steps)
        at = names.index("Read the apt index of gcloud")
        self.assertEqual(names[at - 1 : at + 2], ["Read the release lists", "Read the apt index of gcloud", "Write the tool report to the job summary"])
        self.assertIn('mkdir -p "$RUNNER_TEMP/tool-releases"\n', self.steps["Read the release lists"]["run"])
        # The step with the token still has one line for each tool with a repository, and none for gcloud.
        token_step = self.steps["Read the release lists"]["run"]
        self.assertEqual(
            [line.split()[1] for line in token_step.splitlines() if line.startswith("read_releases ")],
            [t["name"] for t in report.TOOLS if "repo" in t],
        )
        self.assertNotIn("gcloud", token_step)
        self.assertNotIn("packages.cloud.google.com", token_step)

    def test_the_script_step_reads_the_lists_and_writes_the_patch_and_the_step_output(self):
        step = self.steps["Write the tool report to the job summary"]
        run = " ".join(step["run"].replace("\\\n", " ").split())
        self.assertIn(
            'set -- --releases-dir "$RUNNER_TEMP/tool-releases" --patch-output "$RUNNER_TEMP/tool-pins.patch" '
            '--github-output "$GITHUB_OUTPUT"',
            run,
        )
        self.assertTrue(run.endswith('python3 scripts/tool_pin_report.py "$@"'), run)

    def test_skip_cooldown_is_an_input_of_a_dispatch_and_reaches_the_script_through_a_shell_test(self):
        skip = self.on["workflow_dispatch"]["inputs"]["skip_cooldown"]
        self.assertEqual((skip["type"], skip["default"]), ("boolean", False))
        self.assertIn("security fix", skip["description"])
        step = self.steps["Write the tool report to the job summary"]
        # A weekly run has no input: the expression is false there, and the cooldown stays.
        self.assertEqual(
            step["env"], {"SKIP_COOLDOWN": "${{ github.event_name == 'workflow_dispatch' && inputs.skip_cooldown }}"}
        )
        run = " ".join(step["run"].split())
        self.assertIn('if [ "$SKIP_COOLDOWN" = "true" ]; then set -- "$@" --skip-cooldown fi', run)
        self.assertEqual(run.count("--skip-cooldown"), 1)
        for job in self.document["jobs"].values():
            for other in job["steps"]:
                self.assertNotIn("${{", other.get("run", ""))

    def test_the_patch_file_is_kept_only_when_the_script_wrote_one(self):
        step = self.steps["Keep the patch file"]
        self.assertEqual(step["if"], "steps.tool-report.outputs.has_patch == 'true'")
        self.assertEqual(self.steps["Write the tool report to the job summary"]["id"], "tool-report")
        self.assertEqual(report.PATCH_OUTPUT, "has_patch")
        self.assertEqual(step["with"]["name"], report.PATCH_ARTIFACT)
        self.assertEqual(step["with"]["path"], "${{ runner.temp }}/tool-pins.patch")
        # The same pin of the action as the workflow that already uses it.
        self.assertIn(f"uses: {step['uses']} # v", ARTIFACT_PIN_FILE.read_text(encoding="utf-8"))

    def test_the_checkout_keeps_no_credential(self):
        checkout = self.steps["Checkout"]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(checkout["with"], {"persist-credentials": False})
        report_job = self.document["jobs"]["report"]
        (other,) = [s for s in report_job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
        self.assertEqual(checkout["uses"], other["uses"])

    def test_the_job_has_a_time_limit(self):
        self.assertLessEqual(self.job["timeout-minutes"], 60)


if __name__ == "__main__":
    unittest.main()
