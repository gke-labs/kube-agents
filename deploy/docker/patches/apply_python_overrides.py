#!/usr/bin/env python3
"""Read ``deploy/docker/python-security-overrides.txt`` for the image build.

``gates`` also reads ``deploy/docker/python-excluded-packages.txt``.

Run by ``deploy/docker/Dockerfile``, with the interpreter of Hermes' venv. The
override file raises Python packages past the version Hermes pins. The build
has to hold six things about it, and each is one subcommand here so that the
Dockerfile's shell holds none of the logic and the tests beside this file hold
all of it:

``plan OVERRIDES FREEZE``
    Print the lines to install: the ones whose package Hermes' venv holds.
    Fails on a line that is not ``name==version`` in the form ``uv pip freeze``
    prints, and on a line Hermes has reached or passed ("drop the line"). A
    line whose package the venv does not hold is not installed by name: it is
    for a dependency that a raised package adds, the install takes its version
    from the file as an override, and ``closed`` fails if nothing brought it.
    Versions are
    compared as PEP 440 versions, so a pre-release of the override's version is
    raised and an epoch is not read as a small number. No line at all is not an
    error: it is the file's end state, when Hermes has caught up with every fix,
    and the build then installs nothing.

``unfiltered OVERRIDES``
    Print the ``uv pip install`` options that take the file's packages out of
    uv's release-age filter. Hermes sets ``exclude-newer`` in its
    ``pyproject.toml``, and uv then refuses a release younger than that age,
    a line of this file included. A line is one exact version that a pull
    request names and a review reads, so the filter only stops a fix that is
    a few days old. The age gate that stays on a line is the cooldown of
    Dependabot (``.github/dependabot.yml``); a line a person raises has none.
    The options name the file's packages and no other, so a package the
    install resolves on its own stays filtered.

``closed OVERRIDES BEFORE AFTER``
    Compare the venv before and after the install. The packages that moved
    must be the file's lines and nothing else, each at its version. A raised
    package that pulls a newer dependency with it, or a dependency the venv
    did not hold, fails here until that dependency has a line, so the copied
    layer never depends on the day's newest release of something the file does
    not name. A line for a package the venv did not hold fails here when the
    install did not bring the package: a misspelt name, or a package that only
    this image installs.

``pins OVERRIDES HERMES_ROOT``
    Hermes compares installed versions with exact pins of its own, in
    ``tools/lazy_deps.py`` and in two Google helpers, and reports a feature as
    not installed when they differ. Lazy installs are off in this image, so a
    raised package would turn ``ensure("platform.slack")`` into
    ``FeatureUnavailable``. This rewrites each such pin to the override's
    version, so the gate still asks for one exact version: the one the image
    has. It then reads every Python file of the Hermes tree and fails on a pin
    of an overridden package it did not rewrite, which is how a pin table that
    a later Hermes adds stops the build.

``imports OVERRIDES HERMES_ROOT MODULE...``
    Import every top-level module of every overridden package, read from the
    installed metadata, and then the named Hermes modules. Nothing here names a
    package, so a new line is imported without an edit and a dropped line
    leaves no import behind.

``gates OVERRIDES HERMES_ROOT PIP_CHECK FREEZE EXCLUDED``
    The finished environment: every line is installed at its version; no
    package that Hermes' lazy-install table names is installed at a version
    the table refuses; the Google Chat helper finds its packages; and
    ``uv pip check`` reports nothing but hermes-agent's own pins on the file's
    packages, the conflicts listed in ``EXPECTED_CONFLICTS``, and the packages
    of ``EXCLUDED`` as requirements of hermes-agent that are not installed.
    ``EXCLUDED`` is ``deploy/docker/python-excluded-packages.txt``, the
    packages the image leaves out: one that is installed fails, and so does
    one that hermes-agent no longer reports as missing ("drop the line").

``at-least HAVE WANT``
    Exit 0 when version ``HAVE`` is ``WANT`` or newer and 1 when it is older,
    for the uv, Node and npm floors. A version that is not a PEP 440 version
    exits ``EXIT_UNREADABLE``, so a caller can tell "older" from "cannot say":
    the Node floor fails the build on it, and does not replace that Node.

Usage::

    python3 apply_python_overrides.py <subcommand> ...
"""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import re
import sys
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

PATCH_PREFIX = "python_overrides"

# One override line, as `uv pip freeze` prints a package: the normalized name
# (lower case, single hyphens) and a version.
OVERRIDE_LINE = re.compile(r"^(?P<name>[a-z0-9]+(?:-[a-z0-9]+)*)==(?P<version>[0-9][0-9a-z.!+]*)$")
COMMENT_PREFIX = "#"
# `uv pip freeze` prints an editable install (Hermes itself) as `-e <path>`.
FREEZE_EDITABLE_PREFIX = "-e "
FREEZE_SEPARATOR = "=="
NAME_SEPARATORS = re.compile(r"[-_.]+")

# The files that hold an exact pin of a package the override file raises,
# derived against v2026.9.14, and the name each binds its pins to. A file that
# is gone, or no longer binds the name, means Hermes moved the table.
PIN_TABLES = {
    "tools/lazy_deps.py": "LAZY_DEPS",
    "plugins/platforms/google_chat/oauth.py": "_REQUIRED_PACKAGES",
    "skills/productivity/google-workspace/scripts/setup.py": "REQUIRED_PACKAGES",
}
# A quoted exact pin: "name==1.2.3" or "Name[extra]==1.2.3".
PIN_LITERAL = re.compile(
    r"""(?P<quote>["'])(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?P<extras>\[[^\]"']*\])?"""
    r"""==(?P<version>[0-9][0-9A-Za-z.!+]*)(?P=quote)"""
)
PATCHED_MARKER = "kube-agents patch: exact pins raised to python-security-overrides.txt"
PIN_TRAILER = f"\n# {PATCHED_MARKER}\n"
# Directories of the Hermes tree whose Python is not Hermes' runtime source.
SCAN_SKIPPED_DIRS = frozenset({".venv", "node_modules", "tests", "__pycache__", ".git", "site-packages"})
PYTHON_SUFFIX = ".py"

LAZY_DEPS_MODULE = "tools.lazy_deps"
LAZY_DEPS_TABLE = "LAZY_DEPS"
LAZY_DEPS_PRESENT = "_installed_version"
LAZY_DEPS_SATISFIED = "_is_satisfied"
GOOGLE_CHAT_SIGN_IN_MODULE = "plugins.platforms.google_chat.oauth"
GOOGLE_CHAT_MISSING = "_missing_required_packages"

# `uv pip check` prints one line per conflict in one of these two forms.
PIP_CHECK_CONFLICT = re.compile(
    r"^The package `(?P<package>[^`]+)` requires `(?P<requirement>[^`]+)`, but `(?P<installed>[^`]+)` is installed$"
)
# A requirement that no installed package meets.
PIP_CHECK_MISSING = re.compile(
    r"^The package `(?P<package>[^`]+)` requires `(?P<requirement>[^`]+)`, but it's not installed$"
)
PIP_CHECK_PROBLEM_PREFIX = "The package `"
# One line of the excluded-packages file: a normalized name and nothing else.
EXCLUDED_LINE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# The package whose pins the override file is there to pass.
HERMES_DISTRIBUTION = "hermes-agent"
# Conflicts the image had before the override file: (package, requirement name).
# msal is a dependency of Hermes' Azure extra, and Hermes' own build raises
# cryptography past msal's ceiling.
EXPECTED_CONFLICTS = frozenset({("msal", "cryptography")})

EXIT_USAGE = 2
# `at-least` on a version it cannot read: not 0 (met) and not 1 (older).
EXIT_UNREADABLE = 3

# uv's per-package form of `exclude-newer`; the value turns the filter off for
# that one package (uv 0.13 reads it; the build holds uv at that floor).
UNFILTERED_OPTION = "--exclude-newer-package"
UNFILTERED_VALUE = "false"


def fail(detail: str) -> SystemExit:
    return SystemExit(f"{PATCH_PREFIX}: {detail}")


def canonical(name: str) -> str:
    """A distribution name as `uv pip freeze` prints it."""
    return NAME_SEPARATORS.sub("-", name).lower()


def version_of(text: str, *, what: str) -> Version:
    try:
        return Version(text)
    except InvalidVersion:
        raise fail(f"{what} is not a version: {text!r}")


def parse_overrides(text: str) -> dict[str, str]:
    """``{name: version}`` for the file, or SystemExit naming the bad line."""
    overrides: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(COMMENT_PREFIX):
            continue
        match = OVERRIDE_LINE.match(raw)
        if match is None:
            raise fail(f"not a name==version line as uv pip freeze prints it: {raw!r}")
        name, version = match["name"], match["version"]
        version_of(version, what=f"the version of {name}")
        if name in overrides:
            raise fail(f"{name} has two lines")
        overrides[name] = version
    return overrides


def parse_excluded(text: str) -> frozenset[str]:
    """The names of the excluded-packages file, or SystemExit naming the bad line."""
    excluded: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(COMMENT_PREFIX):
            continue
        if EXCLUDED_LINE.match(raw) is None:
            raise fail(f"not a package name as uv pip freeze prints it: {raw!r}")
        if raw in excluded:
            raise fail(f"{raw} has two lines")
        excluded.add(raw)
    return frozenset(excluded)


def parse_freeze(text: str) -> dict[str, str]:
    """``{name: version}`` for `uv pip freeze` output, without editable installs."""
    installed: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(COMMENT_PREFIX) or line.startswith(FREEZE_EDITABLE_PREFIX):
            continue
        name, separator, version = line.partition(FREEZE_SEPARATOR)
        if not separator:
            raise fail(f"not a name==version line in the freeze: {raw!r}")
        installed[canonical(name)] = version
    return installed


# -- plan ---------------------------------------------------------------------


def plan(overrides: dict[str, str], shipped: dict[str, str]) -> list[str]:
    """The lines to install, or SystemExit on a line that cannot be an upgrade.

    A line whose package the venv does not hold gives no spec: `closed` holds
    that a raised package brought it, at the line's version.
    """
    specs = []
    for name, wanted in overrides.items():
        have = shipped.get(name)
        if have is None:
            continue
        have_version = version_of(have, what=f"the installed version of {name}")
        wanted_version = version_of(wanted, what=f"the version of {name}")
        if have_version == wanted_version:
            raise fail(f"Hermes ships {name} {have}, the version the line {name}=={wanted} asks for: drop the line")
        if have_version > wanted_version:
            raise fail(f"Hermes ships {name} {have}, newer than the line {name}=={wanted}: drop the line")
        specs.append(f"{name}=={wanted}")
    return specs


# -- unfiltered ---------------------------------------------------------------


def unfiltered(overrides: dict[str, str]) -> list[str]:
    """The uv options that exempt each line's package from the release-age filter."""
    options = []
    for name in overrides:
        options += [UNFILTERED_OPTION, f"{name}={UNFILTERED_VALUE}"]
    return options


# -- closed -------------------------------------------------------------------


def closed(overrides: dict[str, str], before: dict[str, str], after: dict[str, str]) -> None:
    """SystemExit unless the install moved the file's packages and no other."""
    problems = []
    for name, wanted in overrides.items():
        have = after.get(name)
        if have is None and name not in before:
            problems.append(
                f"{name}=={wanted} names a package Hermes' venv does not hold, and no raised package brought it. "
                "A line raises a package Hermes ships, or names a dependency that a raised package adds; "
                "a package only this image installs is pinned where it is installed."
            )
        elif have is None or version_of(have, what=f"the installed version of {name}") != Version(wanted):
            problems.append(f"not at its override: {name}=={wanted} (installed: {have})")
    for name in sorted(set(before) | set(after)):
        if name in overrides or before.get(name) == after.get(name):
            continue
        problems.append(
            f"the install also moved {name}: {before.get(name)} -> {after.get(name)}. "
            f"Give it a line, so the file names every package it changes."
        )
    if problems:
        raise fail("\n  ".join(["the venv is not what the file says:", *problems]))


# -- pins ---------------------------------------------------------------------


def _rewrites(source: str, overrides: dict[str, str], *, where: str) -> dict[str, str]:
    """``{old literal: new literal}`` for the pins in ``source`` an override raises."""
    rewrites: dict[str, str] = {}
    for match in PIN_LITERAL.finditer(source):
        wanted = overrides.get(canonical(match["name"]))
        if wanted is None:
            continue
        pinned = version_of(match["version"], what=f"the pin of {match['name']} in {where}")
        wanted_version = Version(wanted)
        if pinned == wanted_version:
            continue
        if pinned > wanted_version:
            raise fail(
                f"{where} pins {match['name']}=={match['version']}, newer than the line "
                f"{canonical(match['name'])}=={wanted}: drop the line"
            )
        quote, extras = match["quote"], match["extras"] or ""
        rewrites[match[0]] = f"{quote}{match['name']}{extras}=={wanted}{quote}"
    return rewrites


def _python_files(root: Path):
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = sorted(d for d in subdirectories if d not in SCAN_SKIPPED_DIRS)
        for name in sorted(files):
            if name.endswith(PYTHON_SUFFIX):
                yield Path(directory) / name


def apply_pins(root: Path, overrides: dict[str, str]) -> None:
    """Rewrite Hermes' exact pins under ``root``, or raise SystemExit with the reason."""
    import patchlib

    for relative, table in PIN_TABLES.items():
        patch = patchlib.Patch(root, relative, prefix=PATCH_PREFIX)
        patch.refuse_if_patched(PATCHED_MARKER)
        if not re.search(rf"^{re.escape(table)}\b[^=\n]*=", patch.source, re.MULTILINE):
            raise fail(f"{relative} no longer binds {table}. {patchlib.DRIFT_NOTE}")
        rewrites = _rewrites(patch.source, overrides, where=relative)
        if not rewrites:
            continue
        total = 0
        for old, new in rewrites.items():
            count = patch.source.count(old)
            patch.substitute(old, new, label=old, expected=count)
            total += count
        patch.append(PIN_TRAILER)
        patch.commit(f"{total} pin(s) raised")

    strays = []
    for path in _python_files(root):
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        relative = path.relative_to(root).as_posix()
        for old in _rewrites(source, overrides, where=relative):
            strays.append(f"{relative}: {old}")
    if strays:
        raise fail(
            "\n  ".join(
                [
                    "an exact pin of an overridden package is outside the files this rewrites "
                    "(add the file to PIN_TABLES, after reading what compares the pin):",
                    *strays,
                ]
            )
        )


# -- imports ------------------------------------------------------------------


def import_names(overrides: dict[str, str]) -> list[str]:
    """The top-level modules the overridden packages install."""
    by_distribution: dict[str, set[str]] = {}
    for module, distributions in importlib.metadata.packages_distributions().items():
        for distribution in distributions:
            by_distribution.setdefault(canonical(distribution), set()).add(module)
    names = []
    for name in overrides:
        modules = sorted(m for m in by_distribution.get(name, ()) if m.isidentifier() and not m.startswith("_"))
        if not modules:
            raise fail(f"{name} installs no importable module, so its upgrade cannot be import-checked")
        names.extend(modules)
    return names


def import_all(overrides: dict[str, str], root: Path, modules: list[str]) -> None:
    sys.path.insert(0, str(root))
    for name in [*import_names(overrides), *modules]:
        try:
            importlib.import_module(name)
        except Exception as error:  # the build log needs the module's name
            raise fail(f"import {name} failed: {type(error).__name__}: {error}")


# -- gates --------------------------------------------------------------------


def hermes_missing(line: str) -> str | None:
    """The package a `uv pip check` line says hermes-agent requires and is not installed."""
    match = PIP_CHECK_MISSING.match(line.strip())
    if match is None or canonical(match["package"]) != HERMES_DISTRIBUTION:
        return None
    try:
        return canonical(Requirement(match["requirement"]).name)
    except InvalidRequirement:
        return None


def excluded_problems(pip_check: str, installed: dict[str, str], excluded: frozenset[str]) -> list[str]:
    """What the finished environment holds against the excluded-packages file."""
    problems = []
    missing = {hermes_missing(line) for line in pip_check.splitlines()}
    for name in sorted(excluded):
        if name in installed:
            problems.append(f"left out of the image and installed again: {name}=={installed[name]}")
        elif name not in missing:
            problems.append(
                f"{HERMES_DISTRIBUTION} does not report {name} as a missing requirement, "
                f"so nothing asks for it any more: drop the line"
            )
    return problems


def unexpected_conflicts(
    pip_check: str, overrides: dict[str, str], excluded: frozenset[str] = frozenset()
) -> list[str]:
    """The lines of `uv pip check` output that neither file explains."""
    unexpected = []
    for raw in pip_check.splitlines():
        line = raw.strip()
        if not line.startswith(PIP_CHECK_PROBLEM_PREFIX) or hermes_missing(line) in excluded:
            continue
        match = PIP_CHECK_CONFLICT.match(line)
        if match is None:
            unexpected.append(line)
            continue
        try:
            required = canonical(Requirement(match["requirement"]).name)
        except InvalidRequirement:
            unexpected.append(line)
            continue
        package = canonical(match["package"])
        if package == HERMES_DISTRIBUTION and required in overrides:
            continue
        if (package, required) in EXPECTED_CONFLICTS:
            continue
        unexpected.append(line)
    return unexpected


def refused_installed_pins(lazy_deps) -> list[str]:
    """Lazy-install specs whose package is installed at a version the spec refuses."""
    try:
        table = getattr(lazy_deps, LAZY_DEPS_TABLE)
        present = getattr(lazy_deps, LAZY_DEPS_PRESENT)
        satisfied = getattr(lazy_deps, LAZY_DEPS_SATISFIED)
    except AttributeError as error:
        raise fail(f"{LAZY_DEPS_MODULE} changed shape ({error}); re-derive the gate check before bumping Hermes")
    refused = []
    for feature in sorted(table):
        for spec in table[feature]:
            if present(spec) is not None and not satisfied(spec):
                refused.append(f"{feature}: {spec} (installed: {present(spec)})")
    return refused


def gates(
    overrides: dict[str, str],
    root: Path,
    pip_check: str,
    installed: dict[str, str],
    excluded: frozenset[str],
) -> None:
    problems = []
    for name, wanted in overrides.items():
        have = installed.get(name)
        if have is None or version_of(have, what=f"the installed version of {name}") != Version(wanted):
            problems.append(
                f"not installed at its override (a misspelt name, or a package the image no longer has): "
                f"{name}=={wanted} (installed: {have})"
            )
    problems.extend(f"uv pip check: {line}" for line in unexpected_conflicts(pip_check, overrides, excluded))
    problems.extend(f"excluded package: {line}" for line in excluded_problems(pip_check, installed, excluded))

    sys.path.insert(0, str(root))
    lazy_deps = importlib.import_module(LAZY_DEPS_MODULE)
    problems.extend(
        f"Hermes would report this feature as not installed: {line}" for line in refused_installed_pins(lazy_deps)
    )
    sign_in = importlib.import_module(GOOGLE_CHAT_SIGN_IN_MODULE)
    missing = getattr(sign_in, GOOGLE_CHAT_MISSING)()
    if missing:
        problems.append(f"the Google Chat sign-in helper would try to install: {', '.join(missing)}")
    if problems:
        raise fail(
            "\n  ".join(
                ["the finished environment is not what the override and excluded-packages files promise:", *problems]
            )
        )


# -- command line -------------------------------------------------------------


def _read(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return EXIT_USAGE
    command, arguments = argv[1], argv[2:]
    if command == "at-least" and len(arguments) == 2:
        try:
            have, want = (Version(text) for text in arguments)
        except InvalidVersion as error:
            print(f"{PATCH_PREFIX}: at-least cannot read a version: {error}", file=sys.stderr)
            return EXIT_UNREADABLE
        return 0 if have >= want else 1
    if not arguments:
        print(__doc__, file=sys.stderr)
        return EXIT_USAGE
    overrides = parse_overrides(_read(arguments[0]))
    if command == "plan" and len(arguments) == 2:
        specs = plan(overrides, parse_freeze(_read(arguments[1])))
        if not overrides:
            print(f"{PATCH_PREFIX}: the override file has no line, so no Python package is raised", file=sys.stderr)
        elif not specs:
            print(
                f"{PATCH_PREFIX}: no line of the override file names a package Hermes' venv holds, so no Python "
                "package is raised",
                file=sys.stderr,
            )
        else:
            print("\n".join(specs))
    elif command == "unfiltered" and len(arguments) == 1:
        print(" ".join(unfiltered(overrides)))
    elif command == "closed" and len(arguments) == 3:
        closed(overrides, parse_freeze(_read(arguments[1])), parse_freeze(_read(arguments[2])))
    elif command == "pins" and len(arguments) == 2:
        apply_pins(Path(arguments[1]), overrides)
    elif command == "imports" and len(arguments) >= 2:
        import_all(overrides, Path(arguments[1]), arguments[2:])
    elif command == "gates" and len(arguments) == 5:
        gates(
            overrides,
            Path(arguments[1]),
            _read(arguments[2]),
            parse_freeze(_read(arguments[3])),
            parse_excluded(_read(arguments[4])),
        )
    else:
        print(__doc__, file=sys.stderr)
        return EXIT_USAGE
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
