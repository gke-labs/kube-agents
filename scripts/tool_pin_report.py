#!/usr/bin/env python3
"""Report a newer release of the tool pins of the image Dockerfiles and of Go, with a patch file.

The tools are helm, yq and tofu (`deploy/sandbox/Dockerfile`) and gh
(`deploy/docker/Dockerfile`). gh has five `ARG` lines: a version, the sha256
of its download for amd64 and for arm64, the sha256 of its license text read
from the source repository at the tag of the version, and the sum of its Go
module (`GH_MODULE_SUM`, the `h1:` hash of a go.sum line) used by `gh-notices`
to collect transitive Go notices. helm, yq and tofu have two: a version and
the sum of their Go module, because the image build downloads and compiles
each from its Go module. Those four are the tools of the patch. node, npm, uv
and gcloud (`NODE_VERSION`, `NPM_VERSION`, `UV_VERSION` and `GCLOUD_VERSION`
in `deploy/docker/Dockerfile`) and kubectl (`KUBECTL_VERSION` in
`deploy/sandbox/Dockerfile`) are in the report and never in the patch: a
person bumps them. The script reads their version line only. For each tool,
the report shows:

- the pin;
- the newest release on the line of the pin that can move now (`3.22.1`
  -> `3.22.2`); the line of a pin is each number but the last. The line of
  node and of npm is its first number, so a release on its line can also have
  a newer second number (`26.15.0` -> `26.16.0`). The line of gcloud holds no
  number: its first number moves with each release, so each newer version is
  on its line. For node, npm, uv, gcloud and kubectl that release shows with
  the words "by hand";
- a newer release on that line that is still in the cooldown (COOLDOWN_DAYS from its
  publish time), with the day on which it leaves the cooldown; with
  `--skip-cooldown` such a release moves, and its row keeps that mark;
- the newest release on a newer line (`4.3.3`). That is for a person: the
  report never moves a pin to another line.

It is a report and not a gate. It changes no file of the repository and opens
no pull request. For the pins that can move, it writes one patch file, which a
person applies with `git apply` from the repository root. A read that fails
does not make it fail: that tool shows as "not checked" with the reason, and it
is not in the patch. The exit code is 0 unless the script cannot read a
Dockerfile or cannot find an `ARG` line of a tool.

Before a pin goes into the patch, the script downloads the release file of each
arch, computes its sha256, and requires that sum in the checksum file that the
release publishes. A checksum file has the same origin as its download, so this
shows a broken download and not a bad release; the cooldown and the person who
reads the patch are the defence against a bad release. The modules of helm, yq,
tofu and gh work the same way: the script downloads the zip
file of the module from the Go module proxy, which is the address that the
build reads, computes the module sum as Go does, and requires that sum in the
answer of the Go checksum database for the module at that version. `yq-builder`
and `gh-notices` do not read that database (this read, when a yq or gh pin
moves, is the one comparison with it), while `helm-builder` and `tofu-builder`
also read it when updating patched dependencies via `go get`. The script looks for the line of
the module in that answer and does not verify the signed tree that follows the
lines, so the comparison trusts the host and the https transport. A license
text has no published checksum: its sum is the sum of the text at the tag of
the release, which is the address that the build reads.
The line changes in the patch only when the text changed, and the person who
applies the patch reads why.

The release list of a tool is `<tool>.json` in `--releases-dir`: a JSON list
with `tag_name`, `draft`, `prerelease` and `published_at` for each release, the
names of the release list of the GitHub REST API
(`repos/<owner>/<repo>/releases`). A step of image-pin-report.yml writes it
from one GraphQL read. A tag counts when it is `v` and a version; the tags of
uv are the version alone. The list of npm also holds the releases of its
workspace packages, whose tags do not count, so it reaches fewer releases of
npm; a pin that the list does not hold shows as "not checked". This script
calls no GitHub API and gets no credential. Its downloads are anonymous.

gcloud has no release list on GitHub. Its list is `gcloud.packages` in
`--releases-dir`: the package index, for amd64, of the apt source that the
image build installs `google-cloud-cli` from, which a step of
image-pin-report.yml reads with no credential. A version counts when it is a version and the revision
that the install line of the Dockerfile names (`595.0.0-0`). The index has no
publish time, so the cooldown does not apply to gcloud: a newer version shows
at once.

The row `go` is the Go of the `toolchain` line of each go.mod (GO_MOD_FILES)
and the pin of the Go builder image, `golang` of `images.json`, whose tag names
the same patch. It is no tool of an `ARG` line, and the data for the issues
never holds it. Its release list is the release history of go.dev
(GO_RELEASES_URL), which gives the day of each release; the cooldown counts
from the end of that day. The time that the Go module proxy gives for a
toolchain is some days before the release, so it is not the clock. The cooldown
is for the release of Go and not for the digest: upstream builds a tag again
when packages of its base get fixes, and the bump takes the digest that the tag
has at the read. When a newer
patch can move, the script reads the tag of that patch from the tag page of
Docker Hub (GO_TAG_URL), which gives the digest of the tag, and the manifest of
that digest from mirror.gcr.io (GO_MIRROR_URL), the mirror that the presubmit
build pulls `golang` from; the sha256 of that manifest must be the digest. A
tag that is not there, or a digest that the mirror does not serve, shows as
"not checked". So does a tree whose Go the script cannot read: a go.mod with no
`toolchain` line, two Go versions, or a builder tag that names no patch with a
digest. Each read is anonymous. The patch then holds the whole bump: the
`toolchain` line of each go.mod, and the tag with its digest in each file that
holds it (GO_PIN_FILES). The patch never moves a `*_MIN_GO_VERSION` line of a
Dockerfile or a `_GO_FLOOR` constant of a test: a person raises a floor.

kubectl is not in the patch: it has three copies, and a version change needs a
cost table that a person measures. The report reads the copy of
`deploy/sandbox/Dockerfile` and not the copies of `deploy/docker/Dockerfile`
and `a2a/Dockerfile.worker`. node is not in the patch: its line is a major,
so a move can be a minor release, which a person reads first. npm and uv are
not in the patch: each pin is a floor, which the build installs only when the
tool of the base image is older, so a person decides the move. The two sha256
lines of uv are not read. gcloud is not in the patch: its list has no publish
time, so no cooldown guards a move. leeway is not in the report. The pins of
helm and tofu under `hack/` are also not in the report.

`--issues-output FILE` appends the pins that can move to FILE as one line of
JSON, the step output `issues`: for each tool, each `ARG` line with its old and
its new value, the release, and where the values come from.
`scripts/tool_pin_issues.py` files the issues from that line; this script writes
nothing to GitHub.

Run: python3 scripts/tool_pin_report.py --releases-dir DIR --patch-output FILE
     [--skip-cooldown] [--github-output FILE] [--issues-output FILE] [--root DIR]
"""

from __future__ import annotations

import argparse
import base64
import datetime
import difflib
import hashlib
import html
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

# How a release file of GitHub is addressed, as the `curl` lines of the Dockerfiles have it.
GITHUB_DOWNLOAD_URL = "https://github.com/{repo}/releases/download/v{version}/{file}"
# How the zip file of a Go module at a version is addressed on the Go module proxy, the
# host that `go mod download` of the Dockerfile reads. `{module}` is escaped before use.
GO_MODULE_ZIP_URL = "https://proxy.golang.org/{module}/@v/v{version}.zip"
# How the Go checksum database is asked for the sums of a module at a version. Each line
# of the answer has the form of a go.sum line; the lines of the signed tree follow them.
GO_SUM_LOOKUP_URL = "https://sum.golang.org/lookup/{module}@v{version}"
# One go.sum line: the module, the version, the sum.
GO_SUM_LINE = "{module} v{version} {sum}"
# How the license text of a release is addressed, as the `curl` line of the Dockerfile has it.
GITHUB_LICENSE_URL = "https://raw.githubusercontent.com/{repo}/v{version}/LICENSE"
# The tools, in the order of the report. `repo` names the release list; `arg` is
# the prefix of the ARG names; `file` and `url` are the download of the `curl`
# line of the Dockerfile; `checksums` is the checksum file that the release
# publishes, at the same `url` form. A tool whose Go module is pinned (either
# compiled from source or inspected for transitive notices, like gh) carries
# `module`: the path of its Go module, alongside or instead of those three. `license`,
# where a tool has it, is the ARG name of the sha256 of its license text and the
# address of that text. A tool with no `file` and no `module` is a bump by hand:
# the report shows a newer release of it, reads its version line only, downloads
# nothing for it, and never has it in the patch. `line`, where a tool has it, is
# the count of numbers that make the line of its pin; without it, the line is
# each number but the last. `tag_prefix`, where a tool has it, is what a release
# tag has before the version; without it, that is TAG_PREFIX. A tool with
# `apt_package` has no `repo`: its release list is the package index of an apt
# source, which has no publish time.
TOOLS = (
    {
        "name": "helm",
        "dockerfile": "deploy/sandbox/Dockerfile",
        "arg": "HELM",
        "repo": "helm/helm",
        "module": "helm.sh/helm/v3",
    },
    {
        "name": "yq",
        "dockerfile": "deploy/sandbox/Dockerfile",
        "arg": "YQ",
        "repo": "mikefarah/yq",
        "module": "github.com/mikefarah/yq/v4",
    },
    {
        "name": "tofu",
        "dockerfile": "deploy/sandbox/Dockerfile",
        "arg": "OPENTOFU",
        "repo": "opentofu/opentofu",
        "module": "github.com/opentofu/opentofu",
    },
    {
        "name": "gh",
        "dockerfile": "deploy/docker/Dockerfile",
        "arg": "GH",
        "repo": "cli/cli",
        "file": "gh_{version}_linux_{arch}.deb",
        "url": GITHUB_DOWNLOAD_URL,
        "checksums": "gh_{version}_checksums.txt",
        "module": "github.com/cli/cli/v2",
        "license": {"arg": "GH_LICENSE_SHA256", "url": GITHUB_LICENSE_URL},
    },
    # A release of the same major keeps the module ABI, so the line of node is its major.
    {
        "name": "node",
        "dockerfile": "deploy/docker/Dockerfile",
        "arg": "NODE",
        "repo": "nodejs/node",
        "line": 1,
    },
    # npm follows semantic versioning, so its line is its major, as for node. The pin is a
    # floor: the build installs it only when the npm of the base image is older.
    {
        "name": "npm",
        "dockerfile": "deploy/docker/Dockerfile",
        "arg": "NPM",
        "repo": "npm/cli",
        "line": 1,
    },
    # The release tags of uv are the version alone. The pin is a floor, as for npm.
    {
        "name": "uv",
        "dockerfile": "deploy/docker/Dockerfile",
        "arg": "UV",
        "repo": "astral-sh/uv",
        "tag_prefix": "",
    },
    # The image build installs gcloud as the apt package `apt_package`, and the release
    # list of this tool is the package index of that apt source, not a list of GitHub: it
    # has no `repo`. The first number of a gcloud version moves with each release, so the
    # line of its pin holds no number.
    {
        "name": "gcloud",
        "dockerfile": "deploy/docker/Dockerfile",
        "arg": "GCLOUD",
        "apt_package": "google-cloud-cli",
        "line": 0,
    },
    # The copy of the sandbox image: the cost table of kubectl is measured for that pin.
    {
        "name": "kubectl",
        "dockerfile": "deploy/sandbox/Dockerfile",
        "arg": "KUBECTL",
        "repo": "kubernetes/kubernetes",
    },
)
# The key of a tool that holds the pin of its license text.
LICENSE_KEY = "license"
# The file of `--releases-dir` that holds the release list of a tool.
RELEASES_FILE = "{tool}.json"
# The arches that a tool with a download for each arch has a sha256 pin for.
ARCHES = ("amd64", "arm64")
# The key of a tool that holds the path of its Go module, and the key of the
# module sum in `verified_sums` (alone for compiled tools, or beside the arch
# sums for gh).
MODULE_KEY = "module"
# The key of a tool that holds the name of its download. A tool with neither this key
# nor MODULE_KEY is a bump by hand.
FILE_KEY = "file"
# The key of a tool that holds the count of numbers of the line of its pin.
LINE_KEY = "line"
# The key of a tool that holds what a release tag has before the version, and what
# that is for a tool without the key.
TAG_PREFIX_KEY = "tag_prefix"
TAG_PREFIX = "v"
# The key of a tool that holds the name of its apt package, and the file of
# `--releases-dir` that holds the package index of its apt source.
APT_PACKAGE_KEY = "apt_package"
APT_INDEX_FILE = "{tool}.packages"
# The fields of a stanza of a package index that the script reads, in small letters:
# the name of a field has no case.
APT_PACKAGE_FIELD = "package"
APT_VERSION_FIELD = "version"
# What stands between the name of a field and its value.
APT_FIELD_SEPARATOR = ":"
# The characters that can stand around the value of a field. A line of only these ends a
# stanza, and a line that starts with one continues the field in front of it.
APT_BLANKS = " \t"
# The Debian revision that the install line of deploy/docker/Dockerfile names behind the
# version of the pin (`google-cloud-cli=${GCLOUD_VERSION}-0`). A package version with
# another revision is not compared.
APT_REVISION = "-0"
# What the report shows beside a newer release of a tool that is a bump by hand.
BY_HAND = "by hand"
# The ARG names of a tool, from its prefix.
VERSION_ARG = "{arg}_VERSION"
SHA256_ARG = "{arg}_SHA256_{arch}"
MODULE_SUM_ARG = "{arg}_MODULE_SUM"
# One ARG line with a value. `{name}` is escaped before use.
ARG_LINE = r"^ARG {name}=(.*)$"
# The days that a release must be old before the report moves a pin to it: the
# repository's number, `cooldown: default-days` in .github/dependabot.yml.
# scripts/test_tool_pin_report.py holds the two in step.
COOLDOWN_DAYS = 7
# One number of a version: ASCII digits with no leading zero. `\d` also takes
# digits of other scripts, and `int` reads those and a leading zero as a number.
NUMBER = r"(?:0|[1-9][0-9]*)"
# A version: numbers with dots, two numbers or more, so that a pin always has a line.
VERSION_RE = re.compile(rf"{NUMBER}(?:\.{NUMBER})+")
# A sha256 as the Dockerfiles hold it.
SHA256_RE = re.compile(r"[0-9a-f]{64}")
# The sum of a Go module as a go.sum line and the Dockerfile hold it: the prefix
# of the hash and a sha256 in base64.
MODULE_SUM_PREFIX = "h1:"
MODULE_SUM_RE = re.compile(r"h1:[A-Za-z0-9+/]{43}=")
# One line of the text that a module sum is the sha256 of: the sha256 of a file and its name.
MODULE_SUM_FILE_LINE = "{sha256}  {name}\n"
# The size limit of the files of a module zip, unpacked: the limit of Go itself.
MAX_MODULE_BYTES = 500 * 1024 * 1024
# An upper-case letter of a module path, which the proxy has as `!` and the lower-case letter.
MODULE_UPPER_RE = re.compile(r"[A-Z]")
MODULE_ESCAPE = "!"
# The form of `published_at` in the release list (UTC).
PUBLISHED_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# The form of the day on which a release leaves the cooldown (UTC).
DAY_FORMAT = "%Y-%m-%d"
# The only scheme of a download, also after a redirect.
DOWNLOAD_SCHEME = "https"
# The header that each download sends: any media type. urllib sends no `Accept` header by
# itself, and a registry answers such a request for the manifest of an image index with
# status 404 (the read of GO_MIRROR_URL).
ACCEPT_ANY = ("Accept", "*/*")
# The time limit of one step of a download (connect, one read), and of one
# whole download. A download takes seconds; the limits are a backstop.
SOCKET_TIMEOUT_SECONDS = 60
DOWNLOAD_TIMEOUT_SECONDS = 300
# The size limit of one download. The largest file today is about 35 MB.
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
# How much of a download one read takes.
CHUNK_BYTES = 1024 * 1024
# How much of the text of a fault goes into the report.
FAULT_CHARS = 300
# The characters of a fault text that get a backslash in a table cell: Markdown
# reads them as markup or as the end of the cell. The backslash is first,
# because it is the escape itself.
MARKDOWN_CHARS = "\\`[]!*_~|"
SUMMARY_ENV = "GITHUB_STEP_SUMMARY"
# The id of the workflow run, for the download line of the report.
RUN_ID_ENV = "GITHUB_RUN_ID"
RUN_ID_PLACEHOLDER = "<run id>"
# The name of the step output that says if the run wrote a patch file.
PATCH_OUTPUT = "has_patch"
# The name of the artifact that image-pin-report.yml keeps the patch file as.
PATCH_ARTIFACT = "tool-pin-patch"
# The name of the step output that holds the data for the issues;
# image-pin-report.yml gives it to scripts/tool_pin_issues.py.
ISSUES_OUTPUT = "issues"
# The form of the time of the report in that data (UTC).
ISSUES_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# The tag of the release of a version of a tool of the patch: TAG_PREFIX and the version.
RELEASE_TAG = "v{version}"
# What stands for the arch in the name of a download in the text of an issue.
ARCH_PLACEHOLDER = "<arch>"
# Where the new values of a tool come from, as the text of its issue says it: the
# release, then the sums, then the line of the pin. tool_pin_issues.py makes the same
# words from its own checkout and refuses data with other words.
SOURCE_RELEASE = "the release `{tag}` of `{repo}`, published on {published}."
SOURCE_MODULE_SUM = (
    " `{arg}` is the sum of the Go module `{module}` at `{tag}`: the `h1:` hash of its `go.sum` line, computed "
    "from the zip file of the Go module proxy and present in the answer of the Go checksum database."
)
SOURCE_FILE_SUMS = " The sum of each arch is the sha256 of `{file}` in `{checksums}` of that release."
SOURCE_LICENSE_SUM = " `{arg}` is the sha256 of the license text of that repository at the tag `{tag}`."
SOURCE_LINE = " `{version}` is a patch release on the line of the pin."
NO_VALUE = "—"
# The name of the row of Go. It is no entry of TOOLS: its pin is no `ARG` line of one
# Dockerfile, and the data for the issues never holds it.
GO_ROW = "go"
# Each go.mod of the tree. The row of Go needs one `toolchain` line in each, all with one
# Go; tests/test_go_toolchain_floor.py holds the go.mod files to one selected Go.
# scripts/test_tool_pin_report.py holds this list to the tree.
GO_MOD_FILES = (
    "a2a/go.mod",
    "deploy/github-token-minter/go.mod",
    "hack/chart-release-size/go.mod",
    "hack/ghes-proxy/go.mod",
    "hack/licenses/go.mod",
    "k8s-api-proxy/go.mod",
    "k8s-operator/go.mod",
    "kube-proxy/go.mod",
    "mocks/fleet/go.mod",
)
# The `toolchain` line of a go.mod, and the line that the patch writes.
GO_TOOLCHAIN_RE = re.compile(r"^toolchain go(\S+)$", re.MULTILINE)
GO_TOOLCHAIN_LINE = "toolchain go{version}"
# The inventory of the images, the key of its list, and the name of its entry for the Go
# builder image. The `tag` of that entry is the pin text: a tag and the digest of the tag.
GO_INVENTORY = "images.json"
GO_INVENTORY_LIST = "images"
GO_BUILDER_IMAGE = "golang"
# Each file that holds the pin text of the Go builder image: the inventory, each Dockerfile
# that builds with that image, and the generated page of the images.
# scripts/test_tool_pin_report.py holds this list to the tree.
GO_PIN_FILES = (
    GO_INVENTORY,
    "a2a/Dockerfile.authcallout",
    "a2a/Dockerfile.dispatcher",
    "a2a/Dockerfile.gateway",
    "a2a/Dockerfile.hermes-bridge",
    "a2a/Dockerfile.teams-inbound",
    "a2a/Dockerfile.tools",
    "a2a/Dockerfile.verifier",
    "a2a/Dockerfile.web-console",
    "a2a/Dockerfile.worker",
    "deploy/docker/Dockerfile",
    "deploy/github-token-minter/Dockerfile",
    "deploy/k8s-api-proxy/Dockerfile",
    "deploy/kube-proxy/Dockerfile",
    "deploy/sandbox/Dockerfile",
    "docs/site/src/content/docs/deploy/docker-images.md",
    "hack/ghes-proxy/Dockerfile",
    "k8s-operator/Dockerfile",
    "mocks/fleet/Dockerfile",
)
# The digest of an image as a registry names it.
DIGEST_PREFIX = "sha256:"
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
# The pin text of the Go builder image: a Go patch, the suffix of the tag, and the digest of
# the tag. The suffix has no part, one (`-alpine`) or more (`-bookworm-slim`); each part
# starts with a letter, as in a version tag of scripts/image_pin_report.py. The suffix stays
# in a bump.
GO_PIN_RE = re.compile(rf"({NUMBER}(?:\.{NUMBER}){{2}})((?:-[A-Za-z][A-Za-z0-9.]*)*)@({DIGEST_RE.pattern})")
GO_PIN_TEXT = "{version}{suffix}@{digest}"
# The release history of Go, a page of go.dev. Each release has an anchor with its name,
# then its name again and the day of the release (UTC has no part in it: the page gives a day).
GO_RELEASES_URL = "https://go.dev/doc/devel/release"
GO_RELEASE_RE = re.compile(rf'id="go({NUMBER}(?:\.{NUMBER})+)">\s*go\1\s*\(released ([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})\)')
# The tag page of the Go builder image on Docker Hub: JSON with the `name` of the tag and the
# `digest` of the tag. The read needs no token and is no pull of the registry.
GO_TAG_URL = "https://hub.docker.com/v2/repositories/library/golang/tags/{tag}"
GO_TAG_NAME_FIELD = "name"
GO_TAG_DIGEST_FIELD = "digest"
# The manifest of a digest of the Go builder image on the mirror that the presubmit build
# pulls it from (docs/pull-request-workflow.md, Tool pins).
GO_MIRROR_URL = "https://mirror.gcr.io/v2/library/golang/manifests/{digest}"
# What the report says of the floors beside the row of Go.
GO_FLOORS_NOTE = (
    f"The row `{GO_ROW}` is the Go of the `toolchain` line of each go.mod and of the tag of the Go builder image "
    f"(`{GO_BUILDER_IMAGE}` of `{GO_INVENTORY}`). Its bump is in the patch: each `toolchain` line, and the tag with "
    "its digest in each file that holds it. That digest is from the tag page of Docker Hub, and the mirror that the "
    "presubmit build pulls from serves the manifest of it. The patch moves no `*_MIN_GO_VERSION` line and no "
    "`_GO_FLOOR` constant: a person raises a floor."
)


class PinFault(ValueError):
    """A Dockerfile does not hold the ARG lines of a tool as the script reads them, or the
    tree does not hold the pin of Go as the script reads it."""


def in_patch(tool):
    """True for a tool whose pin the patch can move; False for a tool that is a bump by hand."""
    return MODULE_KEY in tool or FILE_KEY in tool


def sum_keys(tool):
    """The keys of the sums of a tool: MODULE_KEY when it pins a Go module,
    each arch when it downloads release files, or both (gh, in Dockerfile order).
    Empty for a bump by hand."""
    if not in_patch(tool):
        return ()
    keys = []
    if MODULE_KEY in tool:
        keys.append(MODULE_KEY)
    if FILE_KEY in tool:
        keys.extend(ARCHES)
    return tuple(keys)


def arg_names(tool):
    """The ARG names of a tool: (the version, the sum of each key of `sum_keys` in that order)."""
    version = VERSION_ARG.format(arg=tool["arg"])
    if not in_patch(tool):
        return version, []
    names = []
    if MODULE_KEY in tool:
        names.append(MODULE_SUM_ARG.format(arg=tool["arg"]))
    if FILE_KEY in tool:
        names.extend(SHA256_ARG.format(arg=tool["arg"], arch=arch.upper()) for arch in ARCHES)
    return version, names


def license_arg(tool):
    """The ARG name of the sha256 of the license text of a tool; None for a tool with none."""
    return tool[LICENSE_KEY]["arg"] if LICENSE_KEY in tool else None


def _arg_line_re(name):
    return re.compile(ARG_LINE.format(name=re.escape(name)), re.MULTILINE)


def load_pin_values(texts):
    """The value of each ARG line of each tool, by the name of the tool and then by ARG name
    in the order of the lines in the file. `texts` holds the text of each Dockerfile by path.
    Each ARG line of a tool must be in its Dockerfile one time."""
    pins = {}
    for tool in TOOLS:
        version_arg, sha256_args = arg_names(tool)
        lines = []
        for name in filter(None, (version_arg, *sha256_args, license_arg(tool))):
            found = list(_arg_line_re(name).finditer(texts[tool["dockerfile"]]))
            if len(found) != 1:
                raise PinFault(f"{tool['dockerfile']} has {len(found)} lines `ARG {name}=<value>`; the report needs one")
            lines.append((found[0].start(), name, found[0][1]))
        pins[tool["name"]] = {name: value for _, name, value in sorted(lines)}
    return pins


def load_pins(texts):
    """The version pin of each tool, by name: the version line of `load_pin_values`."""
    values = load_pin_values(texts)
    return {tool["name"]: values[tool["name"]][arg_names(tool)[0]] for tool in TOOLS}


def version_key(version):
    return tuple(int(number) for number in version.split("."))


def load_releases(path, tag_prefix=TAG_PREFIX):
    """The releases of the list that count: not a draft, not a prerelease, with a tag that is
    `tag_prefix` and a version. A tag of another form (`v3.22.0-rc.1`, `helm-3.22.1`,
    `v3.22.02`) is not compared.
    A file that is not the list of the API raises (a missing file, an error answer, other JSON)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("the file holds no list of releases")
    releases = []
    for item in data:
        tag = item["tag_name"]
        version = tag[len(tag_prefix) :] if tag.startswith(tag_prefix) else ""
        if item["draft"] or item["prerelease"] or not VERSION_RE.fullmatch(version):
            continue
        # Only a list with no publish time at all (`load_apt_versions`) has no cooldown.
        if not isinstance(item["published_at"], str):
            raise ValueError(f"the release {item['tag_name']} of the list has no publish time")
        releases.append({"version": version, "key": version_key(version), "published_at": item["published_at"]})
    return releases


def load_apt_versions(path, package):
    """The versions of `package` in a package index of apt, in the form of `load_releases`.
    A stanza counts when its package is `package` and its version is a version and
    APT_REVISION. The fields of a stanza have no order, and the name of a field has no
    case. The index has no publish time, so `published_at` is None. A file with no stanza
    of the package gives an empty list (an error page, an index of another source)."""
    stanzas = [{}]
    # A line ends at a line feed, as apt reads it, with or without a carriage return in front.
    for line in Path(path).read_bytes().decode("utf-8").split("\n"):
        line = line.removesuffix("\r")
        if not line.strip(APT_BLANKS):
            stanzas.append({})
            continue
        name, separator, value = line.partition(APT_FIELD_SEPARATOR)
        # A line that continues the field in front of it, or a line that is no field.
        if line[0] in APT_BLANKS or not separator:
            continue
        name = name.lower()
        # A stanza ends at a blank line, or at a field that it holds already: a stanza
        # holds a field one time, so that field starts the next stanza.
        if name in stanzas[-1]:
            stanzas.append({})
        stanzas[-1][name] = value.strip(APT_BLANKS)
    releases = []
    for stanza in stanzas:
        version = stanza.get(APT_VERSION_FIELD, "")
        if stanza.get(APT_PACKAGE_FIELD) != package or not version.endswith(APT_REVISION):
            continue
        version = version.removesuffix(APT_REVISION)
        if VERSION_RE.fullmatch(version):
            releases.append({"version": version, "key": version_key(version), "published_at": None})
    return releases


def choose(pin, releases, now, skip_cooldown, line_numbers=None):
    """(the version that the pin can move to now, the newer release on its line in the cooldown as
    (version, the time at which it leaves), the newest version on a newer line); None where
    there is none. With `skip_cooldown`, a release in the cooldown moves and keeps its mark:
    it is both the first and the second value. `line_numbers` is the count of numbers that
    make the line of the pin; None is each number but the last, and 0 is no number, so each
    newer version is on the line. A release with no publish time (None) has no cooldown.
    A pin or a publish time of another form raises."""
    if not VERSION_RE.fullmatch(pin):
        raise ValueError(f"the pin {pin!r} is no version")
    pin_key = version_key(pin)
    # A list without the release of the pin does not reach the line of the pin (the API
    # gives the newest 100), so it cannot say that nothing is newer.
    if not any(release["key"] == pin_key for release in releases):
        raise ValueError(f"the release list does not hold the pin {pin}")
    line = pin_key[:-1] if line_numbers is None else pin_key[:line_numbers]
    on_line, newer_line = [], None
    for release in releases:
        key = release["key"]
        if len(key) != len(pin_key) or key <= pin_key:
            continue
        if key[: len(line)] == line:
            on_line.append(release)
        elif newer_line is None or key > newer_line["key"]:
            newer_line = release
    move = cooling = None
    for release in sorted(on_line, key=lambda r: r["key"]):
        if release["published_at"] is None:
            # A list with no publish time has no cooldown: the version moves at once.
            move, cooling = release["version"], None
            continue
        published = datetime.datetime.strptime(release["published_at"], PUBLISHED_FORMAT)
        leaves = published.replace(tzinfo=datetime.timezone.utc) + datetime.timedelta(days=COOLDOWN_DAYS)
        if leaves <= now:
            move, cooling = release["version"], None
        else:
            cooling = (release["version"], leaves)
            if skip_cooldown:
                move = release["version"]
    return move, cooling, (newer_line["version"] if newer_line else None)


def _require_https(url):
    if urllib.parse.urlsplit(url).scheme != DOWNLOAD_SCHEME:
        raise ValueError(f"the address {url!r} is not {DOWNLOAD_SCHEME}")


class _HttpsRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to an address of DOWNLOAD_SCHEME."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_opener():
    """The opener of a download: it follows a redirect only to https, and it sends ACCEPT_ANY."""
    opener = urllib.request.build_opener(_HttpsRedirects)
    opener.addheaders.append(ACCEPT_ANY)
    return opener


def fetch_https(url, opener=None):
    """The bytes of one address, with no credential. `opener` is the test seam of the limits.
    A fault raises (another scheme, a status that is not 200, a time or size limit)."""
    _require_https(url)
    opener = opener or default_opener()
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT_SECONDS
    chunks, size = [], 0
    with opener.open(url, timeout=SOCKET_TIMEOUT_SECONDS) as response:
        # `read1` gives what one read of the socket has. `read` waits until it has the whole
        # chunk, so on a slow host the time limit below would not hold.
        while chunk := response.read1(CHUNK_BYTES):
            size += len(chunk)
            if size > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"the download is larger than {MAX_DOWNLOAD_BYTES} bytes")
            if time.monotonic() > deadline:
                raise TimeoutError(f"the download took more than {DOWNLOAD_TIMEOUT_SECONDS} seconds")
            chunks.append(chunk)
    return b"".join(chunks)


def published_sums(text, file_name):
    """The sums of `file_name` in a checksum file: the other fields of the line that names it.
    That is one sha256 (helm, tofu, gh) or one sum for each kind of hash (a file with more columns)."""
    for line in text.splitlines():
        fields = line.split()
        if file_name in fields:
            return [field for field in fields if field != file_name]
    return []


def module_sum(archive):
    """The sum of a Go module from the bytes of its zip file, as Go computes it (`h1:`): the
    sha256, in base64, of one line for each file in the order of the names, with the sha256
    of the file and its name. A zip that cannot be read or is too large raises."""
    with zipfile.ZipFile(io.BytesIO(archive)) as module:
        entries = sorted(module.infolist(), key=lambda entry: entry.filename.encode("utf-8"))
        if sum(entry.file_size for entry in entries) > MAX_MODULE_BYTES:
            raise ValueError(f"the files of the module are larger than {MAX_MODULE_BYTES} bytes")
        lines = []
        for entry in entries:
            if "\n" in entry.filename:
                raise ValueError("a file name of the module has a line end")
            lines.append(MODULE_SUM_FILE_LINE.format(sha256=hashlib.sha256(module.read(entry)).hexdigest(), name=entry.filename))
    digest = hashlib.sha256("".join(lines).encode("utf-8")).digest()
    return MODULE_SUM_PREFIX + base64.standard_b64encode(digest).decode("ascii")


def _escaped_module(module):
    return MODULE_UPPER_RE.sub(lambda letter: MODULE_ESCAPE + letter[0].lower(), module)


def verified_sums(tool, version, fetch):
    """The sha256 of the download of each arch (when FILE_KEY is set), computed here from the
    download and found in the checksum file of the release, and/or the Go module sum by
    MODULE_KEY (when MODULE_KEY is set), computed from the zip file of the module proxy and
    found in the answer of the checksum database. A download that fails or a sum that is not
    there raises. The signed tree of the checksum database answer is not verified: the host
    and the transport are trusted."""
    sums = {}
    if FILE_KEY in tool:
        # The text of each checksum file by its address: tofu and gh publish one file for the
        # two arches, and it is fetched one time.
        published = {}
        for arch in ARCHES:
            file_name = tool["file"].format(version=version, arch=arch)
            checksums = tool["checksums"].format(version=version, file=file_name)
            computed = hashlib.sha256(fetch(tool["url"].format(repo=tool["repo"], version=version, file=file_name))).hexdigest()
            checksums_url = tool["url"].format(repo=tool["repo"], version=version, file=checksums)
            if checksums_url not in published:
                published[checksums_url] = fetch(checksums_url).decode("utf-8")
            if computed not in published_sums(published[checksums_url], file_name):
                raise ValueError(f"the sha256 of {file_name} ({computed}) is not in the published {checksums}")
            sums[arch] = computed
    if MODULE_KEY in tool:
        module = tool[MODULE_KEY]
        computed = module_sum(fetch(GO_MODULE_ZIP_URL.format(module=_escaped_module(module), version=version)))
        known = fetch(GO_SUM_LOOKUP_URL.format(module=_escaped_module(module), version=version)).decode("utf-8")
        if GO_SUM_LINE.format(module=module, version=version, sum=computed) not in known.splitlines():
            raise ValueError(f"the sum of {module} v{version} ({computed}) is not in the answer of the Go checksum database")
        sums[MODULE_KEY] = computed
    return sums


def license_sum(tool, version, fetch):
    """The sha256 of the license text of a tool at the tag of `version`, computed here from
    the download; None for a tool with no such pin. A download that fails raises."""
    if LICENSE_KEY not in tool:
        return None
    return hashlib.sha256(fetch(tool[LICENSE_KEY]["url"].format(repo=tool["repo"], version=version))).hexdigest()


def pin_values(tool, version, sums, license_sha256=None):
    """The new value of each ARG line of a tool, by ARG name. A value of another form raises:
    no text of a release list or of a download goes into a file before this check."""
    version_arg, sha256_args = arg_names(tool)
    if not VERSION_RE.fullmatch(version):
        raise ValueError(f"{version!r} is no version")
    values = {version_arg: version}
    named = dict(zip(sha256_args, (sums[key] for key in sum_keys(tool))))
    if license_arg(tool):
        named[license_arg(tool)] = license_sha256
    module_sum_arg = MODULE_SUM_ARG.format(arg=tool["arg"])
    for name, value in named.items():
        if name == module_sum_arg:
            if not isinstance(value, str) or not MODULE_SUM_RE.fullmatch(value):
                raise ValueError(f"{value!r} is no module sum")
        elif not isinstance(value, str) or not SHA256_RE.fullmatch(value):
            raise ValueError(f"{value!r} is no sha256")
        values[name] = value
    return values


def assess(tool, pin, releases_dir, now, skip_cooldown, fetch):
    """One row of the report. A fault of a read goes into the row and never out of this function."""
    row = {
        "tool": tool["name"],
        "dockerfile": tool["dockerfile"],
        "pin": pin,
        # The version that the pin moves to and the new value of each ARG line; None if it stays.
        "move": None,
        # The version that a person can bump the pin to now, for a tool that is a bump by hand.
        "by_hand": None,
        "cooling": None,
        "newer_line": None,
        "not_checked": [],
    }
    # Each guard is wide on purpose: a read that fails (a missing list, an error answer of
    # the API, a host that does not answer, a sum that does not agree) must not end the run.
    try:
        if APT_PACKAGE_KEY in tool:
            index = Path(releases_dir) / APT_INDEX_FILE.format(tool=tool["name"])
            releases = load_apt_versions(index, tool[APT_PACKAGE_KEY])
        else:
            releases = load_releases(
                Path(releases_dir) / RELEASES_FILE.format(tool=tool["name"]), tool.get(TAG_PREFIX_KEY, TAG_PREFIX)
            )
        version, row["cooling"], row["newer_line"] = choose(pin, releases, now, skip_cooldown, tool.get(LINE_KEY))
    except Exception as err:
        row["not_checked"].append(f"releases: {type(err).__name__}: {err}")
        return row
    if not in_patch(tool):
        row["by_hand"] = version
    elif version:
        try:
            published = next(release["published_at"] for release in releases if release["version"] == version)
            row["move"] = {
                "version": version,
                "values": pin_values(tool, version, verified_sums(tool, version, fetch), license_sum(tool, version, fetch)),
                # The publish day of the release (UTC), for the text of an issue.
                "published": datetime.datetime.strptime(published, PUBLISHED_FORMAT).strftime(DAY_FORMAT),
            }
        except Exception as err:
            row["not_checked"].append(f"{version}: {type(err).__name__}: {err}")
    return row


def load_go_pin(texts):
    """The pin of Go: the Go of the `toolchain` lines, the suffix of the builder tag and the
    digest of that tag. `texts` holds the text of each file of GO_MOD_FILES and GO_PIN_FILES
    by path. Each go.mod must have one `toolchain` line, all with one Go; the tag of the
    builder image in the inventory must name that Go, with a digest; and each file of
    GO_PIN_FILES must hold that pin text. A tree of another form raises PinFault."""
    selected = set()
    for path in GO_MOD_FILES:
        found = GO_TOOLCHAIN_RE.findall(texts[path])
        if len(found) != 1:
            raise PinFault(f"{path} has {len(found)} lines `toolchain go<version>`; the report needs one")
        selected.add(found[0])
    if len(selected) != 1:
        raise PinFault(f"the go.mod files select more than one Go: {', '.join(sorted(selected))}")
    version = selected.pop()
    try:
        entries = json.loads(texts[GO_INVENTORY])[GO_INVENTORY_LIST]
        tags = [entry["tag"] for entry in entries if entry["name"] == GO_BUILDER_IMAGE]
    except (ValueError, KeyError, TypeError) as err:
        raise PinFault(f"{GO_INVENTORY} is not the inventory of the images: {type(err).__name__}: {err}") from err
    pin = GO_PIN_RE.fullmatch(tags[0]) if len(tags) == 1 and isinstance(tags[0], str) else None
    if not pin or pin[1] != version:
        raise PinFault(
            f"the tag of `{GO_BUILDER_IMAGE}` in {GO_INVENTORY} is not `{version}<suffix>@<digest>`, with the Go of the `toolchain` lines"
        )
    for path in GO_PIN_FILES:
        if pin[0] not in texts[path]:
            raise PinFault(f"{path} does not hold the pin text of `{GO_BUILDER_IMAGE}`: {pin[0]}")
    return {"version": version, "suffix": pin[2], "digest": pin[3]}


def load_go_releases(page):
    """The releases of the release history of Go, in the form of `load_releases`. The page
    gives a day and no time, so the publish time is the end of that day: the cooldown is
    never shorter than COOLDOWN_DAYS. A page of another form gives an empty list, which does
    not hold the pin."""
    releases = []
    for version, day in GO_RELEASE_RE.findall(page):
        end_of_day = datetime.datetime.strptime(day, DAY_FORMAT) + datetime.timedelta(days=1)
        releases.append({"version": version, "key": version_key(version), "published_at": end_of_day.strftime(PUBLISHED_FORMAT)})
    return releases


def go_builder_digest(tag, fetch):
    """The digest of a tag of the Go builder image. The tag page of Docker Hub names it, and
    the mirror of the presubmit build must serve the manifest of that digest: the sha256 of
    the answer of the mirror is the digest. A tag that is not there, a page of another form,
    or a manifest that the mirror does not serve raises."""
    page = json.loads(fetch(GO_TAG_URL.format(tag=tag)).decode("utf-8"))
    if not isinstance(page, dict) or page.get(GO_TAG_NAME_FIELD) != tag:
        raise ValueError(f"the tag page of Docker Hub is not the page of the tag {tag}")
    digest = page.get(GO_TAG_DIGEST_FIELD)
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise ValueError(f"the tag page of {tag} names no digest")
    served = DIGEST_PREFIX + hashlib.sha256(fetch(GO_MIRROR_URL.format(digest=digest))).hexdigest()
    if served != digest:
        raise ValueError(f"the mirror does not serve the manifest of {digest}: the sha256 of its answer is {served}")
    return digest


def go_row(version, fault=None):
    """The row of Go with nothing newer, in the form of `assess`: the Go of the pin, or None
    with the `fault` of a tree whose Go the script cannot read."""
    return {
        "tool": GO_ROW,
        "dockerfile": None,
        "pin": version,
        "move": None,
        "by_hand": None,
        "cooling": None,
        "newer_line": None,
        "not_checked": [fault] if fault else [],
    }


def assess_go(pin, now, skip_cooldown, fetch):
    """The row of Go, in the form of `assess`. `pin` is the value of `load_go_pin`. A fault of
    a read goes into the row and never out of this function. A move holds no ARG value: it
    holds the new Go, and the old and the new pin text."""
    row = go_row(pin["version"])
    # Each guard is wide on purpose, as in `assess`: a read that fails must not end the run.
    try:
        releases = load_go_releases(fetch(GO_RELEASES_URL).decode("utf-8"))
        version, row["cooling"], row["newer_line"] = choose(pin["version"], releases, now, skip_cooldown)
    except Exception as err:
        row["not_checked"].append(f"releases: {type(err).__name__}: {err}")
        return row
    if version:
        try:
            digest = go_builder_digest(version + pin["suffix"], fetch)
            row["move"] = {
                "version": version,
                "pin_text": (
                    GO_PIN_TEXT.format(version=pin["version"], suffix=pin["suffix"], digest=pin["digest"]),
                    GO_PIN_TEXT.format(version=version, suffix=pin["suffix"], digest=digest),
                ),
            }
        except Exception as err:
            row["not_checked"].append(f"{version}: {type(err).__name__}: {err}")
    return row


def patch_text(texts, rows):
    """One unified diff over each file with a pin that moves, for `git apply` from the
    repository root; "" when no pin moves. Only the ARG lines of such a tool change. For the
    row of Go: the `toolchain` line of each go.mod, and the pin text of the Go builder image
    in each file that holds it."""
    parts = []
    for path, old in texts.items():
        new = old
        for row in rows:
            if row["move"] and row["tool"] != GO_ROW and row["dockerfile"] == path:
                for name, value in row["move"]["values"].items():
                    new = _arg_line_re(name).sub(f"ARG {name}={value}", new)
            if row["move"] and row["tool"] == GO_ROW:
                if path in GO_MOD_FILES:
                    new = GO_TOOLCHAIN_RE.sub(GO_TOOLCHAIN_LINE.format(version=row["move"]["version"]), new)
                if path in GO_PIN_FILES:
                    new = new.replace(*row["move"]["pin_text"])
        if new != old:
            parts.extend(
                difflib.unified_diff(
                    old.splitlines(keepends=True), new.splitlines(keepends=True), fromfile=f"a/{path}", tofile=f"b/{path}"
                )
            )
    return "".join(parts)


def pins_sha256(pin_values):
    """One sum over each ARG line that the report read (`load_pin_values`), in the order of
    the tools. The issue script compares it with the pins of its own checkout before it
    writes, so data of a tree with other pins is refused."""
    lines = [
        [tool["name"], tool["dockerfile"], name, value]
        for tool in TOOLS
        for name, value in pin_values[tool["name"]].items()
    ]
    return hashlib.sha256(json.dumps(lines).encode("utf-8")).hexdigest()


def source_words(tool, version, published, license_moves):
    """Where the new values of a tool of the patch come from, as one paragraph of an issue.
    `published` is the publish day of the release; `license_moves` says that the sum of the
    license text changes."""
    tag = RELEASE_TAG.format(version=version)
    words = SOURCE_RELEASE.format(tag=tag, repo=tool["repo"], published=published)
    if FILE_KEY in tool:
        file_name = tool["file"].format(version=version, arch=ARCH_PLACEHOLDER)
        words += SOURCE_FILE_SUMS.format(file=file_name, checksums=tool["checksums"].format(version=version, file=file_name))
    if MODULE_KEY in tool:
        words += SOURCE_MODULE_SUM.format(arg=MODULE_SUM_ARG.format(arg=tool["arg"]), module=tool[MODULE_KEY], tag=tag)
    if license_moves:
        words += SOURCE_LICENSE_SUM.format(arg=license_arg(tool), tag=tag)
    return words + SOURCE_LINE.format(version=version)


def issue_data(rows, pin_values, skip_cooldown, now):
    """What the issue of each tool needs: for each pin that can move, each ARG line in the
    order of the file with its old and its new value, the release, and where the values
    come from. Also the tools of the patch that the run did not check, the time of the
    report, the sum over the pins that it read, and whether the cooldown was off, so that
    the issue script refuses old data, data of another tree, and a release that did not
    keep the cooldown. The error text of a failed read stays out. The row of Go is no row
    of a tool of TOOLS and is never in this data: its bump is in the patch only."""
    tools = {tool["name"]: tool for tool in TOOLS}
    rows = [row for row in rows if row["tool"] in tools]
    records = []
    for row in rows:
        if not row["move"]:
            continue
        tool, old, new = tools[row["tool"]], pin_values[row["tool"]], row["move"]["values"]
        version, published, license_name = row["move"]["version"], row["move"]["published"], license_arg(tool)
        records.append(
            {
                "tool": tool["name"],
                "dockerfile": tool["dockerfile"],
                "version": version,
                "tag": RELEASE_TAG.format(version=version),
                "published": published,
                "args": [{"name": name, "old": old[name], "new": new[name]} for name in old],
                "source": source_words(
                    tool, version, published, bool(license_name) and old[license_name] != new[license_name]
                ),
            }
        )
    return {
        "made_at": now.astimezone(datetime.timezone.utc).strftime(ISSUES_TIME_FORMAT),
        "skip_cooldown": bool(skip_cooldown),
        "pins_sha256": pins_sha256(pin_values),
        "not_checked": [row["tool"] for row in rows if row["not_checked"] and in_patch(tools[row["tool"]])],
        "tools": records,
    }


def _cell_text(text):
    """A fault text as a table cell: no HTML, no Markdown markup, no cell end, one line. The
    text can come from a host (a redirect address, a reason phrase). A bare address in it
    can still show as a link."""
    cell = html.escape(" ".join(text.split())[:FAULT_CHARS], quote=False)
    for char in MARKDOWN_CHARS:
        cell = cell.replace(char, "\\" + char)
    return cell


def render(rows, skip_cooldown, patch_name):
    """The report as Markdown: the counts, the pins in the patch, and one table row for each tool and for Go."""
    counts = (
        f"{sum(bool(r['move']) for r in rows)} can move now, "
        f"{sum(bool(r['by_hand']) for r in rows)} to bump {BY_HAND}, "
        f"{sum(bool(r['cooling']) for r in rows)} with a release in the cooldown, "
        f"{sum(bool(r['newer_line']) for r in rows)} with a newer line, "
        f"{sum(bool(r['not_checked']) for r in rows)} not checked"
    )
    moved = [f"`{r['tool']}`" for r in rows if r["move"]]
    if moved:
        run_id = os.environ.get(RUN_ID_ENV) or RUN_ID_PLACEHOLDER
        patch = (
            f"In the patch: {', '.join(moved)}. To apply it: `gh run download {run_id} -n {PATCH_ARTIFACT}`, "
            f"then `git apply {patch_name}` in the repository root."
        )
    else:
        patch = "In the patch: none. The run wrote no patch file."
    if skip_cooldown:
        cooldown = (
            "The cooldown was off for this run (`--skip-cooldown`): the patch holds each tool of the patch, and Go, "
            f"with a newer patch release. A release that is younger than {COOLDOWN_DAYS} days keeps its mark in the column "
            '"In the cooldown". Before you apply the patch, remove the part of a tool that must wait.'
        )
    else:
        cooldown = f"A release moves a pin only when it is {COOLDOWN_DAYS} days old or more (the cooldown)."
    by_hand = ", ".join(f"`{tool['name']}`" for tool in TOOLS if not in_patch(tool))
    no_cooldown = ", ".join(f"`{tool['name']}`" for tool in TOOLS if APT_PACKAGE_KEY in tool)
    lines = [
        "## Tool pin report",
        "",
        f"{len(rows)} pins of the image Dockerfiles and of the go.mod files: {counts}.",
        "",
        patch,
        "",
        "This report changes no pin. A pin moves only to a newer release on its own line; a newer line "
        f"is for a person. {cooldown} Each sha256 in the patch is computed from the download and is in "
        "the checksum file of the release; the sum of a Go module (helm, yq, tofu, gh) is computed from the zip file of "
        f"the Go module proxy and is in the answer of the Go checksum database. {GO_FLOORS_NOTE} These tools are never in "
        f'the patch: {by_hand}. A newer release on the line of such a pin shows with "{BY_HAND}", and a '
        f"person bumps it. The cooldown does not apply to {no_cooldown}: its list has no publish time. "
        "The steps are in `docs/pull-request-workflow.md` (Tool pins).",
        "",
        "| Tool | Pin | Moves to | In the cooldown | Newer line | Not checked |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        cooling = NO_VALUE
        if r["cooling"]:
            version, leaves = r["cooling"]
            cooling = f"`{version}` until {leaves.strftime(DAY_FORMAT)}"
        moves = NO_VALUE
        if r["move"]:
            moves = f"**`{r['move']['version']}`**"
        elif r["by_hand"]:
            moves = f"`{r['by_hand']}` {BY_HAND}"
        cells = [
            f"`{r['tool']}`",
            # The row of Go has no pin when the script cannot read the Go of the tree.
            f"`{r['pin']}`" if r["pin"] else NO_VALUE,
            moves,
            cooling,
            f"`{r['newer_line']}`" if r["newer_line"] else NO_VALUE,
            _cell_text("; ".join(r["not_checked"])) if r["not_checked"] else NO_VALUE,
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def main(argv=None, fetch=None, now=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument(
        "--releases-dir", type=Path, required=True, help="the folder with the release list of each tool: `<tool>.json`, or `<tool>.packages` for an apt package"
    )
    parser.add_argument("--patch-output", type=Path, required=True, help="write the patch to this file, if a pin can move")
    parser.add_argument(
        "--skip-cooldown",
        action="store_true",
        help=f"also move a pin to a release that is younger than {COOLDOWN_DAYS} days (an on-demand run for a security fix)",
    )
    parser.add_argument("--github-output", type=Path, help=f"append the step output `{PATCH_OUTPUT}` to this file")
    parser.add_argument(
        "--issues-output",
        type=Path,
        help=f"append the data for the issues to this file, as the step output `{ISSUES_OUTPUT}`",
    )
    args = parser.parse_args(argv)
    fetch = fetch or fetch_https
    now = now or datetime.datetime.now(datetime.timezone.utc)

    try:
        texts = {path: (args.root / path).read_text(encoding="utf-8") for path in dict.fromkeys(t["dockerfile"] for t in TOOLS)}
        values = load_pin_values(texts)
        pins = load_pins(texts)
    except (OSError, ValueError) as err:
        print(f"tool pin report: cannot read the pins: {err}", file=sys.stderr)
        return 1
    rows = [assess(tool, pins[tool["name"]], args.releases_dir, now, args.skip_cooldown, fetch) for tool in TOOLS]
    # The files of Go are read apart: a tree whose Go the script cannot read (a go.mod with
    # no `toolchain` line, a builder tag that names no patch) shows the row of Go as not
    # checked, and each tool keeps its row.
    try:
        go_texts = {path: (args.root / path).read_text(encoding="utf-8") for path in (*GO_MOD_FILES, *GO_PIN_FILES)}
        go_pin = load_go_pin(go_texts)
    except (OSError, ValueError) as err:
        rows.append(go_row(None, f"pin: {type(err).__name__}: {err}"))
    else:
        # A Dockerfile can hold a tool pin and the pin text of Go: the patch has one part for it.
        texts = texts | go_texts
        rows.append(assess_go(go_pin, now, args.skip_cooldown, fetch))
    patch = patch_text(texts, rows)
    if patch:
        args.patch_output.write_text(patch, encoding="utf-8")
    report = render(rows, args.skip_cooldown, args.patch_output.name)
    sys.stdout.write(report)
    summary = os.environ.get(SUMMARY_ENV)
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report)
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            handle.write(f"{PATCH_OUTPUT}={'true' if patch else 'false'}\n")
    if args.issues_output:
        # One line `name=value`: JSON with ASCII only has no line end in it.
        with open(args.issues_output, "a", encoding="utf-8") as handle:
            handle.write(f"{ISSUES_OUTPUT}={json.dumps(issue_data(rows, values, args.skip_cooldown, now))}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
