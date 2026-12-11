#!/usr/bin/env python3
"""Third-party license notices for the npm packages an image ships.

    npm_notices.py save <out-dir> [--tree DIR]... [--bundle FILE]... [--exceptions FILE [--strict]]

An image build runs this for the npm packages whose code it ships, and copies
each package's license files to `<out-dir>/<name>@<version>/` (a scoped
package's to `<out-dir>/@<scope>/<name>@<version>/`):

- `--tree` names a `node_modules` directory that ships as it is: every package
  in it is collected (`<name>` and `@<scope>/<name>`), and every package in
  the `node_modules` directory of a collected package, at any depth;
- `--bundle` names a JavaScript file that esbuild wrote, which holds the code
  of the packages it bundled. esbuild marks where each module starts with a
  `// node_modules/<package>/<file>` comment, and the packages those comments
  name are collected from the `node_modules` directories beside or above the
  bundle. A bundle is read before the build prunes the packages it holds.

The limit of a tree: a package that another package keeps at some other place
in its own files (`vendor/inner/package.json`, `deps/node_modules/deep`) is
not seen, and neither is code that a package copied into its own files.

A package's license files are the files of its own directory whose name starts
with a license name (LICENSE, LICENCE, UNLICENSE, COPYING, COPYRIGHT) or a
notice name (NOTICE, AUTHORS), whatever follows it (`LICENSE-MIT`,
`LICENSE.APACHE2`, `COPYING.LESSER`, `license.md`), unless the extension is
one of code or data (`.js`, `.ts`, `.json` and the like): `license.js` is
code. A file that is empty or holds white space only is not collected. The
script fails, and so fails the build, on a package with no license text, unless a
line of the exceptions file names the package, its version and the file the
image ships for it instead. That file is the package's license text from
another place, or, where the project publishes no text at all, the file in
which it states its license; the list says which, line by line. The script
also fails on:

- what python_notices.py refuses in an exceptions file, which it reads by name
  and version, so two versions of one package can each have a line: a file
  that is not there; a line for a package that carries its own text, or whose
  file is missing or empty; a line for a version this run does not collect,
  when it collects another version of that package (a line left from a bump);
  and, with `--strict`, a line for a package this run collects at no version;
- a package with no readable `package.json`, name or version, and a name or
  version that would put its directory outside `<out-dir>`;
- in a tree: a directory where a package goes that has no `package.json`, and
  a hidden directory other than `.bin` that holds a `node_modules` (a package
  store such as pnpm's `.pnpm`), which the script does not read. Any other
  hidden entry (`.bin`, `.package-lock.json`) is no package and is skipped;
- bundles that together name no package, a bundle that names a package that
  is not on disk, and a module comment that names no package.

It may run more than once into one `<out-dir>`. Each run checks the
exceptions file against the packages of that run only, so the runs that read
one list must each collect every version the list names of a package they
collect.

Standard library only. It loads the shared rules from python_notices.py, which
sits beside it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import python_notices
from python_notices import NoticesError

PACKAGE_JSON = "package.json"
NAME_KEY = "name"
VERSION_KEY = "version"
NODE_MODULES = "node_modules"
SCOPE_PREFIX = "@"
NAME_SEPARATOR = "/"
# How many parts a name has: `<name>`, or `@<scope>/<name>`.
SCOPED_NAME_PARTS = 2
# Between the name and the version, in a notices directory and in an exceptions line.
VERSION_SEPARATOR = "@"
# An entry of node_modules that is no package: `.bin`, `.package-lock.json`.
HIDDEN_PREFIX = "."
# The hidden directory npm writes: links to the programs of the packages, and never a package.
BIN_DIRECTORY = ".bin"
# The extensions, lower case, of a file that is code or data whatever its name: `license.js`, `licenses.json`.
NOT_TEXT_SUFFIXES = frozenset(
    {".js", ".cjs", ".mjs", ".jsx", ".ts", ".cts", ".mts", ".tsx", ".json", ".json5", ".map", ".flow", ".node", ".wasm", ".html", ".htm", ".css", ".xml", ".yml", ".yaml"}
)
# The comment esbuild writes above each module of a bundle; the path is from the directory the build ran in.
BUNDLED_MODULE = re.compile(r"^\s*// ((?:\.\./)*node_modules/\S+)$", re.MULTILINE)
README_NAME = "README"
README_TEXT = """\
License and notice files of the npm packages in this image, one directory for
each package, named <package>@<version>. Each file is the one the package
carries in its own directory; a package that carries none has the file that the
image build's exceptions list names for it.
"""


def unchanged(name: str) -> str:
    """npm names are compared as written: `lodash.merge` and `lodash-merge` are two packages."""
    return name


def name_fault(name: str) -> str | None:
    """Why a package name cannot be a path under the output directory, or None."""
    parts = name.split(NAME_SEPARATOR)
    scoped = len(parts) == SCOPED_NAME_PARTS and parts[0].startswith(SCOPE_PREFIX)
    if len(parts) != 1 and not scoped:
        return "is not `<name>` or `@<scope>/<name>`"
    return next((fault for fault in map(python_notices.directory_name_fault, parts) if fault), None)


class Package:
    def __init__(self, directory: Path) -> None:
        self.where = directory
        try:
            manifest = json.loads((directory / PACKAGE_JSON).read_text(encoding=python_notices.ENCODING))
        except (OSError, ValueError) as error:
            raise NoticesError(f"{directory}: no readable {PACKAGE_JSON}: {error}") from error
        if not isinstance(manifest, dict) or not manifest.get(NAME_KEY) or not manifest.get(VERSION_KEY):
            raise NoticesError(f"{directory / PACKAGE_JSON}: no name or version")
        self.name = str(manifest[NAME_KEY])
        self.version = str(manifest[VERSION_KEY])
        for field, fault in ((NAME_KEY, name_fault(self.name)), (VERSION_KEY, python_notices.directory_name_fault(self.version))):
            if fault:
                raise NoticesError(f"{directory / PACKAGE_JSON}: the {field} {manifest[field]!r} {fault}")

    @property
    def label(self) -> str:
        return f"{self.name}{VERSION_SEPARATOR}{self.version}"

    def license_files(self) -> dict[str, Path]:
        return {
            path.name: path
            for path in sorted(self.where.iterdir())
            if python_notices.COLLECTED_NAME.match(path.name)
            and path.suffix.lower() not in NOT_TEXT_SUFFIXES
            and python_notices.is_text(path)
            # White space only states no license.
            and path.read_bytes().strip()
        }


def package_directories(node_modules: Path) -> list[Path]:
    """Each package directory of a node_modules tree: `<name>` or `@<scope>/<name>`, and those in the node_modules of each.

    Fails on a directory where a package goes that has no package.json, and on a
    hidden directory, other than `.bin`, that holds a node_modules: both would be
    code the tree ships and the notices miss.
    """
    found: list[Path] = []
    if not node_modules.is_dir():
        return found
    for entry in sorted(node_modules.iterdir()):
        if not entry.is_dir():
            continue
        scope = entry.name.startswith(SCOPE_PREFIX)
        for candidate in sorted(entry.iterdir()) if scope else [entry]:
            if not candidate.is_dir():
                continue
            if candidate.name.startswith(HIDDEN_PREFIX):
                if candidate.name != BIN_DIRECTORY and any(path.is_dir() for path in candidate.rglob(NODE_MODULES)):
                    raise NoticesError(f"{candidate}: a hidden directory that holds a {NODE_MODULES}, which the script does not read")
                continue
            if not (candidate / PACKAGE_JSON).is_file():
                raise NoticesError(f"{candidate}: a package directory with no {PACKAGE_JSON}")
            found.append(candidate)
            found.extend(package_directories(candidate / NODE_MODULES))
    return found


def bundled_package_directories(bundle: Path) -> list[Path]:
    """The directory of each package the bundle's module comments name."""
    relative: set[str] = set()
    for path in BUNDLED_MODULE.findall(bundle.read_text(encoding=python_notices.ENCODING, errors=python_notices.DECODE_ERRORS)):
        parts = path.split(NAME_SEPARATOR)
        last = len(parts) - 1 - parts[::-1].index(NODE_MODULES)
        # The package's own parts, then at least one part for the module's file.
        length = SCOPED_NAME_PARTS if parts[last + 1 : last + 2] and parts[last + 1].startswith(SCOPE_PREFIX) else 1
        if len(parts) <= last + 1 + length or not all(parts[last + 1 :]):
            raise NoticesError(f"{bundle}: the module comment `// {path}` names no file of a package")
        relative.add(NAME_SEPARATOR.join(parts[: last + 1 + length]))
    found = []
    for path in sorted(relative):
        for root in bundle.resolve().parents:
            if (root / path / PACKAGE_JSON).is_file():
                found.append(root / path)
                break
        else:
            raise NoticesError(f"{bundle} holds code of {path}, which is not on disk beside or above it")
    return found


def save(out: Path, trees: list[Path], bundles: list[Path], exceptions_path: Path | None, strict: bool = False) -> int:
    """Write the notices; return how many packages they cover."""
    exceptions = python_notices.read_exceptions(exceptions_path, unchanged, VERSION_SEPARATOR)
    directories: list[Path] = []
    for tree in trees:
        if not tree.is_dir():
            raise NoticesError(f"{tree}: not a directory")
        directories.extend(package_directories(tree))
    bundled = [directory for bundle in bundles for directory in bundled_package_directories(bundle)]
    if bundles and not bundled:
        names = ", ".join(str(bundle) for bundle in bundles)
        raise NoticesError(f"{names}: no `// node_modules/...` comment; is it an esbuild bundle that is not minified?")
    directories.extend(bundled)
    searched = ", ".join(str(path) for path in [*trees, *bundles])
    planned = python_notices.plan([Package(directory) for directory in directories], exceptions_path, exceptions, strict, searched)
    python_notices.write(out, planned, README_NAME, README_TEXT)
    return len(planned)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    save_parser = commands.add_parser("save", help="copy each shipped package's license files to a directory")
    save_parser.add_argument("out", type=Path)
    save_parser.add_argument("--tree", type=Path, action="append", default=[], help="a node_modules directory that ships")
    save_parser.add_argument("--bundle", type=Path, action="append", default=[], help="an esbuild bundle that ships")
    save_parser.add_argument("--exceptions", type=Path, help="packages that carry no license text, and the file to ship for each")
    save_parser.add_argument("--strict", action="store_true", help="fail on an exceptions line for a package that this run does not collect")
    args = parser.parse_args(argv)
    if not args.tree and not args.bundle:
        parser.error("name a --tree or a --bundle")
    if args.strict and args.exceptions is None:
        parser.error("--strict needs --exceptions")
    try:
        count = save(args.out, args.tree, args.bundle, args.exceptions, args.strict)
    except NoticesError as error:
        print(f"npm_notices.py: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        # A file the plan named could not be read or written; the output directory may hold a part of the notices.
        print(f"npm_notices.py: {error}; the notices are not complete", file=sys.stderr)
        return 1
    except ValueError as error:
        # A name or a version with a NUL byte, which no path takes, or an exceptions file that is not UTF-8.
        print(f"npm_notices.py: a name, a version or the exceptions file is not text the script can use: {error}", file=sys.stderr)
        return 1
    print(f"npm_notices.py: license files of {count} packages in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
