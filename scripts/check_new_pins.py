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
    not checked  the lookup failed, or no registry is known for the pin

It is a report and not a gate: the exit code is 0 whatever the statuses are,
and a registry that does not answer gives "not checked" for that pin. The exit
code is 2 only when git cannot read the range.

What it reads:

    gomod    `require` lines of go.mod; proxy.golang.org. Indirect lines are
             in the list only for a go.mod that is new in the range. A newer
             major version has another module path, so the report cannot see it.
    pip      requirements*.txt / *.in lines and pyproject.toml dependencies
             with ==, >= or ~=; pypi.org.
    npm      dependencies of package.json (not the lockfile); registry.npmjs.org.
    actions  `uses: owner/repo@ref # vX` in workflows and action.yml; the
             latest GitHub release of the repository (GITHUB_TOKEN raises the
             request limit).
    image    new `third-party` and `build-time` entries of images.json, and
             literal `FROM` lines of a Dockerfile. Listed only: the registry
             reads for images are in scripts/image_pin_report.py.

What it does not read: Terraform providers, Helm chart dependencies, a version
in a Dockerfile `ARG`, a Makefile or a script, and a version an install command
names (`npm install x@1.2.3`, `go install x@v1`). Those are for the reviewer.

Run: python3 scripts/check_new_pins.py [--base REF] [--head REF] [--latest]
"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

REPO = Path(__file__).resolve().parent.parent

# The ref a pull request merges into; the range starts at its merge base.
DEFAULT_BASE = "upstream/main"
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

GOMOD_NAME = "go.mod"
PYPROJECT_NAME = "pyproject.toml"
PACKAGE_JSON_NAME = "package.json"
IMAGES_INVENTORY = "images.json"
PIP_FILE_GLOBS = ("*requirements*.txt", "*requirements*.in", "*constraints*.txt")
DOCKERFILE_GLOBS = ("Dockerfile", "Dockerfile.*", "*.Dockerfile")
ACTION_FILE_GLOBS = (".github/workflows/*.yml", ".github/workflows/*.yaml", "*action.yml", "*action.yaml")
# Where a `uses:` line can be at the base: the scope of "this action is new".
ACTION_SEARCH_PATHS = (".github",)

GOMOD_REQUIRE_RE = re.compile(r"^\s*(?:require\s+)?([^\s()]+)\s+(v[^\s/]+)\s*(//\s*indirect)?")
GOMOD_DIRECTIVE_RE = re.compile(r"^(go|toolchain)\s+(\S+)\s*$", re.MULTILINE)
GOMOD_BLOCK_OPEN_RE = re.compile(r"^(\w+)\s*\($")
GOMOD_REQUIRE_KEYWORD = "require"
PIP_SPEC_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(==|>=|~=)\s*([0-9][^\s,;#\\]*)")
PIP_NAME_SEPARATOR_RE = re.compile(r"[-_.]+")
NPM_DEPENDENCY_KEYS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
NPM_VERSION_RE = re.compile(r"^[~^=v]*(\d[^\s|<>]*)$")
ACTION_USES_RE = re.compile(r"^\s*-?\s*uses:\s*['\"]?([\w.-]+/[\w.-]+(?:/[\w./-]+)?)@([\w.-]+)['\"]?\s*(?:#\s*(\S+))?")
ACTION_REPO_SEGMENTS = 2
DOCKER_FROM_RE = re.compile(r"^FROM\s+(?:--\S+\s+)*([^\s$]+?)(?::([^\s@$]+))?(@sha256:[0-9a-f]+)?(?:\s+AS\s+\S+)?\s*$", re.IGNORECASE)
DOCKER_SCRATCH = "scratch"
DOCKER_STAGE_RE = re.compile(r"(?i)\sAS\s+(\S+)\s*$")
IMAGE_REPORTED_ORIGINS = ("third-party", "build-time")
IMAGE_VERSION_KEYS = ("tag", "version", "digest")

# A version with one of these marks is not a stable release.
PRERELEASE_RE = re.compile(r"(?i)(?:[-.](?:alpha|beta|rc|dev|pre|preview|canary|nightly|next)(?:[-.\d]|$)|\d(?:a|b|rc)\d)")
# A Go pseudo-version names a commit: `v0.0.0-<commit time>-<hash>`. Two of them
# order by the commit time, not by the numbers of the hash.
GO_PSEUDO_VERSION_RE = re.compile(r"[-.](\d{14})-[0-9a-f]{12}$")
VERSION_NUMBER_RE = re.compile(r"\d+")
VERSION_BUILD_SEPARATOR = "+"

GO_PROXY_URL = "https://proxy.golang.org/{module}/@latest"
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
NOTE_LISTED_ONLY = "see scripts/image_pin_report.py"
NO_PINS_LINE = "New pins: none in {range}."
REASON_NO_REGISTRY = "no registry lookup for this kind of pin"
REASON_NO_RELEASE_DATE = "the registry gave no release date"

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


def git(root: Path, *args: str, check: bool = True) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
    if check and done.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout if done.returncode == 0 else ""


def matches(path: str, globs: tuple[str, ...]) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path, glob) or fnmatch.fnmatch(name, glob) for glob in globs)


# --- parsers: text of one manifest -> {name: Pin} ---------------------------


def parse_gomod(path: str, text: str) -> dict[str, Pin]:
    pins: dict[str, Pin] = {}
    block = ""
    for raw in text.splitlines():
        line = raw.strip()
        opened = GOMOD_BLOCK_OPEN_RE.match(line)
        if opened:
            block = opened.group(1)
            continue
        if line == GOMOD_BLOCK_CLOSE:
            block = ""
            continue
        in_require = block == GOMOD_REQUIRE_KEYWORD or (not block and line.startswith(GOMOD_REQUIRE_KEYWORD + " "))
        if not in_require:
            continue
        found = GOMOD_REQUIRE_RE.match(line)
        if found:
            note = NOTE_INDIRECT if found.group(3) else ""
            pins[found.group(1)] = Pin(ECOSYSTEM_GOMOD, path, found.group(1), found.group(2), note)
    return pins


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
            pins[name] = Pin(ECOSYSTEM_PIP, path, name, found.group(3))
    return pins


def parse_requirements(path: str, text: str) -> dict[str, Pin]:
    return parse_pip_specs(path, text.splitlines())


def parse_pyproject(path: str, text: str) -> dict[str, Pin]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    project = data.get("project", {})
    specs = list(project.get("dependencies", []))
    for group in (project.get("optional-dependencies", {}), data.get("dependency-groups", {})):
        for members in group.values():
            specs.extend(member for member in members if isinstance(member, str))
    specs.extend(data.get("build-system", {}).get("requires", []))
    return parse_pip_specs(path, specs)


def parse_package_json(path: str, text: str) -> dict[str, Pin]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    pins: dict[str, Pin] = {}
    for key in NPM_DEPENDENCY_KEYS:
        for name, spec in (data.get(key) or {}).items():
            found = NPM_VERSION_RE.match(str(spec).strip())
            if found:
                pins[name] = Pin(ECOSYSTEM_NPM, path, name, found.group(1))
    return pins


def parse_actions(path: str, text: str) -> dict[str, Pin]:
    """Actions by `owner/repo[/path]`; the version is the comment tag when there is one."""
    pins: dict[str, Pin] = {}
    for line in text.splitlines():
        found = ACTION_USES_RE.match(line)
        if found:
            name, ref, tag = found.groups()
            pins[name] = Pin(ECOSYSTEM_ACTIONS, path, name, tag or ref)
    return pins


def parse_images_json(path: str, text: str) -> dict[str, Pin]:
    try:
        entries = json.loads(text).get("images", [])
    except (json.JSONDecodeError, AttributeError):
        return {}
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
        stage = DOCKER_STAGE_RE.search(line)
        if found:
            image, tag, digest = found.groups()
            if image != DOCKER_SCRATCH and image not in stages:
                pins[image] = Pin(ECOSYSTEM_IMAGE, path, image, tag or digest or "", NOTE_LISTED_ONLY)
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
            return (root / path).read_text(encoding=UTF8, errors="replace")
        except OSError:
            return ""
    return git(root, "show", f"{ref}:{path}", check=False)


def base_action_names(root: Path, base: str) -> set[str]:
    """Every action a `uses:` line names anywhere under .github at the base."""
    names: set[str] = set()
    out = git(root, "grep", "-h", "-E", r"uses:\s", base, "--", *ACTION_SEARCH_PATHS, check=False)
    for line in out.splitlines():
        found = ACTION_USES_RE.match(line)
        if found:
            names.add(found.group(1))
    return names


def new_pins(root: Path, base: str, head: str | None) -> list[Pin]:
    """The pins whose name the base did not have, per manifest the range changes."""
    found: list[Pin] = []
    known_actions: set[str] | None = None
    for path, status in sorted(changed_files(root, base, head).items()):
        parse = parser_for(path)
        if parse is None or status == GIT_DELETED_STATUS:
            continue
        before = parse(path, read_at(root, base, path)) if status != GIT_ADDED_STATUS else {}
        after = parse(path, read_at(root, head, path))
        new_manifest = status == GIT_ADDED_STATUS
        for name, pin in after.items():
            if name in before:
                continue
            if pin.ecosystem == ECOSYSTEM_ACTIONS:
                if known_actions is None:
                    known_actions = base_action_names(root, base)
                if name in known_actions:
                    continue
            if pin.note == NOTE_INDIRECT:
                if not new_manifest:
                    continue
                pin = Pin(pin.ecosystem, pin.path, pin.name, pin.version, f"{NOTE_INDIRECT}, {NOTE_NEW_MANIFEST}")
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


def http_json(url: str, headers: dict) -> object:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310 - fixed https hosts
        return json.loads(response.read().decode(UTF8))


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


def latest_gomod(pin: Pin, fetch: Fetch) -> Latest:
    data = fetch(GO_PROXY_URL.format(module=go_proxy_escape(pin.name)), {})
    return Latest(str(data["Version"]), parse_time(data.get("Time")))


def latest_pip(pin: Pin, fetch: Fetch) -> Latest:
    data = fetch(PYPI_URL.format(name=pin.name), {})
    version = str(data["info"]["version"])
    dated = []
    for release, files in data.get("releases", {}).items():
        uploaded = parse_time(files[0].get("upload_time_iso_8601")) if files else None
        if uploaded and not files[0].get("yanked"):
            dated.append((str(release), uploaded))
    return Latest(version, dict(dated).get(version), others=tuple(dated))


def latest_npm(pin: Pin, fetch: Fetch) -> Latest:
    data = fetch(NPM_URL.format(name=pin.name.replace(NPM_SCOPE_SEPARATOR, NPM_SCOPE_SEPARATOR_ESCAPED)), {})
    version = str(data["dist-tags"][NPM_LATEST_TAG])
    dated = []
    for release, when in data.get("time", {}).items():
        moment = parse_time(when)
        if moment and VERSION_NUMBER_RE.match(release):
            dated.append((str(release), moment))
    return Latest(version, dict(dated).get(version), others=tuple(dated))


def latest_action(pin: Pin, fetch: Fetch) -> Latest:
    repo = "/".join(pin.name.split("/")[:ACTION_REPO_SEGMENTS])
    token = os.environ.get(GITHUB_TOKEN_ENV)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = fetch(GITHUB_RELEASES_URL.format(repo=repo), headers)
    dated = []
    for release in data:
        moment = parse_time(release.get("published_at"))
        if moment and not release.get("draft") and not release.get("prerelease"):
            dated.append((str(release["tag_name"]), moment))
    newest = max(dated, key=lambda item: item[1])
    return Latest(newest[0], newest[1], others=tuple(dated))


LOOKUPS: dict[str, Callable[[Pin, Fetch], Latest]] = {
    ECOSYSTEM_GOMOD: latest_gomod,
    ECOSYSTEM_PIP: latest_pip,
    ECOSYSTEM_NPM: latest_npm,
    ECOSYSTEM_ACTIONS: latest_action,
}


def lookup(pin: Pin, fetch: Fetch) -> Latest:
    """The latest stable release of a pin; a failure is a reason, never an exception."""
    find = LOOKUPS.get(pin.ecosystem)
    if find is None:
        return Latest(error=REASON_NO_REGISTRY)
    try:
        return find(pin, fetch)
    except (OSError, urllib.error.URLError, KeyError, TypeError, ValueError, IndexError) as failure:
        return Latest(error=f"{type(failure).__name__}: {failure}"[:ERROR_TEXT_LIMIT])


# --- comparing ---------------------------------------------------------------


def version_key(version: str) -> tuple[int, ...]:
    """The numbers of a version, without build metadata or a commit hash, for ordering."""
    core = version.split(VERSION_BUILD_SEPARATOR, 1)[0]
    pseudo = GO_PSEUDO_VERSION_RE.search(core)
    if pseudo:
        core = core[: pseudo.start()] + "." + pseudo.group(1)
    return tuple(int(number) for number in VERSION_NUMBER_RE.findall(core))


def newest_outside_cooldown(pin: Pin, latest: Latest, now: datetime.datetime, cooldown_days: int) -> tuple[str, datetime.datetime] | None:
    """The newest stable release that is newer than the pin and older than the cooldown."""
    held = [
        (version, released)
        for version, released in latest.others
        if (now - released).days >= cooldown_days
        and not PRERELEASE_RE.search(version)
        and version_key(version) > version_key(pin.version)
    ]
    return max(held, key=lambda item: version_key(item[0])) if held else None


def same_version(left: str, right: str) -> bool:
    return left.lstrip("v") == right.lstrip("v")


def status_of(pin: Pin, latest: Latest, now: datetime.datetime, cooldown_days: int) -> tuple[str, str]:
    """(status, detail) for one pin against what its registry said."""
    if latest.error:
        return STATUS_NOT_CHECKED, latest.error
    if same_version(pin.version, latest.version):
        return STATUS_CURRENT, ""
    if PRERELEASE_RE.search(pin.version) or version_key(pin.version) > version_key(latest.version):
        return STATUS_AHEAD, f"latest stable is {latest.version}"
    if latest.released is None:
        return STATUS_BEHIND, f"latest stable is {latest.version}; {REASON_NO_RELEASE_DATE}"
    age = (now - latest.released).days
    day = latest.released.date().isoformat()
    if age < cooldown_days:
        older = newest_outside_cooldown(pin, latest, now, cooldown_days)
        if older:
            return STATUS_BEHIND, f"latest stable outside the cooldown is {older[0]} ({older[1].date().isoformat()})"
        if latest.others:
            return STATUS_COOLDOWN, f"{latest.version} is {age} days old ({day}); nothing older is newer than the pin"
        return STATUS_COOLDOWN, f"{latest.version} is {age} days old ({day}); an older release is not checked"
    return STATUS_BEHIND, f"latest stable is {latest.version} ({day})"


# --- output ------------------------------------------------------------------


def render(pins: list[Pin], directives: list[str], statuses: dict[Pin, tuple[str, str]] | None, span: str) -> str:
    """The report, in the form the pull request's Testing section carries."""
    if not pins and not directives:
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
    if statuses is not None:
        counts: dict[str, int] = {}
        for status, _ in statuses.values():
            counts[status] = counts.get(status, 0) + 1
        out.append("Summary: " + ", ".join(f"{count} {status}" for status, count in sorted(counts.items())))
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None, fetch: Fetch = http_json, now: datetime.datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO, help="the repository to read")
    parser.add_argument("--base", default=DEFAULT_BASE, help="the range starts at the merge base with this ref")
    parser.add_argument("--head", default=None, help="the end of the range; the working tree when not given")
    parser.add_argument("--exact-base", action="store_true", help="start at --base itself, not at the merge base")
    parser.add_argument("--latest", action="store_true", help="ask each registry for the latest stable release")
    parser.add_argument("--cooldown-days", type=int, default=COOLDOWN_DAYS, help="a newer release younger than this is not behind")
    args = parser.parse_args(argv)

    try:
        start = args.base if args.exact_base else git(args.root, "merge-base", args.base, args.head or GIT_HEAD).strip()
        pins = new_pins(args.root, start, args.head)
        directives = go_directive_mismatches(args.root, start, args.head)
    except GitError as failure:
        print(f"check_new_pins: {failure}", file=sys.stderr)
        return EXIT_GIT_ERROR

    statuses = None
    if args.latest:
        moment = now or datetime.datetime.now(datetime.timezone.utc)
        statuses = {pin: status_of(pin, lookup(pin, fetch), moment, args.cooldown_days) for pin in pins}
    span = f"{args.base}..{args.head or WORKING_TREE_LABEL}"
    sys.stdout.write(render(pins, directives, statuses, span))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
