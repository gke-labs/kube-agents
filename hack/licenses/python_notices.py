#!/usr/bin/env python3
"""Third-party license notices for the Python packages an image ships.

    python_notices.py save <out-dir> [--site-packages DIR]... [--exceptions FILE [--strict]]

An image build runs this with the interpreter whose packages it ships, after
the last install and after an installer the image does not keep (pip) is gone.
For each installed distribution (a `*.dist-info` or `*.egg-info` entry of a
site-packages directory, at any depth, so a distribution that another one
vendors is one too) it copies the license files the distribution carries to
`<out-dir>/<name>-<version>/`:

- each file under `<dist-info>/licenses/`;
- each file a `License-File:` line of the metadata names;
- each file of the metadata directory itself with a license name (LICENSE,
  LICENCE, UNLICENSE, COPYING, COPYRIGHT) or a notice name (NOTICE, AUTHORS).

An empty file is not collected. The script fails, and so fails the build, when
a distribution has none of these that is a license text (a file with a notice
name is not one), unless a line of the exceptions file names the distribution,
its version and the file the image ships for it instead: its license text
from another place, or, where the project publishes no text, the file in which
it states its license. It also fails on:

- an exceptions line for a distribution that carries its own text, or whose
  file is missing or empty;
- an exceptions line for a version that is not installed, when another version
  of that distribution is: a line left from a bump;
- with `--strict`, an exceptions line for a distribution that is not
  installed at any version. Without it such a line is no fault, so that builds
  of different images can share one list. Two images that install different
  versions of one distribution cannot share a line for it;
- a metadata directory with no metadata file, name or version, and a name or
  version that would put its directory outside `<out-dir>`;
- two copies of one distribution and version whose license files differ.

`--site-packages` defaults to the purelib and platlib directories of the
interpreter that runs the script. It checks no license against an allowlist:
Python metadata states a license as free text, a classifier or an expression,
and no field is reliable enough to gate a build on.

Standard library only, and no version-specific syntax past Python 3.9: the
images run it with interpreters of different versions. npm_notices.py, beside
this file in hack/licenses, uses the same rules for npm packages.
"""

from __future__ import annotations

import argparse
import email.parser
import os
import re
import shutil
import sys
import sysconfig
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath

# A metadata directory of an installed distribution, and the file in it that
# holds the name, the version and the License-File lines.
METADATA_FILES = {".dist-info": "METADATA", ".egg-info": "PKG-INFO"}
# The metadata fields the script reads.
NAME_FIELD = "Name"
VERSION_FIELD = "Version"
LICENSE_FILE_FIELD = "License-File"
# How a metadata file and the lists are read. A byte that is not UTF-8 in a
# description must not stop the read of the headers above it.
ENCODING = "utf-8"
DECODE_ERRORS = "replace"
# The two site-packages directories of an interpreter, as sysconfig names them.
SITE_PACKAGES_KEYS = ("purelib", "platlib")
# Where a wheel built to PEP 639 puts its license files.
LICENSES_SUBDIR = "licenses"
# A file of the metadata directory that is collected by its name alone.
COLLECTED_NAME = re.compile(r"^(un)?licen[cs]e|^copying|^copyright|^notice|^authors", re.IGNORECASE)
# A collected file that is not a license text: a distribution with these only
# still has no license in the image.
NOT_A_LICENSE_NAME = re.compile(r"^(notice|authors|contributors)", re.IGNORECASE)
# PEP 503: runs of `-`, `_` and `.` in a name are one `-`, and case is not significant.
NAME_SEPARATORS = re.compile(r"[-_.]+")
# What a name or a version may not hold: it becomes a directory name under the output directory.
PATH_SEPARATORS = ("/", "\\")
PARENT_DIRECTORY = ".."
#: What follows a directory in a relative output path (a POSIX path).
PATH_PREFIX_END = "/"
COMMENT_PREFIX = "#"
# Between the name and the version of an exceptions line.
EXCEPTION_VERSION_SEPARATOR = "=="
# What the images' notices are readable as: root's files, read by any user.
FILE_MODE = 0o644
DIR_MODE = 0o755
README_NAME = "README"
README_TEXT = """\
License and notice files of the Python packages in this image, one directory
for each installed distribution, named <distribution>-<version>. Each file is
the one the distribution carries in its own metadata; a distribution that
carries none has the file that the image build's exceptions list names for it.
"""


class NoticesError(Exception):
    """A package has no license text, or the exceptions file is wrong."""


def normalize(name: str) -> str:
    return NAME_SEPARATORS.sub("-", name).lower()


def directory_name_fault(text: str) -> str | None:
    """Why a name or a version cannot be part of a directory name under the output directory, or None."""
    if not text or text == ".":
        return "is empty"
    if any(separator in text for separator in PATH_SEPARATORS):
        return "holds a path separator"
    if PARENT_DIRECTORY in text:
        return f"holds `{PARENT_DIRECTORY}`"
    return None


def is_text(path: Path) -> bool:
    """A file with something in it: an empty file states no license."""
    return path.is_file() and path.stat().st_size > 0


class Distribution:
    def __init__(self, metadata_dir: Path) -> None:
        self.where = metadata_dir
        source = metadata_dir / METADATA_FILES[metadata_dir.suffix] if metadata_dir.is_dir() else metadata_dir
        if not source.is_file():
            raise NoticesError(f"{metadata_dir}: no {source.name} file, so the distribution has no name and no version")
        headers = email.parser.Parser().parsestr(source.read_text(encoding=ENCODING, errors=DECODE_ERRORS), headersonly=True)
        if not headers.get(NAME_FIELD) or not headers.get(VERSION_FIELD):
            raise NoticesError(f"{source}: no {NAME_FIELD} or {VERSION_FIELD} in the metadata")
        self.name = normalize(headers[NAME_FIELD].strip())
        self.version = headers[VERSION_FIELD].strip()
        for field, value in ((NAME_FIELD, self.name), (VERSION_FIELD, self.version)):
            fault = directory_name_fault(value)
            if fault:
                raise NoticesError(f"{source}: the {field} {value!r} {fault}")
        self.declared = [value.strip() for value in headers.get_all(LICENSE_FILE_FIELD) or []]

    @property
    def label(self) -> str:
        return f"{self.name}-{self.version}"

    def license_files(self) -> dict[str, Path]:
        """The files to copy, by the path each takes under the distribution's output directory."""
        found: dict[str, Path] = {}
        if not self.where.is_dir():
            return found
        licenses = self.where / LICENSES_SUBDIR
        if licenses.is_dir():
            for path in sorted(licenses.rglob("*")):
                if is_text(path):
                    found[path.relative_to(licenses).as_posix()] = path
        for declared in self.declared:
            relative = PurePosixPath(declared)
            # A line that is absolute or climbs is not a file of this distribution.
            if relative.is_absolute() or PARENT_DIRECTORY in relative.parts:
                continue
            for base in (licenses, self.where):
                if is_text(base / relative):
                    found.setdefault(relative.as_posix(), base / relative)
                    break
        for path in sorted(self.where.iterdir()):
            if is_text(path) and COLLECTED_NAME.match(path.name):
                found.setdefault(path.name, path)
        return found


def has_license_text(files: dict[str, Path]) -> bool:
    return any(not NOT_A_LICENSE_NAME.match(Path(name).name) for name in files)


def distributions(site_packages: list[Path]) -> list[Distribution]:
    """Each distribution of the directories, at any depth: one that another vendors ships too."""
    found = []
    for directory in site_packages:
        if not directory.is_dir():
            raise NoticesError(f"{directory}: not a directory")
        for parent, subdirectories, files in os.walk(directory):
            metadata = sorted(name for name in [*subdirectories, *files] if Path(name).suffix in METADATA_FILES)
            found.extend(Distribution(Path(parent) / name) for name in metadata)
            # A metadata directory holds no other distribution.
            subdirectories[:] = sorted(name for name in subdirectories if name not in metadata)
    return found


class ExceptionLine:
    def __init__(self, version: str, text: Path) -> None:
        self.version = version
        self.text = text


def read_exceptions(
    path: Path | None, normalized: Callable[[str], str] = normalize, separator: str = EXCEPTION_VERSION_SEPARATOR
) -> dict[tuple[str, str], ExceptionLine]:
    """`<name><separator><version> <path>` lines, by name and version: two versions of one name can each have a line.

    The path is absolute (a file of the image) or relative to the list.
    """
    exceptions: dict[tuple[str, str], ExceptionLine] = {}
    if path is None:
        return exceptions
    if not path.is_file():
        raise NoticesError(f"{path}: the exceptions file is not there")
    for number, line in enumerate(path.read_text(encoding=ENCODING).splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith(COMMENT_PREFIX):
            continue
        fields = line.split()
        name, found, version = fields[0].rpartition(separator)
        if len(fields) != 2 or not found or not name or not version:
            raise NoticesError(f"{path}:{number}: expected `<name>{separator}<version> <path of the file to ship>`")
        name = normalized(name)
        if (name, version) in exceptions:
            raise NoticesError(f"{path}:{number}: a second line for {name}{separator}{version}")
        exceptions[(name, version)] = ExceptionLine(version, path.parent / fields[1])
    return exceptions


def plan(
    packages: Iterable,
    exceptions_path: Path | None,
    exceptions: dict[tuple[str, str], ExceptionLine],
    strict: bool,
    searched: str,
) -> dict[str, dict[str, Path]]:
    """The files to write for each package, by its label; every fault of the packages and the list in one error.

    A package has `name`, `version`, `label`, `where` and `license_files()`.
    """
    faults: list[str] = []
    planned: dict[str, dict[str, Path]] = {}
    packages = list(packages)
    installed = {(package.name, package.version) for package in packages}
    # The lines no installed package takes, by name; `reported` holds the ones a package's own fault names.
    unclaimed: dict[str, list[str]] = {}
    for name, version in sorted(set(exceptions) - installed):
        unclaimed.setdefault(name, []).append(version)
    reported: set[str] = set()
    for package in packages:
        files = package.license_files()
        exception = exceptions.get((package.name, package.version))
        if has_license_text(files):
            if exception is not None:
                faults.append(f"{package.label} carries its own license text; remove its line from {exceptions_path}")
        elif exception is not None and not is_text(exception.text):
            faults.append(f"{package.label}: the file its exceptions line names is missing or empty: {exception.text}")
        elif exception is not None:
            files[exception.text.name] = exception.text
        elif package.name in unclaimed:
            reported.add(package.name)
            faults.append(
                f"{package.label}: its line in {exceptions_path} is for version {', '.join(unclaimed[package.name])}; "
                "check that the file it names is still right for this version, then move the line"
            )
        else:
            faults.append(
                f"{package.label} ({package.where}) carries no license text; "
                "add a line for it to the exceptions file, with where its text is"
            )
        kept = planned.setdefault(package.label, {})
        for relative, source in files.items():
            # Two copies of one version may ship: the notices hold one of each file, and the copies must agree on it.
            if relative in kept and kept[relative].read_bytes() != source.read_bytes():
                faults.append(f"two copies of {package.label} carry a different {relative}: {kept[relative]} and {source}")
            kept.setdefault(relative, source)
    for label, kept in planned.items():
        for relative in sorted(kept):
            # One output path cannot be a file and the directory of another file.
            inside = sorted(other for other in kept if other.startswith(relative + PATH_PREFIX_END))
            if inside:
                faults.append(f"{label}: {relative} is a license file, and also the directory of {inside[0]}")
    installed_names = {name for name, _ in installed}
    for name, versions in sorted(unclaimed.items()):
        if name in reported:
            continue
        if name in installed_names:
            # Another version of the name is installed: the line is left from a bump, whatever --strict says.
            for version in versions:
                faults.append(f"{exceptions_path} has a line for {name} at version {version}, which is not installed; remove the line")
        elif strict:
            faults.append(f"{exceptions_path} has a line for {name}, which is not installed; remove the line")
    if not planned:
        faults.append(f"no package in {searched}")
    if faults:
        raise NoticesError("\n".join(faults))
    return planned



def write(out: Path, planned: dict[str, dict[str, Path]], readme_name: str, readme_text: str) -> None:
    """Copy each label's files under `out`, with a README, as files any user can read."""
    root = out.resolve()
    targets = {out / label / relative: source for label, files in planned.items() for relative, source in files.items()}
    for target in targets:
        # The last check on a path that a package's own metadata made, before the first write.
        if root not in target.resolve().parents:
            raise NoticesError(f"{target} is outside {out}; nothing was written")
    out.mkdir(parents=True, exist_ok=True)
    out.chmod(DIR_MODE)
    for target, source in targets.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(FILE_MODE)
    for directory in out.rglob("*"):
        if directory.is_dir():
            directory.chmod(DIR_MODE)
    (out / readme_name).write_text(readme_text, encoding=ENCODING)
    (out / readme_name).chmod(FILE_MODE)


def save(out: Path, site_packages: list[Path], exceptions_path: Path | None, strict: bool = False) -> int:
    """Write the notices; return how many distributions they cover."""
    searched = ", ".join(str(directory) for directory in site_packages)
    planned = plan(distributions(site_packages), exceptions_path, read_exceptions(exceptions_path), strict, searched)
    write(out, planned, README_NAME, README_TEXT)
    return len(planned)


def default_site_packages() -> list[Path]:
    paths = sysconfig.get_paths()
    return sorted({Path(paths[key]) for key in SITE_PACKAGES_KEYS})


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    save_parser = commands.add_parser("save", help="copy each installed distribution's license files to a directory")
    save_parser.add_argument("out", type=Path)
    save_parser.add_argument("--site-packages", type=Path, action="append", help="default: this interpreter's")
    save_parser.add_argument("--exceptions", type=Path, help="distributions that carry no license text, and the file to ship for each")
    save_parser.add_argument("--strict", action="store_true", help="fail on an exceptions line for a distribution that is not installed")
    args = parser.parse_args(argv)
    if args.strict and args.exceptions is None:
        parser.error("--strict needs --exceptions")
    try:
        count = save(args.out, args.site_packages or default_site_packages(), args.exceptions, args.strict)
    except NoticesError as error:
        print(f"python_notices.py: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        # A file the plan named could not be read or written; the output directory may hold a part of the notices.
        print(f"python_notices.py: {error}; the notices are not complete", file=sys.stderr)
        return 1
    print(f"python_notices.py: license files of {count} distributions in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
