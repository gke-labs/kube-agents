#!/usr/bin/env python3
"""Third-party license notices and reciprocal source archives for Rust Cargo tools.

    cargo_notices.py save <cargo-lock> <out-dir> [--root-package NAME]
        [--exceptions FILE [--strict]] [--reciprocal-src-dir DIR]

Reads a Cargo.lock file, optionally walks its dependency graph from
`--root-package` so workspace-only benchmark/dev crates are excluded, downloads
each external crates.io `.crate` tarball verifying its exact SHA-256 checksum
from Cargo.lock, checks each crate's Cargo.toml SPDX license expression, and
writes collected license and notice files to `<out-dir>/third_party/<name>-<version>/`.

Each crate whose best available license is reciprocal (MPL-2.0) also has its
verified `.crate` source archive written to `--reciprocal-src-dir` (required
whenever any reciprocal crate is present). Any crate with a restricted-only or
unrecognized license fails the build.

Standard library only. Matches the exception and mode rules of python_notices.py
and npm_notices.py beside this file in hack/licenses/.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import hashlib
import http.client
import io
import os
import re
import shutil
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

ENCODING = "utf-8"
DECODE_ERRORS = "replace"
THIRD_PARTY_DIR = "third_party"
WORKSPACE_DIR = "workspace"
README_NAME = "README"
CARGO_TOML_NAME = "Cargo.toml"
CRATE_SUFFIX = ".crate"
TAR_READ_GZ_MODE = "r:gz"
REGISTRY_SOURCE_PREFIX = "registry+"
DEFAULT_CRATE_URL_TEMPLATE = "https://static.crates.io/crates/{name}/{name}-{version}.crate"
USER_AGENT_HEADER = "User-Agent"
HTTP_USER_AGENT = "kube-agents-cargo-notices/1.0"
HTTP_TIMEOUT_SECONDS = 30
MAX_DOWNLOAD_ATTEMPTS = 5
RETRY_BACKOFF_SECONDS = 0.75
MAX_WORKERS = 16
DIR_MODE = 0o755
FILE_MODE = 0o644
WORKSPACE_MANIFEST_FIELDS = 3
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMENT_PREFIX = "#"
EXCEPTION_VERSION_SEPARATOR = "=="
PATH_SEPARATORS = ("/", "\\")
PARENT_DIRECTORY = ".."

CLASS_PERMISSIVE = "permissive"
CLASS_RECIPROCAL = "reciprocal"
CLASS_DISALLOWED = "disallowed"

SPDX_LPAREN = "("
SPDX_RPAREN = ")"
SPDX_AND = "AND"
SPDX_OR = "OR"
SPDX_SLASH = "/"
SPDX_WITH = "WITH"
SPDX_OPERATORS = frozenset({SPDX_LPAREN, SPDX_RPAREN, SPDX_AND, SPDX_OR, SPDX_SLASH})
SPDX_DISJUNCTION_OPERATORS = frozenset({SPDX_OR, SPDX_SLASH})

COLLECTED_NAME = re.compile(
    r"^((un)?licen[cs]e|copying|copyright|notice|authors|patents)",
    re.IGNORECASE,
)
NOT_A_LICENSE_NAME = re.compile(r"^(notice|authors|contributors|patents)", re.IGNORECASE)
NOT_TEXT_SUFFIX = re.compile(
    r"\.(go|rs|s|c|h|js|cjs|mjs|ts|json|html|htm|css|xml|yml|yaml|toml)$",
    re.IGNORECASE,
)
SPDX_TOKEN_RE = re.compile(r"\(|\)|\bAND\b|\bOR\b|/|[^\s()/]+")

ALLOWED_PERMISSIVE_LICENSES = frozenset(
    {
        "0BSD",
        "Apache-2.0",
        "Apache-2.0 WITH LLVM-exception",
        "BSL-1.0",
        "BlueOak-1.0.0",
        "BoringSSL",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "CC0-1.0",
        "CDLA-Permissive-2.0",
        "ISC",
        "MIT",
        "MIT-0",
        "OpenSSL",
        "Unicode-3.0",
        "Unicode-DFS-2016",
        "Unlicense",
        "WTFPL",
        "Zlib",
    }
)
RECIPROCAL_LICENSES = frozenset({"MPL-2.0"})


class NoticesError(Exception):
    """A crate failed verification, license policy, or exception checks."""


def directory_name_fault(text: str) -> str | None:
    """Return why a crate name or version cannot form a safe output path, or None."""
    if not text or text == ".":
        return "is empty"
    if any(sep in text for sep in PATH_SEPARATORS):
        return "holds a path separator"
    if PARENT_DIRECTORY in text:
        return f"holds `{PARENT_DIRECTORY}`"
    return None


def tokenize_spdx(expression: str) -> list[str]:
    """Tokenize an SPDX license expression, keeping WITH exceptions attached."""
    raw = SPDX_TOKEN_RE.findall(expression.strip())
    tokens: list[str] = []
    idx = 0
    while idx < len(raw):
        tok = raw[idx]
        if (
            idx + 2 < len(raw)
            and raw[idx + 1] == SPDX_WITH
            and tok not in SPDX_OPERATORS
            and raw[idx + 2] not in SPDX_OPERATORS
        ):
            tokens.append(f"{tok} {SPDX_WITH} {raw[idx + 2]}")
            idx += 3
        else:
            tokens.append(tok)
            idx += 1
    return tokens


def evaluate_spdx(expression: str, allowed: frozenset[str]) -> bool:
    """Return True iff the SPDX expression can be satisfied using only `allowed`."""
    tokens = tokenize_spdx(expression)
    if not tokens:
        return False
    pos = 0

    def parse_or() -> bool:
        nonlocal pos
        result = parse_and()
        while pos < len(tokens) and tokens[pos] in SPDX_DISJUNCTION_OPERATORS:
            pos += 1
            right = parse_and()
            result = result or right
        return result

    def parse_and() -> bool:
        nonlocal pos
        result = parse_atom()
        while pos < len(tokens) and tokens[pos] == SPDX_AND:
            pos += 1
            right = parse_atom()
            result = result and right
        return result

    def parse_atom() -> bool:
        nonlocal pos
        if pos >= len(tokens):
            raise NoticesError(f"truncated SPDX expression: {expression!r}")
        tok = tokens[pos]
        if tok == SPDX_LPAREN:
            pos += 1
            val = parse_or()
            if pos >= len(tokens) or tokens[pos] != SPDX_RPAREN:
                raise NoticesError(f"unclosed '(' in SPDX expression: {expression!r}")
            pos += 1
            return val
        if tok in SPDX_OPERATORS:
            raise NoticesError(f"unexpected token {tok!r} in SPDX expression: {expression!r}")
        pos += 1
        return tok in allowed

    satisfied = parse_or()
    if pos != len(tokens):
        raise NoticesError(f"trailing tokens in SPDX expression: {expression!r}")
    return satisfied


def classify_license(expression: str) -> str:
    """Classify an SPDX license expression as permissive, reciprocal, or disallowed."""
    if not expression.strip():
        return CLASS_DISALLOWED
    if evaluate_spdx(expression, ALLOWED_PERMISSIVE_LICENSES):
        return CLASS_PERMISSIVE
    if evaluate_spdx(expression, ALLOWED_PERMISSIVE_LICENSES | RECIPROCAL_LICENSES):
        return CLASS_RECIPROCAL
    return CLASS_DISALLOWED


def load_reachable_crates(lock_path: Path, root_package: str | None) -> list[dict[str, str]]:
    """Parse Cargo.lock and return external crates (optionally reachable from root_package)."""
    doc = tomllib.loads(lock_path.read_text(encoding=ENCODING))
    packages = doc.get("package", [])
    by_name: dict[str, list[dict]] = collections.defaultdict(list)
    for pkg in packages:
        by_name[pkg["name"]].append(pkg)

    if root_package is not None:
        if root_package not in by_name:
            raise NoticesError(f"root package `{root_package}` not found in {lock_path}")
        reachable: set[tuple[str, str]] = set()
        queue: collections.deque[tuple[str, str]] = collections.deque(
            (root_package, p["version"]) for p in by_name[root_package]
        )
        while queue:
            name, ver = queue.popleft()
            if (name, ver) in reachable:
                continue
            reachable.add((name, ver))
            for pkg in by_name[name]:
                if pkg["version"] != ver:
                    continue
                for dep_spec in pkg.get("dependencies", []):
                    parts = dep_spec.split()
                    dep_name = parts[0]
                    dep_ver = parts[1] if len(parts) > 1 else None
                    for cand in by_name.get(dep_name, []):
                        if dep_ver is None or cand["version"] == dep_ver:
                            key = (cand["name"], cand["version"])
                            if key not in reachable:
                                queue.append(key)
        selected = [p for p in packages if (p["name"], p["version"]) in reachable]
    else:
        selected = list(packages)

    external: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for pkg in selected:
        source = pkg.get("source", "")
        if not source:
            continue
        name = pkg["name"]
        version = pkg["version"]
        if (name, version) in seen:
            continue
        seen.add((name, version))
        if not source.startswith(REGISTRY_SOURCE_PREFIX):
            raise NoticesError(
                f"external crate {name}=={version} has unsupported non-registry source {source!r}"
            )
        checksum = pkg.get("checksum", "")
        if not checksum:
            raise NoticesError(f"external crate {name}=={version} has no checksum in {lock_path}")
        for label, value in (("name", name), ("version", version)):
            fault = directory_name_fault(value)
            if fault is not None:
                raise NoticesError(f"crate {name}=={version}: {label} {fault}")
        external.append({"name": name, "version": version, "checksum": checksum})
    external.sort(key=lambda item: (item["name"], item["version"]))
    return external


def load_exceptions(path: Path) -> dict[tuple[str, str], list[Path]]:
    """Load `<crate>==<version> <path>` exception lines (allowing multiple files per crate)."""
    base = path.resolve().parent
    entries: dict[tuple[str, str], list[Path]] = collections.defaultdict(list)
    for lineno, raw in enumerate(path.read_text(encoding=ENCODING).splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(COMMENT_PREFIX):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or EXCEPTION_VERSION_SEPARATOR not in parts[0]:
            raise NoticesError(f"{path}:{lineno}: expected `<crate>==<version> <path>`")
        spec, target_str = parts
        name, version = spec.split(EXCEPTION_VERSION_SEPARATOR, 1)
        if not name or not version:
            raise NoticesError(f"{path}:{lineno}: empty crate name or version in `{spec}`")
        target = Path(target_str)
        if not target.is_absolute():
            target = (base / target).resolve()
        if not target.is_file() or not target.read_bytes().strip():
            raise NoticesError(f"{path}:{lineno}: exception file missing or empty: {target}")
        entries[(name, version)].append(target)
    return dict(entries)


def fetch_crate_tarball(url: str, expected_sha256: str) -> bytes:
    """Download a `.crate` tarball with retries and verify its SHA-256 checksum."""
    last_error: Exception | None = None
    for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers={USER_AGENT_HEADER: HTTP_USER_AGENT})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                data = resp.read()
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected_sha256:
                raise NoticesError(
                    f"SHA-256 mismatch for {url}: got {actual}, expected {expected_sha256}"
                )
            return data
        except NoticesError:
            raise
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < MAX_DOWNLOAD_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
    raise NoticesError(f"failed to download {url} after {MAX_DOWNLOAD_ATTEMPTS} attempts: {last_error}")


def safe_relative_member(member_name: str, expected_prefix: str) -> str | None:
    """Strip `<name>-<version>/` prefix and reject path traversal or absolute paths."""
    if not member_name.startswith(expected_prefix):
        return None
    rel = member_name[len(expected_prefix) :]
    pure = PurePosixPath(rel)
    if not rel or pure.is_absolute() or PARENT_DIRECTORY in pure.parts:
        return None
    return rel


def inspect_crate(crate: dict[str, str], url_template: str) -> dict:
    """Download, verify, and inspect one crate's Cargo.toml and license files."""
    name = crate["name"]
    version = crate["version"]
    url = url_template.format(name=name, version=version)
    data = fetch_crate_tarball(url, crate["checksum"])

    prefix = f"{name}-{version}/"
    license_expr = ""
    declared_license_file = ""
    root_collected: dict[str, bytes] = {}

    with tarfile.open(fileobj=io.BytesIO(data), mode=TAR_READ_GZ_MODE) as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            rel = safe_relative_member(member.name, prefix)
            if rel is None:
                continue
            if rel == CARGO_TOML_NAME:
                extracted = tf.extractfile(member)
                if extracted is not None:
                    cargo_toml = tomllib.loads(
                        extracted.read().decode(ENCODING, errors=DECODE_ERRORS)
                    )
                    pkg = cargo_toml.get("package", {})
                    license_expr = str(pkg.get("license", "")).strip()
                    declared_license_file = str(pkg.get("license-file", "")).strip()
            elif "/" not in rel and COLLECTED_NAME.match(rel) and not NOT_TEXT_SUFFIX.search(rel):
                extracted = tf.extractfile(member)
                if extracted is not None:
                    content = extracted.read()
                    if content.strip():
                        root_collected[rel] = content

        if declared_license_file:
            decl_pure = PurePosixPath(declared_license_file)
            norm_decl = str(decl_pure)
            if norm_decl and not decl_pure.is_absolute() and PARENT_DIRECTORY not in decl_pure.parts:
                try:
                    member = tf.getmember(f"{prefix}{norm_decl}")
                except KeyError:
                    member = None
                if member is not None and member.isfile():
                    extracted = tf.extractfile(member)
                    if extracted is not None:
                        content = extracted.read()
                        if content.strip():
                            root_collected[Path(norm_decl).name] = content

    classification = classify_license(license_expr)
    if classification == CLASS_DISALLOWED:
        raise NoticesError(
            f"crate {name}=={version} carries disallowed or missing SPDX license {license_expr!r}"
        )

    has_license_text = any(not NOT_A_LICENSE_NAME.match(fname) for fname in root_collected)
    return {
        "name": name,
        "version": version,
        "checksum": crate["checksum"],
        "license": license_expr,
        "classification": classification,
        "collected_files": root_collected,
        "has_license_text": has_license_text,
        "tarball_bytes": data if classification == CLASS_RECIPROCAL else None,
    }


def write_file_mode(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chmod(path, FILE_MODE)


def load_workspace_licenses(path: Path) -> list[tuple[str, str, str]]:
    """Load `<sha256> <repo-rel-path> <dest-rel-path>` workspace license entries."""
    entries: list[tuple[str, str, str]] = []
    seen_dests: set[str] = set()
    for lineno, raw in enumerate(path.read_text(encoding=ENCODING).splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(COMMENT_PREFIX):
            continue
        parts = line.split()
        if len(parts) != WORKSPACE_MANIFEST_FIELDS:
            raise NoticesError(f"{path}:{lineno}: expected `<sha256> <repo-path> <dest-path>`")
        sha, rel, dest = parts
        if not SHA256_RE.fullmatch(sha):
            raise NoticesError(f"{path}:{lineno}: invalid sha256 {sha!r}")
        for label, value in (("repo-path", rel), ("dest-path", dest)):
            pure = PurePosixPath(value)
            if not value or pure.is_absolute() or PARENT_DIRECTORY in pure.parts:
                raise NoticesError(f"{path}:{lineno}: unsafe {label} {value!r}")
        if dest in seen_dests:
            raise NoticesError(f"{path}:{lineno}: duplicate dest-path {dest!r}")
        seen_dests.add(dest)
        entries.append((sha, rel, dest))
    if not entries:
        raise NoticesError(f"{path}: no workspace license entries found")
    return entries


def save_notices(
    lock_path: Path,
    out_dir: Path,
    *,
    root_package: str | None,
    exceptions_path: Path | None,
    strict: bool,
    reciprocal_src_dir: Path | None,
    url_template: str,
    workspace_licenses_path: Path | None = None,
    workspace_base_url: str | None = None,
) -> tuple[int, int]:
    """Verify crates, validate exceptions before writing, and emit notices and reciprocal sources."""
    if strict and exceptions_path is None:
        raise NoticesError("--strict requires --exceptions")
    if (workspace_licenses_path is None) != (not workspace_base_url):
        raise NoticesError("--workspace-licenses and --workspace-base-url must be passed together")

    crates = load_reachable_crates(lock_path, root_package)
    if not crates:
        raise NoticesError(f"no external crates found in {lock_path}")

    exceptions = load_exceptions(exceptions_path) if exceptions_path else {}
    installed_by_name: dict[str, set[str]] = collections.defaultdict(set)
    for c in crates:
        installed_by_name[c["name"]].add(c["version"])

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        inspected = list(executor.map(lambda c: inspect_crate(c, url_template), crates))

    # Plan and validate all outputs before mutating out_dir or reciprocal_src_dir.
    planned_notices: list[tuple[str, dict[str, bytes]]] = []
    planned_reciprocal: list[tuple[str, str, str, str, bytes]] = []
    used_exceptions: set[tuple[str, str]] = set()

    for item in inspected:
        name = item["name"]
        version = item["version"]
        key = (name, version)
        files_to_write: dict[str, bytes] = dict(item["collected_files"])

        if item["has_license_text"]:
            if key in exceptions:
                raise NoticesError(
                    f"exception listed for {name}=={version}, but the crate already carries license files: "
                    f"{sorted(item['collected_files'])}"
                )
        else:
            if key not in exceptions:
                raise NoticesError(
                    f"crate {name}=={version} ({item['license']}) carries no license text file and has no exception"
                )
            used_exceptions.add(key)
            for exc_file in exceptions[key]:
                if exc_file.name in files_to_write:
                    raise NoticesError(
                        f"filename collision for {name}=={version}: {exc_file.name!r} already present"
                    )
                files_to_write[exc_file.name] = exc_file.read_bytes()

        planned_notices.append((f"{name}-{version}", files_to_write))

        if item["classification"] == CLASS_RECIPROCAL:
            if reciprocal_src_dir is None:
                raise NoticesError(
                    f"crate {name}=={version} is reciprocal ({item['license']}), but --reciprocal-src-dir was not given"
                )
            archive_name = f"{name}-{version}{CRATE_SUFFIX}"
            planned_reciprocal.append((name, version, item["license"], archive_name, item["tarball_bytes"]))

    for exc_name, exc_ver in sorted(exceptions):
        if (exc_name, exc_ver) in used_exceptions:
            continue
        if exc_name in installed_by_name:
            raise NoticesError(
                f"stale exception {exc_name}=={exc_ver}: lockfile holds version(s) "
                f"{sorted(installed_by_name[exc_name])}"
            )
        if strict:
            raise NoticesError(
                f"unused exception {exc_name}=={exc_ver} (--strict): crate not reachable in {lock_path}"
            )

    planned_workspace: list[tuple[str, bytes]] = []
    if workspace_licenses_path is not None and workspace_base_url:
        base_url = workspace_base_url.rstrip("/")
        ws_entries = load_workspace_licenses(workspace_licenses_path)
        for sha, rel, dest in ws_entries:
            content = fetch_crate_tarball(f"{base_url}/{rel}", sha)
            if not content.strip():
                raise NoticesError(f"workspace license {rel!r} is empty")
            planned_workspace.append((dest, content))

    # All checks passed: replace output directories cleanly.
    third_party_root = out_dir / THIRD_PARTY_DIR
    if third_party_root.exists():
        shutil.rmtree(third_party_root)
    third_party_root.mkdir(parents=True, exist_ok=True)

    for dir_name, files_to_write in planned_notices:
        crate_dir = third_party_root / dir_name
        crate_dir.mkdir(parents=True, exist_ok=True)
        for fname, content in sorted(files_to_write.items()):
            write_file_mode(crate_dir / fname, content)

    if workspace_licenses_path is not None:
        workspace_root = out_dir / WORKSPACE_DIR
        if workspace_root.exists():
            shutil.rmtree(workspace_root)
        workspace_root.mkdir(parents=True, exist_ok=True)
        for dest, content in planned_workspace:
            write_file_mode(workspace_root / dest, content)

    if reciprocal_src_dir is not None:
        if reciprocal_src_dir.exists():
            shutil.rmtree(reciprocal_src_dir)
        reciprocal_src_dir.mkdir(parents=True, exist_ok=True)
        for _, _, _, archive_name, raw_bytes in planned_reciprocal:
            write_file_mode(reciprocal_src_dir / archive_name, raw_bytes)

    readme_lines = [
        f"Third-party Rust crate license notices generated from {lock_path.name}.",
        "",
        "third_party/: license and notice files of each external crates.io dependency",
        f"resolved for {root_package or 'the workspace'}, named <crate>-<version>/.",
    ]
    if planned_reciprocal:
        readme_lines.extend(
            [
                "",
                "Reciprocal-licensed (MPL-2.0) crate source archives bundled in this image:",
            ]
        )
        for name, version, lic, archive_name, _ in planned_reciprocal:
            readme_lines.append(f"  - {name} {version} ({lic}): {archive_name}")
    write_file_mode(out_dir / README_NAME, ("\n".join(readme_lines) + "\n").encode(ENCODING))

    if reciprocal_src_dir is not None:
        if planned_reciprocal:
            src_readme_lines = [
                f"Reciprocal-licensed (MPL-2.0) Rust crate source archives for {root_package or 'this tool'}.",
                "",
                "Each .crate file is the SHA-256-verified source archive from crates.io matching Cargo.lock:",
            ]
            for name, version, lic, archive_name, _ in planned_reciprocal:
                src_readme_lines.append(f"  - {name} {version} ({lic}): {archive_name}")
        else:
            src_readme_lines = [
                f"No reciprocal-licensed (MPL-2.0) Rust crates are linked into {root_package or 'this tool'}.",
            ]
        write_file_mode(
            reciprocal_src_dir / README_NAME,
            ("\n".join(src_readme_lines) + "\n").encode(ENCODING),
        )

    for root_dir in [d for d in (out_dir, reciprocal_src_dir) if d is not None and d.exists()]:
        os.chmod(root_dir, DIR_MODE)
        for cur, dirs, files in os.walk(root_dir):
            cur_path = Path(cur)
            for d in dirs:
                os.chmod(cur_path / d, DIR_MODE)
            for f in files:
                os.chmod(cur_path / f, FILE_MODE)

    return len(inspected), len(planned_reciprocal)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    save_p = sub.add_parser("save", help="collect crate notices and reciprocal source archives")
    save_p.add_argument("cargo_lock", type=Path, help="path to verified Cargo.lock")
    save_p.add_argument("out_dir", type=Path, help="output directory for third_party/ and README")
    save_p.add_argument("--root-package", default=None, help="walk dependencies from this package")
    save_p.add_argument("--exceptions", type=Path, default=None, help="exceptions list file")
    save_p.add_argument("--strict", action="store_true", help="fail on unused exceptions (requires --exceptions)")
    save_p.add_argument(
        "--reciprocal-src-dir",
        type=Path,
        default=None,
        help="directory where verified .crate source archives of MPL-2.0 crates are written",
    )
    save_p.add_argument(
        "--crate-url-template",
        default=DEFAULT_CRATE_URL_TEMPLATE,
        help="URL template for crate tarballs (default: static.crates.io)",
    )
    save_p.add_argument(
        "--workspace-licenses",
        type=Path,
        default=None,
        help="manifest of `<sha256> <repo-path> <dest-path>` workspace crate licenses to verify and save under workspace/",
    )
    save_p.add_argument(
        "--workspace-base-url",
        default=None,
        help="base URL prepended to each `<repo-path>` in --workspace-licenses",
    )
    args = parser.parse_args(argv)
    try:
        total, reciprocal = save_notices(
            args.cargo_lock,
            args.out_dir,
            root_package=args.root_package,
            exceptions_path=args.exceptions,
            strict=args.strict,
            reciprocal_src_dir=args.reciprocal_src_dir,
            url_template=args.crate_url_template,
            workspace_licenses_path=args.workspace_licenses,
            workspace_base_url=args.workspace_base_url,
        )
    except NoticesError as exc:
        print(f"cargo_notices.py: {exc}", file=sys.stderr)
        return 1
    print(f"cargo_notices.py: collected {total} crate notices ({reciprocal} reciprocal source archives)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
