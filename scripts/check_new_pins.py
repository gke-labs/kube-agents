#!/usr/bin/env python3
"""List the version pins a change introduces, and say whether each is current.

The rule is `.agents/rules/dependency_pins.md`: a version a pull request
introduces is the latest stable release on the day the pull request opens.
This script finds the pins, so the author and the reviewer read one list.

Without `--latest` it reads only git: for each manifest the range changes, it
compares the pins at the base with the pins at the head and prints the ones
whose name the base did not have. A pin the range moves from one version to
another is a bump, which is the purpose of that change, so it is not in the
list. The same run also compares the `go` and `toolchain` lines of a new
`go.mod` with the other modules of the tree.

With `--latest` it also asks the registry of each pin for the latest stable
release and prints a status:

    current      the pin is the latest stable release
    behind       a newer stable release is older than the cooldown
    cooldown     a newer release exists, and it is younger than the cooldown
    ahead        the pin is newer than the release the registry calls latest
    not checked  the lookup failed, no registry is known for the pin, or the
                 pin names no version to compare

It is a report and not a gate: the exit code is 0 whatever the statuses are,
and a registry that does not answer gives "not checked" for that pin. A
manifest it cannot parse is one "not read" line. The exit code is 2 only when
git cannot read the range: `--base` does not resolve, or it is not given and
neither `upstream/main` nor `origin/main` is a ref here.

What it reads:

    gomod    `require` lines of go.mod; proxy.golang.org. Indirect lines are
             in the list only for a go.mod that is new in the range, and for
             the module of a `tool` directive the range adds. A module that a
             `replace` points at a directory is not a pin. A newer major
             version has another module path, so the report cannot see it.
    pip      requirements*.txt / *.in lines and pyproject.toml dependencies
             with ==, >= or ~=; pypi.org. A `>=` or `~=` is a lower bound and
             reads `floor`, with no registry asked.
    npm      dependencies of package.json (not the lockfile); registry.npmjs.org.
             A `^` or `~` range is a lower bound and reads `floor`.
    actions  `uses: owner/repo@ref # vX` in workflows and action.yml; the
             highest stable version among the GitHub releases of the
             repository (GITHUB_TOKEN raises the request limit). A workflow or
             action of this repository is not a pin.
    image    new `third-party` and `build-time` entries of images.json, and
             literal `FROM` lines of a Dockerfile. Listed only: the registry
             reads for images are in scripts/image_pin_report.py.

What it does not read: Terraform providers, Helm chart dependencies, lockfiles
(`package-lock.json`, `go.sum`), `uses: docker://` and a workflow's
`container.image`, a version in a Dockerfile `ARG`, a Makefile or a script, and
a version an install command names (`npm install x@1.2.3`, `go install x@v1`).
Those are for the reviewer; `.agents/rules/dependency_pins.md` has the list.

Run: python3 scripts/check_new_pins.py [--base REF] [--head REF] [--latest]
"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import http.client
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterator

REPO = Path(__file__).resolve().parent.parent

# The refs a pull request merges into, in the order they are tried when no
# base is given: `upstream` is the remote of a fork's clone, `origin` of a
# direct one. The range starts at the merge base with the first that resolves.
DEFAULT_BASES = ("upstream/main", "origin/main")
DEFAULT_BASES_TEXT = " or ".join(DEFAULT_BASES)
NO_BASE_MESSAGE = f"this repository has no {DEFAULT_BASES_TEXT} ref; pass BASE=<ref> to make new-pins (--base <ref> to the script)"
GIT_COMMIT_SUFFIX = "^{commit}"
# The header of a range that starts at a merge base names the commit the pins
# are compared with, and the ref it is the merge base of.
SPAN_MERGE_BASE = "{commit} (the merge base with {base})..{end}"
SPAN_EXACT = "{base}..{end}"
# The days a release must be public before Dependabot proposes it:
# `cooldown.default-days` in .github/dependabot.yml. A release younger than
# this does not make a pin "behind". scripts/test_check_new_pins.py holds the
# two numbers in step.
COOLDOWN_DAYS = 7
DEPENDABOT_CONFIG = ".github/dependabot.yml"
COOLDOWN_KEY_RE = re.compile(r"^\s*default-days:\s*(\d+)\s*$", re.MULTILINE)

ECOSYSTEM_GOMOD = "gomod"
ECOSYSTEM_PIP = "pip"
ECOSYSTEM_NPM = "npm"
ECOSYSTEM_ACTIONS = "actions"
ECOSYSTEM_IMAGE = "image"

STATUS_CURRENT = "current"
STATUS_BEHIND = "behind"
STATUS_COOLDOWN = "cooldown"
STATUS_AHEAD = "ahead"
STATUS_NOT_CHECKED = "not checked"
# A lower bound (`>=`, `~=`, `^`, `~`): the oldest version that works, which the rule does not hold
# to the latest release, so the report asks no registry about it.
STATUS_FLOOR = "floor"

GOMOD_NAME = "go.mod"
PYPROJECT_NAME = "pyproject.toml"
PACKAGE_JSON_NAME = "package.json"
IMAGES_INVENTORY = "images.json"
IMAGES_KEY = "images"
PIP_FILE_GLOBS = ("*requirements*.txt", "*requirements*.in", "*constraints*.txt")
DOCKERFILE_GLOBS = ("Dockerfile", "Dockerfile.*", "*.Dockerfile")
ACTION_FILE_GLOBS = (".github/workflows/*.yml", ".github/workflows/*.yaml", "*action.yml", "*action.yaml")
# Where a `uses:` line can be at the base: the scope of "this action is new".
ACTION_SEARCH_PATHS = (".github",)

GOMOD_REQUIRE_RE = re.compile(r"^([^\s()]+)\s+(v[^\s/]+)\s*(//\s*indirect)?")
GOMOD_DIRECTIVE_RE = re.compile(r"^(go|toolchain)\s+(\S+?)\s*(?://.*)?$", re.MULTILINE)
GOMOD_BLOCK_OPEN_RE = re.compile(r"^(\w+)\s*\($")
GOMOD_REQUIRE_KEYWORD = "require"
GOMOD_TOOL_KEYWORD = "tool"
GOMOD_REPLACE_KEYWORD = "replace"
# A byte that is not UTF-8 becomes a replacement character, so the parser gets text and the file
# gets its "not read" line where the text is not a manifest.
DECODE_ERRORS = "replace"
# `replace old [version] => new [version]`: the module replaced and its target.
GOMOD_REPLACE_RE = re.compile(r"^(\S+)(?:\s+\S+)?\s+=>\s+(\S+)")
# A replace target that starts like this is a directory, not a module version.
GOMOD_DIRECTORY_PREFIXES = ("./", "../", "/")
GOMOD_COMMENT_RE = re.compile(r"\s*//.*$")
GOMOD_COMMENT_PREFIX = "//"
GO_PATH_SEPARATOR = "/"
PIP_SPEC_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(==|>=|~=)\s*([0-9][^\s,;#\\]*)")
PIP_NAME_SEPARATOR_RE = re.compile(r"[-_.]+")
PIP_EXACT_OPERATOR = "=="
# `git grep -E` is POSIX: Apple's git has no `\s` there, and a pattern that matches nothing would
# list every Action of the tree as new.
ACTION_USES_GREP = "uses:[[:space:]]"
NPM_DEPENDENCY_KEYS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
NPM_VERSION_RE = re.compile(r"^[~^=v]*(\d[^\s|<>]*)$")
NPM_FLOOR_PREFIXES = ("^", "~")
ACTION_USES_RE = re.compile(r"^\s*-?\s*uses:\s*['\"]?([\w.-]+/[\w.-]+(?:/[\w./-]+)?)@([\w.-]+)['\"]?\s*(?:#\s*(\S+))?")
ACTION_REPO_SEGMENTS = 2
# A workflow or action of this repository is this repository's code, not a pin.
OWN_REPOSITORY = "gke-labs/kube-agents"
ACTION_PATH_SEPARATOR = "/"
# A comment after `uses:` is the version only when it looks like one:
# `# v7.0.1`, not `# zizmor: ignore[...]` or `# pin: v2`.
ACTION_COMMENT_VERSION_RE = re.compile(r"^v?\d[\w.+-]*$")
ACTION_COMMIT_REF_RE = re.compile(r"^[0-9a-f]{40}$")
# A release tag that is a version: `v4.2.1` or `4.2`, not `codeql-bundle-v2.20.0`.
ACTION_VERSION_TAG_RE = re.compile(r"^v?\d+(?:\.\d+)*$")
DOCKER_FROM_RE = re.compile(r"^FROM\s+(?:--\S+\s+)*([^\s$]+?)(?::([^\s@$/:]+))?(@sha256:[0-9a-f]+)?(?:\s+AS\s+\S+)?\s*$", re.IGNORECASE)
DOCKER_SCRATCH = "scratch"
# A stage is named by a FROM line only: a comment that ends "as debian" names none.
DOCKER_STAGE_RE = re.compile(r"(?i)^FROM\s.*\sAS\s+(\S+)\s*$")
IMAGE_REPORTED_ORIGINS = ("third-party", "build-time")
IMAGE_VERSION_KEYS = ("tag", "version", "digest")

# A version with one of these marks is not a stable release.
PRERELEASE_RE = re.compile(r"(?i)(?:[-.](?:alpha|beta|rc|dev|pre|preview|canary|nightly|next)(?:[-.\d]|$)|\d(?:a|b|rc)\d)")
# A Go pseudo-version names a commit: `v0.0.0-<commit time>-<hash>`. Two of them
# order by the commit time, not by the numbers of the hash.
GO_PSEUDO_VERSION_RE = re.compile(r"[-.](\d{14})-[0-9a-f]{12}$")
VERSION_NUMBER_RE = re.compile(r"\d+")
VERSION_BUILD_SEPARATOR = "+"
# What is left of `vX.Y.Z-0.<commit time>-<hash>` without its commit ends like
# this: the commit is before `vX.Y.Z` and after the release under it.
GO_PSEUDO_BEFORE_RELEASE_SUFFIX = "-0"

GO_PROXY_URL = "https://proxy.golang.org/{module}/@latest"
# The tagged versions of a module, one per line of plain text, and the release
# time of one of them.
GO_PROXY_LIST_URL = "https://proxy.golang.org/{module}/@v/list"
GO_PROXY_INFO_URL = "https://proxy.golang.org/{module}/@v/{version}.info"
# In Go's semantic versions every pre-release has a hyphen after the numbers.
GO_PRERELEASE_SEPARATOR = "-"
# The most `.info` requests one pin costs while the report looks, newest first,
# for a release older than the cooldown. A module with more releases than this
# inside the cooldown reads "not checked".
GO_INFO_REQUEST_LIMIT = 10
PYPI_URL = "https://pypi.org/pypi/{name}/json"
NPM_URL = "https://registry.npmjs.org/{name}"
GITHUB_RELEASES_URL = "https://api.github.com/repos/{repo}/releases?per_page=30"
GITHUB_TOKEN_ENV = "GITHUB_TOKEN"
HTTP_TIMEOUT_SECONDS = 15
USER_AGENT = "check-new-pins"
NPM_LATEST_TAG = "latest"

GIT_HEAD = "HEAD"
GOMOD_BLOCK_CLOSE = ")"
UTF8 = "utf-8"
NPM_SCOPE_SEPARATOR = "/"
NPM_SCOPE_SEPARATOR_ESCAPED = "%2F"
GO_PROXY_UPPER_RE = re.compile(r"[A-Z]")
ERROR_TEXT_LIMIT = 120
WORKING_TREE_LABEL = "the working tree"
GIT_ADDED_STATUS = "A"
GIT_DELETED_STATUS = "D"
EXIT_OK = 0
EXIT_GIT_ERROR = 2

NOTE_INDIRECT = "indirect"
NOTE_NEW_MANIFEST = "new manifest"
NOTE_TOOL = "tool"
NOTE_FLOOR = "lower bound"
NOTE_LISTED_ONLY = "see scripts/image_pin_report.py"
NO_PINS_LINE = "New pins: none in {range}."
REASON_NO_REGISTRY = "no registry lookup for this kind of pin"
REASON_FLOOR = "a lower bound is not held to the latest release"
REASON_NO_RELEASE_DATE = "the registry gave no release date"
REASON_NO_OLDER_RELEASES = "the releases before it could not be read"
REASON_NO_VERSION_COMMENT = "pinned by commit with no version in a trailing comment"
REASON_NO_VERSION_TAG = "no stable release with a version tag"
REASON_NO_VERSION_LIST = "the version list of the module proxy is not text"
REASON_TOO_MANY_IN_COOLDOWN = "more than {limit} releases newer than the pin are inside the cooldown"
NOT_READ_LINE = "- {path}: not read, the file {side} is not a manifest this report can parse ({reason})"
SIDE_BASE = "at the base"
SIDE_HEAD = "at the head"

# What a parser raises on a manifest of the wrong shape: a decode error is a
# ValueError, and a list or a number where a table is expected is one of the
# others.
MANIFEST_FAILURES = (ValueError, TypeError, AttributeError, LookupError)
# What a registry lookup raises: the network (OSError, with URLError and
# timeouts), a body cut short or a URL http.client refuses (HTTPException),
# and an answer of the wrong shape.
LOOKUP_FAILURES = (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError, LookupError)

# The body of a URL: the parsed JSON, or the text when the body is not JSON.
Fetch = Callable[[str, dict], object]


@dataclass(frozen=True)
class Pin:
    """One name at one version, in one manifest."""

    ecosystem: str
    path: str
    name: str
    version: str
    note: str = ""


@dataclass(frozen=True)
class Latest:
    """What a registry said, or why it said nothing."""

    version: str = ""
    released: datetime.datetime | None = None
    error: str = ""
    # Other releases with their dates, where one answer of the registry has
    # them: what a pin is held to while `version` is younger than the cooldown.
    others: tuple[tuple[str, datetime.datetime], ...] = ()


class GitError(RuntimeError):
    """git could not answer; the range cannot be read."""


class Unchecked(ValueError):
    """A pin the report cannot compare; the message is the reason it prints."""


def git(root: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, errors=DECODE_ERRORS, check=False
    )
    if check and done.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout if done.returncode == 0 else ""


def matches(path: str, globs: tuple[str, ...]) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path, glob) or fnmatch.fnmatch(name, glob) for glob in globs)


# --- parsers: text of one manifest -> {name: Pin} ---------------------------


def gomod_statements(text: str) -> Iterator[tuple[str, str]]:
    """(directive, rest of the line) for each line of a go.mod, in a block or alone."""
    block = ""
    for raw in text.splitlines():
        line = raw.strip()
        # A comment after `(` or `)` does not change what the line opens or closes; a
        # requirement keeps its comment, which is where `// indirect` is.
        bare = GOMOD_COMMENT_RE.sub("", line)
        opened = GOMOD_BLOCK_OPEN_RE.match(bare)
        if opened:
            block = opened.group(1)
        elif bare == GOMOD_BLOCK_CLOSE:
            block = ""
        elif line.startswith(GOMOD_COMMENT_PREFIX):
            continue
        elif block:
            yield block, line
        elif line:
            keyword, _, rest = line.partition(" ")
            yield keyword, rest.strip()


def gomod_tools(text: str) -> set[str]:
    """The package paths the `tool` directives of a go.mod name."""
    return {
        GOMOD_COMMENT_RE.sub("", rest).strip()
        for keyword, rest in gomod_statements(text)
        if keyword == GOMOD_TOOL_KEYWORD and GOMOD_COMMENT_RE.sub("", rest).strip()
    }


def gomod_tool_modules(tools: set[str], modules: set[str]) -> set[str]:
    """The module of each tool package: the longest module path that is a prefix of it."""
    owners: set[str] = set()
    for tool in tools:
        prefixes = [module for module in modules if tool == module or tool.startswith(module + GO_PATH_SEPARATOR)]
        if prefixes:
            owners.add(max(prefixes, key=len))
    return owners


def parse_gomod(path: str, text: str) -> dict[str, Pin]:
    pins: dict[str, Pin] = {}
    directories: set[str] = set()
    for keyword, rest in gomod_statements(text):
        if keyword == GOMOD_REPLACE_KEYWORD:
            replaced = GOMOD_REPLACE_RE.match(rest)
            if replaced and replaced.group(2).startswith(GOMOD_DIRECTORY_PREFIXES):
                directories.add(replaced.group(1))
        if keyword != GOMOD_REQUIRE_KEYWORD:
            continue
        found = GOMOD_REQUIRE_RE.match(rest)
        if found:
            note = NOTE_INDIRECT if found.group(3) else ""
            pins[found.group(1)] = Pin(ECOSYSTEM_GOMOD, path, found.group(1), found.group(2), note)
    # A sibling module that a `replace` points at a directory builds from the
    # tree: its `require` version is a placeholder, not a pin.
    return {name: pin for name, pin in pins.items() if name not in directories}


def gomod_directives(text: str) -> dict[str, str]:
    """The `go` and `toolchain` lines of a go.mod."""
    return {key: value for key, value in GOMOD_DIRECTIVE_RE.findall(text)}


def pip_name(name: str) -> str:
    return PIP_NAME_SEPARATOR_RE.sub("-", name).lower()


def parse_pip_specs(path: str, specs: list[str]) -> dict[str, Pin]:
    pins: dict[str, Pin] = {}
    for spec in specs:
        found = PIP_SPEC_RE.match(spec.strip())
        if found:
            name = pip_name(found.group(1))
            note = "" if found.group(2) == PIP_EXACT_OPERATOR else NOTE_FLOOR
            pins[name] = Pin(ECOSYSTEM_PIP, path, name, found.group(3), note)
    return pins


def parse_requirements(path: str, text: str) -> dict[str, Pin]:
    return parse_pip_specs(path, text.splitlines())


def parse_pyproject(path: str, text: str) -> dict[str, Pin]:
    data = tomllib.loads(text)
    project = data.get("project", {})
    specs = list(project.get("dependencies", []))
    for group in (project.get("optional-dependencies", {}), data.get("dependency-groups", {})):
        for members in group.values():
            specs.extend(member for member in members if isinstance(member, str))
    specs.extend(data.get("build-system", {}).get("requires", []))
    return parse_pip_specs(path, specs)


def parse_package_json(path: str, text: str) -> dict[str, Pin]:
    data = json.loads(text)
    pins: dict[str, Pin] = {}
    for key in NPM_DEPENDENCY_KEYS:
        for name, spec in (data.get(key) or {}).items():
            text_spec = str(spec).strip()
            found = NPM_VERSION_RE.match(text_spec)
            if found:
                note = NOTE_FLOOR if text_spec.startswith(NPM_FLOOR_PREFIXES) else ""
                pins[name] = Pin(ECOSYSTEM_NPM, path, name, found.group(1), note)
    return pins


def parse_actions(path: str, text: str) -> dict[str, Pin]:
    """Actions by `owner/repo[/path]`; the version is the comment when it is one, else the ref."""
    pins: dict[str, Pin] = {}
    for line in text.splitlines():
        found = ACTION_USES_RE.match(line)
        if found:
            name, ref, comment = found.groups()
            if is_own_repository(name):
                continue
            version = comment if comment and ACTION_COMMENT_VERSION_RE.match(comment) else ref
            pins[name] = Pin(ECOSYSTEM_ACTIONS, path, name, version)
    return pins


def is_own_repository(action: str) -> bool:
    return action == OWN_REPOSITORY or action.startswith(OWN_REPOSITORY + ACTION_PATH_SEPARATOR)


def parse_images_json(path: str, text: str) -> dict[str, Pin]:
    entries = json.loads(text).get(IMAGES_KEY, [])
    pins: dict[str, Pin] = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("origin") not in IMAGE_REPORTED_ORIGINS:
            continue
        version = next((str(entry[key]) for key in IMAGE_VERSION_KEYS if entry.get(key)), "")
        name = str(entry.get("repository") or entry.get("name"))
        pins[name] = Pin(ECOSYSTEM_IMAGE, path, name, version, NOTE_LISTED_ONLY)
    return pins


def parse_dockerfile(path: str, text: str) -> dict[str, Pin]:
    """Literal `FROM image:tag` lines; a FROM built from ARGs has no literal to read."""
    pins: dict[str, Pin] = {}
    stages: set[str] = set()
    for line in text.splitlines():
        found = DOCKER_FROM_RE.match(line.strip())
        stage = DOCKER_STAGE_RE.match(line.strip())
        if found:
            image, tag, digest = found.groups()
            if image != DOCKER_SCRATCH and image not in stages:
                pins[image] = Pin(ECOSYSTEM_IMAGE, path, image, f"{tag or ''}{digest or ''}", NOTE_LISTED_ONLY)
        if stage:
            stages.add(stage.group(1))
    return pins


def parser_for(path: str) -> Callable[[str, str], dict[str, Pin]] | None:
    name = path.rsplit("/", 1)[-1]
    if name == GOMOD_NAME:
        return parse_gomod
    if name == PYPROJECT_NAME:
        return parse_pyproject
    if name == PACKAGE_JSON_NAME:
        return parse_package_json
    if path == IMAGES_INVENTORY:
        return parse_images_json
    if matches(path, PIP_FILE_GLOBS):
        return parse_requirements
    if matches(path, ACTION_FILE_GLOBS):
        return parse_actions
    if matches(path, DOCKERFILE_GLOBS):
        return parse_dockerfile
    return None


# --- the range ---------------------------------------------------------------


def changed_files(root: Path, base: str, head: str | None) -> dict[str, str]:
    """Path -> git status letter for the range; `head=None` is the working tree."""
    args = ["diff", "--name-status", "--no-renames", base]
    if head:
        args.append(head)
    changed: dict[str, str] = {}
    for line in git(root, *args).splitlines():
        status, _, path = line.partition("\t")
        changed[path] = status[:1]
    if not head:
        for path in git(root, "ls-files", "--others", "--exclude-standard").splitlines():
            changed.setdefault(path, GIT_ADDED_STATUS)
    return changed


def read_at(root: Path, ref: str | None, path: str) -> str:
    """The file at a ref, or in the working tree; "" when it is not there."""
    if ref is None:
        try:
            return (root / path).read_text(encoding=UTF8, errors=DECODE_ERRORS)
        except OSError:
            return ""
    return git(root, "show", f"{ref}:{path}", check=False)


def base_action_names(root: Path, base: str) -> set[str]:
    """Every action a `uses:` line names anywhere under .github at the base."""
    names: set[str] = set()
    out = git(root, "grep", "-h", "-E", ACTION_USES_GREP, base, "--", *ACTION_SEARCH_PATHS, check=False)
    for line in out.splitlines():
        found = ACTION_USES_RE.match(line)
        if found:
            names.add(found.group(1))
    return names


def parse_side(parse: Callable[[str, str], dict[str, Pin]], path: str, text: str, side: str, unread: list[str]) -> dict[str, Pin] | None:
    """The pins of one side of a manifest; None, and one line in `unread`, when it does not parse."""
    try:
        return parse(path, text)
    except MANIFEST_FAILURES as failure:
        unread.append(NOT_READ_LINE.format(path=path, side=side, reason=type(failure).__name__))
        return None


def new_pins(root: Path, base: str, head: str | None, unread: list[str] | None = None) -> list[Pin]:
    """The pins whose name the base did not have, per manifest the range changes.

    A manifest that does not parse, at the base or at the head, is skipped; `unread`
    gets one line for it.
    """
    found: list[Pin] = []
    unread = [] if unread is None else unread
    known_actions: set[str] | None = None
    for path, status in sorted(changed_files(root, base, head).items()):
        parse = parser_for(path)
        if parse is None or status == GIT_DELETED_STATUS:
            continue
        new_manifest = status == GIT_ADDED_STATUS
        before_text = "" if new_manifest else read_at(root, base, path)
        after_text = read_at(root, head, path)
        before = {} if new_manifest else parse_side(parse, path, before_text, SIDE_BASE, unread)
        after = parse_side(parse, path, after_text, SIDE_HEAD, unread) if before is not None else None
        if before is None or after is None:
            continue
        tool_modules: set[str] = set()
        if parse is parse_gomod and not new_manifest:
            tool_modules = gomod_tool_modules(gomod_tools(after_text) - gomod_tools(before_text), set(after))
        for name, pin in after.items():
            if name in before:
                continue
            if pin.ecosystem == ECOSYSTEM_ACTIONS:
                if known_actions is None:
                    known_actions = base_action_names(root, base)
                if name in known_actions:
                    continue
            if pin.note == NOTE_INDIRECT:
                # Go marks the requirement of a tool `// indirect`, so the module
                # of a tool the range adds is the author's pin; any other indirect
                # line of a module that exists at the base is the resolver's.
                if new_manifest:
                    pin = replace(pin, note=f"{NOTE_INDIRECT}, {NOTE_NEW_MANIFEST}")
                elif name in tool_modules:
                    pin = replace(pin, note=f"{NOTE_INDIRECT}, {NOTE_TOOL}")
                else:
                    continue
            found.append(pin)
    return found


def go_directive_mismatches(root: Path, base: str, head: str | None) -> list[str]:
    """A new go.mod whose `go` or `toolchain` line no other module of the base has."""
    lines: list[str] = []
    added = [
        path
        for path, status in sorted(changed_files(root, base, head).items())
        if status == GIT_ADDED_STATUS and path.rsplit("/", 1)[-1] == GOMOD_NAME
    ]
    if not added:
        return lines
    tree: dict[str, set[str]] = {}
    for other in git(root, "ls-tree", "-r", "--name-only", base).splitlines():
        if other.rsplit("/", 1)[-1] == GOMOD_NAME:
            for key, value in gomod_directives(read_at(root, base, other)).items():
                tree.setdefault(key, set()).add(value)
    for path in added:
        mine = gomod_directives(read_at(root, head, path))
        for key, values in sorted(tree.items()):
            if mine.get(key) not in values:
                lines.append(f"{path}: `{key} {mine.get(key, '(none)')}`, the tree has `{key} {', '.join(sorted(values))}`")
    return lines


# --- registries --------------------------------------------------------------


def http_get(url: str, headers: dict) -> object:
    """The body of a URL: the parsed JSON, or the text when the body is not JSON."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310 - fixed https hosts
        body = response.read().decode(UTF8)
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return body


def parse_time(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def go_proxy_escape(module: str) -> str:
    """The module proxy writes an upper-case letter as `!` and its lower case."""
    return GO_PROXY_UPPER_RE.sub(lambda letter: "!" + letter.group(0).lower(), module)


def outside_cooldown(released: datetime.datetime, now: datetime.datetime, cooldown_days: int) -> bool:
    """A release this old is one Dependabot proposes: it can make a pin behind."""
    return (now - released).days >= cooldown_days


def latest_gomod(pin: Pin, fetch: Fetch, now: datetime.datetime, cooldown_days: int) -> Latest:
    """`@latest`, and the releases under it when it is too young to hold the pin to.

    The proxy dates one version per request, so the older releases are read
    only when the latest is inside the cooldown and newer than the pin: from
    the newest down, until one is outside the cooldown.
    """
    module = go_proxy_escape(pin.name)
    data = fetch(GO_PROXY_URL.format(module=module), {})
    version, released = str(data["Version"]), parse_time(data.get("Time"))
    newer = version_key(version) > version_key(pin.version)
    if released is None or outside_cooldown(released, now, cooldown_days) or not newer:
        return Latest(version, released)
    listing = fetch(GO_PROXY_LIST_URL.format(module=module), {})
    if not isinstance(listing, str):
        raise Unchecked(REASON_NO_VERSION_LIST)
    between = sorted(
        (
            candidate
            for candidate in listing.split()
            if GO_PRERELEASE_SEPARATOR not in candidate
            and version_key(pin.version) < version_key(candidate) < version_key(version)
        ),
        key=version_key,
        reverse=True,
    )
    dated = [(version, released)]
    for candidate in between[:GO_INFO_REQUEST_LIMIT]:
        info = fetch(GO_PROXY_INFO_URL.format(module=module, version=go_proxy_escape(candidate)), {})
        moment = parse_time(info["Time"])
        if moment is None:
            raise Unchecked(f"{candidate}: {REASON_NO_RELEASE_DATE}")
        dated.append((candidate, moment))
        if outside_cooldown(moment, now, cooldown_days):
            break
    else:
        if len(between) > GO_INFO_REQUEST_LIMIT:
            raise Unchecked(REASON_TOO_MANY_IN_COOLDOWN.format(limit=GO_INFO_REQUEST_LIMIT))
    return Latest(version, released, others=tuple(dated))


def latest_pip(pin: Pin, fetch: Fetch, now: datetime.datetime, cooldown_days: int) -> Latest:
    data = fetch(PYPI_URL.format(name=pin.name), {})
    version = str(data["info"]["version"])
    dated = []
    for release, files in data.get("releases", {}).items():
        uploaded = parse_time(files[0].get("upload_time_iso_8601")) if files else None
        if uploaded and not files[0].get("yanked"):
            dated.append((str(release), uploaded))
    return Latest(version, dict(dated).get(version), others=tuple(dated))


def latest_npm(pin: Pin, fetch: Fetch, now: datetime.datetime, cooldown_days: int) -> Latest:
    data = fetch(NPM_URL.format(name=pin.name.replace(NPM_SCOPE_SEPARATOR, NPM_SCOPE_SEPARATOR_ESCAPED)), {})
    version = str(data["dist-tags"][NPM_LATEST_TAG])
    dated = []
    for release, when in data.get("time", {}).items():
        moment = parse_time(when)
        if moment and VERSION_NUMBER_RE.match(release):
            dated.append((str(release), moment))
    return Latest(version, dict(dated).get(version), others=tuple(dated))


def latest_action(pin: Pin, fetch: Fetch, now: datetime.datetime, cooldown_days: int) -> Latest:
    """The highest version among the stable releases whose tag is a version.

    The order is by version, not by date: a patch of an older major published
    last, or a tag such as `codeql-bundle-v2.20.0`, is not the latest release.
    A draft has no `published_at`, so it is not in the list.
    """
    if ACTION_COMMIT_REF_RE.match(pin.version):
        raise Unchecked(REASON_NO_VERSION_COMMENT)
    repo = "/".join(pin.name.split("/")[:ACTION_REPO_SEGMENTS])
    token = os.environ.get(GITHUB_TOKEN_ENV)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = fetch(GITHUB_RELEASES_URL.format(repo=repo), headers)
    dated = []
    for release in data:
        moment = parse_time(release.get("published_at"))
        tag = str(release["tag_name"])
        stable = not release.get("prerelease") and not PRERELEASE_RE.search(tag)
        if moment and stable and ACTION_VERSION_TAG_RE.match(tag):
            dated.append((tag, moment))
    if not dated:
        raise Unchecked(REASON_NO_VERSION_TAG)
    newest = max(dated, key=lambda item: version_key(item[0]))
    return Latest(newest[0], newest[1], others=tuple(dated))


LOOKUPS: dict[str, Callable[[Pin, Fetch, datetime.datetime, int], Latest]] = {
    ECOSYSTEM_GOMOD: latest_gomod,
    ECOSYSTEM_PIP: latest_pip,
    ECOSYSTEM_NPM: latest_npm,
    ECOSYSTEM_ACTIONS: latest_action,
}


def lookup(pin: Pin, fetch: Fetch, now: datetime.datetime, cooldown_days: int = COOLDOWN_DAYS) -> Latest:
    """The latest stable release of a pin; a failure is a reason, never an exception."""
    find = LOOKUPS.get(pin.ecosystem)
    if pin.note == NOTE_FLOOR:
        return Latest()
    if find is None:
        return Latest(error=REASON_NO_REGISTRY)
    try:
        return find(pin, fetch, now, cooldown_days)
    except Unchecked as reason:
        return Latest(error=str(reason))
    except LOOKUP_FAILURES as failure:
        return Latest(error=f"{type(failure).__name__}: {failure}"[:ERROR_TEXT_LIMIT])


# --- comparing ---------------------------------------------------------------


def version_parts(version: str) -> tuple[str, str]:
    """(the version without build metadata or the commit of a Go pseudo-version, the commit time or "")."""
    core = version.split(VERSION_BUILD_SEPARATOR, 1)[0]
    pseudo = GO_PSEUDO_VERSION_RE.search(core)
    return (core[: pseudo.start()], pseudo.group(1)) if pseudo else (core, "")


def is_prerelease(version: str) -> bool:
    """A pre-release mark in the version itself: the hash of a pseudo-version is not one."""
    return bool(PRERELEASE_RE.search(version_parts(version)[0]))


def version_key(version: str) -> tuple[int, ...]:
    """The numbers of a version, without build metadata or a commit hash, for ordering."""
    core, commit_time = version_parts(version)
    numbers = [int(number) for number in VERSION_NUMBER_RE.findall(core)]
    if commit_time:
        if core.endswith(GO_PSEUDO_BEFORE_RELEASE_SUFFIX) and numbers[-2:-1] > [0]:
            # `vX.Y.Z-0.<time>` sorts as `vX.Y.(Z-1)` and then the time: above that release, below `vX.Y.Z`.
            numbers[-2:] = [numbers[-2] - 1]
        numbers.append(int(commit_time))
    return tuple(numbers)


def newest_outside_cooldown(pin: Pin, latest: Latest, now: datetime.datetime, cooldown_days: int) -> tuple[str, datetime.datetime] | None:
    """The newest stable release that is newer than the pin and older than the cooldown."""
    held = [
        (version, released)
        for version, released in latest.others
        if outside_cooldown(released, now, cooldown_days)
        and not is_prerelease(version)
        and version_key(version) > version_key(pin.version)
    ]
    return max(held, key=lambda item: version_key(item[0])) if held else None


def same_version(left: str, right: str) -> bool:
    return left.lstrip("v") == right.lstrip("v")


def status_of(pin: Pin, latest: Latest, now: datetime.datetime, cooldown_days: int) -> tuple[str, str]:
    """(status, detail) for one pin against what its registry said."""
    if pin.note == NOTE_FLOOR:
        return STATUS_FLOOR, REASON_FLOOR
    if latest.error:
        return STATUS_NOT_CHECKED, latest.error
    if same_version(pin.version, latest.version):
        return STATUS_CURRENT, ""
    if is_prerelease(pin.version) or version_key(pin.version) > version_key(latest.version):
        return STATUS_AHEAD, f"latest stable is {latest.version}"
    if latest.released is None:
        return STATUS_BEHIND, f"latest stable is {latest.version}; {REASON_NO_RELEASE_DATE}"
    age = (now - latest.released).days
    day = latest.released.date().isoformat()
    if not outside_cooldown(latest.released, now, cooldown_days):
        older = newest_outside_cooldown(pin, latest, now, cooldown_days)
        if older:
            return STATUS_BEHIND, f"latest stable outside the cooldown is {older[0]} ({older[1].date().isoformat()})"
        if latest.others:
            return STATUS_COOLDOWN, f"{latest.version} is {age} days old ({day}); nothing older is newer than the pin"
        return STATUS_NOT_CHECKED, f"{latest.version} is {age} days old ({day}); {REASON_NO_OLDER_RELEASES}"
    return STATUS_BEHIND, f"latest stable is {latest.version} ({day})"


# --- output ------------------------------------------------------------------


def render(pins: list[Pin], directives: list[str], statuses: dict[Pin, tuple[str, str]] | None, span: str, unread: tuple[str, ...] = ()) -> str:
    """The report, in the form the pull request's Testing section carries."""
    if not pins and not directives and not unread:
        return NO_PINS_LINE.format(range=span) + "\n"
    out = [f"New pins in {span}:"]
    for pin in pins:
        line = f"- {pin.ecosystem} {pin.path}: {pin.name} {pin.version}"
        if pin.note:
            line += f" ({pin.note})"
        if statuses is not None:
            status, detail = statuses[pin]
            line += f" -> {status}" + (f": {detail}" if detail else "")
        out.append(line)
    for directive in directives:
        out.append(f"- go directive {directive}")
    out.extend(unread)
    if statuses:
        counts: dict[str, int] = {}
        for status, _ in statuses.values():
            counts[status] = counts.get(status, 0) + 1
        out.append("Summary: " + ", ".join(f"{count} {status}" for status, count in sorted(counts.items())))
    return "\n".join(out) + "\n"


def resolves(root: Path, ref: str) -> bool:
    return bool(git(root, "rev-parse", "--verify", "--quiet", ref + GIT_COMMIT_SUFFIX, check=False).strip())


def default_base(root: Path) -> str:
    """The first of DEFAULT_BASES that is a ref here."""
    for ref in DEFAULT_BASES:
        if resolves(root, ref):
            return ref
    raise GitError(NO_BASE_MESSAGE)


def main(argv: list[str] | None = None, fetch: Fetch = http_get, now: datetime.datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO, help="the repository to read")
    parser.add_argument("--base", default=None, help=f"the range starts at the merge base with this ref; {DEFAULT_BASES_TEXT}, the first that resolves, when not given")
    parser.add_argument("--head", default=None, help="the end of the range; the working tree when not given")
    parser.add_argument("--exact-base", action="store_true", help="start at --base itself, not at the merge base")
    parser.add_argument("--latest", action="store_true", help="ask each registry for the latest stable release")
    parser.add_argument("--cooldown-days", type=int, default=COOLDOWN_DAYS, help="a newer release younger than this is not behind")
    args = parser.parse_args(argv)

    unread: list[str] = []
    end = args.head or WORKING_TREE_LABEL
    try:
        base = args.base or default_base(args.root)
        if args.exact_base:
            start = base
            span = SPAN_EXACT.format(base=base, end=end)
        else:
            start = git(args.root, "merge-base", base, args.head or GIT_HEAD).strip()
            commit = git(args.root, "rev-parse", "--short", start).strip()
            span = SPAN_MERGE_BASE.format(commit=commit, base=base, end=end)
        pins = new_pins(args.root, start, args.head, unread)
        directives = go_directive_mismatches(args.root, start, args.head)
    except GitError as failure:
        print(f"check_new_pins: {failure}", file=sys.stderr)
        return EXIT_GIT_ERROR

    statuses = None
    if args.latest:
        moment = now or datetime.datetime.now(datetime.timezone.utc)
        statuses = {pin: status_of(pin, lookup(pin, fetch, moment, args.cooldown_days), moment, args.cooldown_days) for pin in pins}
    sys.stdout.write(render(pins, directives, statuses, span, tuple(unread)))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
