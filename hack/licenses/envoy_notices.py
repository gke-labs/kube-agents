#!/usr/bin/env python3
"""Generate and verify third-party C++ license notices for Envoy.

    envoy_notices.py generate --version v1.39.6 --out hack/licenses/envoy
    envoy_notices.py check --envoy-version v1.39.6@sha256:... --dir hack/licenses/envoy

`generate` downloads `bazel/deps.yaml`, `api/bazel/deps.yaml`,
`bazel/repository_locations.bzl`, and `api/bazel/repository_locations.bzl` from
`envoyproxy/envoy` at the release tag, selects the runtime libraries and API
proto definitions linked into the standard non-contrib Envoy release binary,
downloads each dependency's pinned upstream archive verifying its SHA-256 digest
from `repository_locations.bzl`, extracts its license and notice files into
`<out>/third_party/<dep>/`, scans all extracted texts for disallowed copyleft
licenses, and writes `<out>/MANIFEST.json` and `<out>/README`.

`check` runs offline (in Docker builds and unit tests) and verifies that
`MANIFEST.json` matches the tag half of `--envoy-version`, no symlinks or
unlisted files exist under `third_party/`, every listed file stays inside
`notices_dir`, matches its recorded SHA-256 digest, and passes the forbidden
copyleft license scan.

Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

ENCODING = "utf-8"
DECODE_ERRORS = "replace"
ENVOY_RAW_URL_TEMPLATE = "https://raw.githubusercontent.com/envoyproxy/envoy/{tag}/{path}"
DEPS_YAML_PATH = "bazel/deps.yaml"
API_DEPS_YAML_PATH = "api/bazel/deps.yaml"
MAIN_LOCATIONS_PATH = "bazel/repository_locations.bzl"
API_LOCATIONS_PATH = "api/bazel/repository_locations.bzl"
DEPENDENCY_IMPORTS_PATH = "bazel/dependency_imports.bzl"
RUST_RAW_URL_TEMPLATE = "https://raw.githubusercontent.com/rust-lang/rust/{version}/{path}"
CRATE_URL_TEMPLATE = "https://static.crates.io/crates/{name}/{name}-{version}.crate"
RUST_STDLIB_DEP = "rust_stdlib"
RUST_STDLIB_LICENSE = "Apache-2.0 OR MIT"
RUST_STDLIB_ROOT_FILES = ("COPYRIGHT", "LICENSE-APACHE", "LICENSE-MIT")
RUST_STDLIB_LOCK_PATH = "library/Cargo.lock"
RUST_STDLIB_LINUX_CRATES = frozenset(
    {
        "addr2line",
        "adler2",
        "cfg-if",
        "compiler_builtins",
        "gimli",
        "hashbrown",
        "libc",
        "memchr",
        "miniz_oxide",
        "object",
        "rand",
        "rand_core",
        "rand_xorshift",
        "rustc-demangle",
        "unwinding",
    }
)
RUST_TOOLCHAIN_VERSION_RE = re.compile(
    r"rust_register_toolchains\s*\(.*?versions\s*=\s*\[\s*\"([0-9]+\.[0-9]+\.[0-9]+)\"",
    re.DOTALL,
)
BINARY_SCAN_CHUNK_BYTES = 8 * 1024 * 1024
BINARY_SCAN_OVERLAP_BYTES = 4096
BINARY_EXTERNAL_REPO_RE = re.compile(rb"external/([A-Za-z0-9_.-]+)/")
BINARY_RUST_CRATE_RE = re.compile(rb"envoy_rust_crate_index__([A-Za-z0-9_.+-]+)/")
BINARY_RUST_STDLIB_DEP_RE = re.compile(rb"/rust/deps/([A-Za-z0-9_.+-]+)/")
RUST_CRATE_INDEX_PREFIX = "envoy_rust_crate_index__"
REPO_SPEC_NAME = "REPOSITORY_LOCATIONS_SPEC"
MANIFEST_NAME = "MANIFEST.json"
MANIFEST_JSON_INDENT = 2
README_NAME = "README"
THIRD_PARTY_DIR = "third_party"
MIN_MANIFEST_PATH_PARTS = 3
USER_AGENT_HEADER = "User-Agent"
HTTP_USER_AGENT = "kube-agents-envoy-notices/1.0"
HTTP_TIMEOUT_SECONDS = 90
MAX_DOWNLOAD_ATTEMPTS = 4
RETRY_BACKOFF_SECONDS = 1.0
MAX_WORKERS = 8
DIR_MODE = 0o755
FILE_MODE = 0o644
PARENT_DIRECTORY = ".."
DOT_SLASH_PREFIX = "./"
ZIP_SUFFIX = ".zip"
ZIP_MAGIC = b"PK\x03\x04"
TAR_READ_ANY_MODE = "r:*"
API_CATEGORY = "api"
YAML_FIELD_INDENT = 2
YAML_BLOCK_SCALAR_MARKERS = frozenset({"|", "|-", "|+", ">", ">-", ">+"})

COLLECTED_NAME = re.compile(
    r"^((un)?licen[cs]e|copying|copyright|notice|authors|patents)",
    re.IGNORECASE,
)
NOT_A_LICENSE_NAME = re.compile(r"^(notice|authors|contributors|patents)", re.IGNORECASE)
NOT_TEXT_SUFFIX = re.compile(
    r"\.(go|rs|s|c|cc|cpp|h|hpp|py|js|cjs|mjs|ts|json|html|htm|css|xml|yml|yaml|toml|bzl|bazel|cmake|sh|bat|ps1|patch|diff|png|svg|ico)$",
    re.IGNORECASE,
)
# Explicit fail-closed allowlist of approved permissive license strings in
# Envoy's bazel/deps.yaml and api/bazel/deps.yaml. Any new or unrecognized
# license string fails closed in both `generate` and `check`.
ALLOWED_PERMISSIVE_LICENSES = frozenset(
    {
        "0BSD",
        "Apache-2.0",
        "Apache-2.0 OR BSD-3-Clause",
        "Apache-2.0 OR MIT",
        "Apache-2.0 OR MIT OR BSL-1.0",
        "Apache-2.0 WITH LLVM-exception OR BSL-1.0",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "BSL-1.0",
        "Boost",
        "CC0-1.0",
        "ICU",
        "ISC",
        "MIT",
        "MIT-0",
        "Unlicense",
        "Zlib",
        "zlib",
    }
)
# Audited non-SPDX license labels in Envoy's deps.yaml, each verified against
# upstream license text as permissive with zero copyleft obligations.
VERIFIED_DEP_LICENSE_MAP = {
    "boringssl": "Mixed",
    "c_ares": "c-ares",
    "com_google_protobuf": "Protocol Buffers",
    "fmt": "fmt",
    "liburing": "MIT (elected over dual LGPL-2.1 / GPL-2.0)",
    "zstd": "BSD-3-Clause (elected over dual GPL-2.0)",
}
FORBIDDEN_LICENSE_TEXT_RE = re.compile(
    r"GNU (?:AFFERO |AFFERRO |LESSER |LIBRARY )?GENERAL PUBLIC LICENSE"
    r"|MOZILLA PUBLIC LICENSE"
    r"|COMMON DEVELOPMENT AND DISTRIBUTION LICENSE"
    r"|ECLIPSE PUBLIC LICENSE"
    r"|SERVER SIDE PUBLIC LICENSE"
    r"|EUROPEAN UNION PUBLIC LICENCE"
    r"|BUSINESS SOURCE LICENSE"
    r"|ELASTIC LICENSE"
    r"|COMMONS CLAUSE"
    r"|CREATIVE COMMONS ATTRIBUTION-NONCOMMERCIAL",
    re.IGNORECASE,
)

# Categories in bazel/deps.yaml that mark build/toolchain/test-only dependencies
# not linked into the shipped Envoy binary. Envoy's deps.yaml tags build
# toolchains and Bazel rulesets (e.g. rules_cc, toolchains_llvm, fips_clang_*)
# with `build` alongside the component categories they compile (`dataplane_core`,
# `controlplane`), so any entry carrying a category in this set is excluded.
NON_RUNTIME_CATEGORIES = frozenset({"build", "test_only"})

# Dependencies declared in bazel/deps.yaml or api/bazel/deps.yaml that are NOT
# compiled into the standard non-contrib envoyproxy/envoy release binary.
# Because /usr/local/bin/envoy is stripped, complete C/C++ coverage rests on
# deps.yaml, api/bazel/deps.yaml, and this reviewed exclusion list (every
# runtime entry is included unless listed here). `check --binary` adds a
# best-effort string check against the shipped binary for C/C++ (reliably
# covering repos that embed `external/<repo>/` paths, 9 of 67 in v1.39.6, plus
# surviving runtime strings/RTTI) alongside path checks for Rust crates
# (`envoy_rust_crate_index__`) and stdlib deps (`/rust/deps/`).
EXCLUDED_NON_COMPILED_DEPS = {
    "aws_lc": "Alternate crypto backend; official envoyproxy/envoy release builds with BoringSSL.",
    "openssl": "Alternate crypto backend; official envoyproxy/envoy release builds with BoringSSL.",
    "elfutils": "LGPL/GPL optional extension; not enabled in standard non-contrib Envoy release.",
    "libbpf": "LGPL/BSD optional eBPF extension; not enabled in standard non-contrib Envoy release.",
    "numactl": "LGPL optional NUMA/DLB extension; not enabled in standard non-contrib Envoy release.",
    "dlb": "Hardware-specific Intel DLB contrib extension; not enabled in standard Envoy release.",
    "qat_zstd": "Hardware-specific Intel QAT contrib extension; not enabled in standard Envoy release.",
    "qatlib": "Hardware-specific Intel QAT contrib extension; not enabled in standard Envoy release.",
    "qatzip": "Hardware-specific Intel QAT contrib extension; not enabled in standard Envoy release.",
    "uadk": "Hardware-specific UADK contrib extension; not enabled in standard Envoy release.",
    "intel_ittapi": "Intel VTune profiler instrumentation; disabled in release builds and absent from repository_locations.bzl.",
    "lz4": "Optional contrib compressor; not linked in standard Envoy release.",
    "vpp_vcl": "Optional VPP contrib transport; not enabled in standard Envoy release.",
    "confluentinc_librdkafka": "Optional Kafka contrib extension; not enabled in standard Envoy release.",
    "kafka_source": "Optional Kafka contrib protocol fixtures; not enabled in standard Envoy release.",
    "rules_proto_grpc": "Bazel build ruleset, not linked into the Envoy binary.",
    "rules_rust": "Bazel build ruleset, not linked into the Envoy binary.",
    "bazel_skylib": "Bazel build ruleset in api/bazel/deps.yaml, not linked into Envoy.",
    "rules_buf": "Bazel build ruleset in api/bazel/deps.yaml, not linked into Envoy.",
    "rules_jvm_external": "Bazel build ruleset in api/bazel/deps.yaml, not linked into Envoy.",
    "rules_proto": "Bazel build ruleset in api/bazel/deps.yaml, not linked into Envoy.",
    "com_github_chrusty_protoc_gen_jsonschema": "Build-time protoc plugin in api/bazel/deps.yaml, not linked into Envoy.",
    "su_exec": "Container entrypoint helper binary, not linked into /usr/local/bin/envoy.",
}

# Build-time Bazel rulesets and protoc plugins in EXCLUDED_NON_COMPILED_DEPS that
# have no linked C/C++ library representation to scan for in the Envoy binary.
BAZEL_RULESET_EXCLUDED_DEPS = frozenset(
    {
        "rules_proto_grpc",
        "rules_rust",
        "bazel_skylib",
        "rules_buf",
        "rules_jvm_external",
        "rules_proto",
        "com_github_chrusty_protoc_gen_jsonschema",
    }
)

# Best-effort byte-regex markers checked against /usr/local/bin/envoy during
# `envoy_notices.py check --binary`. Because the release binary is stripped,
# plain C symbol names do not survive stripping; these markers catch surviving
# runtime strings (version/error/log strings, RTTI) and unstripped builds, but
# are not a fail-closed linker check for C/C++.
EXCLUDED_DEP_BINARY_MARKERS = {
    "aws_lc": re.compile(rb"AWS-LC|aws_lc|aws-lc"),
    "openssl": re.compile(rb"OpenSSL [0-9]|OPENSSL_init_ssl"),
    "elfutils": re.compile(rb"libdw\.so|dwarf_begin_elf|elfutils"),
    "libbpf": re.compile(rb"libbpf:|bpf_object__open"),
    "numactl": re.compile(rb"libnuma|numa_alloc_onnode|mbind_nodes"),
    "dlb": re.compile(rb"dlb_open|intel_dlb"),
    "qat_zstd": re.compile(rb"qat_zstd|cpaDcCompressData"),
    "qatlib": re.compile(rb"icp_sal_userStart|libqat"),
    "qatzip": re.compile(rb"qzCompress|libqatzip"),
    "uadk": re.compile(rb"wd_request_queue|libwd"),
    "intel_ittapi": re.compile(rb"__itt_task_begin|ittnotify"),
    "lz4": re.compile(rb"LZ4_compress_default|LZ4_decompress_safe|LZ4F_create"),
    "vpp_vcl": re.compile(rb"vppcom_app_create|libvppcom"),
    "confluentinc_librdkafka": re.compile(rb"rd_kafka_new|librdkafka"),
    "kafka_source": re.compile(rb"envoy\.extensions\.filters\.network\.kafka_broker"),
    "su_exec": re.compile(rb"su-exec"),
}

# Verified permissive licenses for Envoy runtime dependencies whose bazel/deps.yaml
# entries omit the `license` field. Any new runtime dep with an empty `license`
# field fails closed until audited and added here.
VERIFIED_MISSING_LICENSE_MAP = {
    "dragonbox": "Apache-2.0 WITH LLVM-exception OR BSL-1.0",
    "fast_float": "Apache-2.0 OR MIT OR BSL-1.0",
    "fp16": "MIT",
    "highway": "Apache-2.0 OR BSD-3-Clause",
    "liburing": "MIT (elected over dual LGPL-2.1 / GPL-2.0)",
    "simdutf": "Apache-2.0 OR MIT",
    "v8": "BSD-3-Clause",
    "zstd": "BSD-3-Clause (elected over dual GPL-2.0)",
}

# Upstream license texts that legitimately reference GPL/MPL in embedded third-party
# CA-bundle or Autoconf exception notices while remaining permissive for Envoy.
VERIFIED_TEXT_SCAN_EXCEPTIONS = frozenset(
    {
        "third_party/com_github_grpc_grpc/LICENSE",
        "third_party/icu/LICENSE",
    }
)

# Subdirectory paths inside specific archives where upstream keeps its LICENSE
# file when none sits at the archive root.
EXTRA_LICENSE_SUBPATHS = {
    "icu": ("icu4c/LICENSE",),
    "v8": ("LICENSE", "LICENSE.v8", "LICENSE.strongtalk", "LICENSE.fdlibm"),
    "boringssl": ("LICENSE",),
    "com_github_grpc_grpc": ("LICENSE", "NOTICE.txt"),
}

# Dual-licensed dependencies where we elect the permissive license and omit the
# un-elected copyleft file (e.g. zstd is BSD-3-Clause OR GPL-2.0).
DUAL_LICENSE_EXCLUDED_FILES = {
    "liburing": frozenset({"COPYING", "COPYING.GPL"}),
    "zstd": frozenset({"COPYING"}),
}

# Upstream release-tag license files for Envoy dependencies whose pinned release
# archive is an amalgamation or protocol-only tarball that omits LICENSE files.
UPSTREAM_LICENSE_FALLBACKS = {
    "perfetto": (
        ("LICENSE", "https://raw.githubusercontent.com/google/perfetto/v{version}/LICENSE"),
    ),
    "simdutf": (
        ("LICENSE-APACHE", "https://raw.githubusercontent.com/simdutf/simdutf/v{version}/LICENSE-APACHE"),
        ("LICENSE-MIT", "https://raw.githubusercontent.com/simdutf/simdutf/v{version}/LICENSE-MIT"),
    ),
    "skywalking_data_collect_protocol": (
        ("LICENSE", "https://raw.githubusercontent.com/apache/skywalking/v{version}/LICENSE"),
        ("README.md", "https://raw.githubusercontent.com/apache/skywalking-data-collect-protocol/v{version}/README.md"),
    ),
}


class NoticesError(Exception):
    """Raised when Envoy notice generation or verification fails."""


def strip_leading_dot_slash(path_str: str) -> str:
    """Remove only exact leading `./` segments without stripping `..` or dotfiles."""
    while path_str.startswith(DOT_SLASH_PREFIX):
        path_str = path_str[len(DOT_SLASH_PREFIX) :]
    return path_str


def fetch_bytes(url: str) -> bytes:
    """Download bytes from a URL with retries."""
    last_err: Exception | None = None
    for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers={USER_AGENT_HEADER: HTTP_USER_AGENT})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                return resp.read()
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < MAX_DOWNLOAD_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)
    raise NoticesError(f"failed to download {url}: {last_err}")


def fetch_verified_archive(urls: list[str], expected_sha256: str) -> tuple[str, bytes]:
    """Download an archive from the first working mirror URL and verify its SHA-256."""
    errors: list[str] = []
    for url in urls:
        try:
            data = fetch_bytes(url)
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected_sha256:
                raise NoticesError(f"SHA-256 mismatch for {url}: got {actual}, expected {expected_sha256}")
            return url, data
        except NoticesError as exc:
            errors.append(str(exc))
    raise NoticesError(f"all URLs failed for sha256={expected_sha256}: {'; '.join(errors)}")


def strip_yaml_inline_comment(line: str) -> str:
    """Strip an unquoted YAML `#` comment while preserving `#` inside quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def parse_simple_deps_yaml(text: str) -> dict[str, dict]:
    """Parse Envoy's 2-level bazel/deps.yaml using stdlib only, failing closed on unsupported YAML."""
    deps: dict[str, dict] = {}
    current_key: str | None = None
    current_list_key: str | None = None
    current_block_key: str | None = None
    for line_no, raw in enumerate(text.splitlines(), start=1):
        if current_key is not None and current_block_key is not None:
            if not raw.strip():
                continue
            block_indent = len(raw) - len(raw.lstrip(" "))
            if block_indent > YAML_FIELD_INDENT:
                existing = deps[current_key][current_block_key]
                deps[current_key][current_block_key] = f"{existing}\n{raw.strip()}" if existing else raw.strip()
                continue
            current_block_key = None
        cleaned = strip_yaml_inline_comment(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()
        if indent == 0 and stripped.endswith(":"):
            current_key = stripped[:-1].strip()
            if not current_key:
                raise NoticesError(f"empty top-level key in deps.yaml at line {line_no}")
            deps[current_key] = {}
            current_list_key = None
        elif current_key is not None and indent >= YAML_FIELD_INDENT and stripped.startswith("- "):
            if current_list_key is None:
                raise NoticesError(f"unexpected list item in deps.yaml at line {line_no}: {raw!r}")
            item = stripped[2:].strip()
            if item.startswith(("[", "{")):
                raise NoticesError(f"unsupported YAML flow collection in deps.yaml at line {line_no}: {raw!r}")
            deps[current_key][current_list_key].append(item.strip("\"'"))
        elif current_key is not None and indent == YAML_FIELD_INDENT and ":" in stripped:
            field, _, val = stripped.partition(":")
            field = field.strip()
            val = val.strip()
            if not val:
                deps[current_key][field] = []
                current_list_key = field
            elif val in YAML_BLOCK_SCALAR_MARKERS:
                deps[current_key][field] = ""
                current_list_key = None
                current_block_key = field
            elif val.startswith(("[", "{")):
                raise NoticesError(f"unsupported YAML flow collection in deps.yaml at line {line_no}: {raw!r}")
            else:
                deps[current_key][field] = val.strip("\"'")
                current_list_key = None
        else:
            raise NoticesError(f"unrecognized YAML syntax in deps.yaml at line {line_no}: {raw!r}")
    return deps


def eval_bzl_expr(node: ast.AST, env: dict) -> object:
    """Safely evaluate restricted Starlark literal/dict/list expressions."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise NoticesError(f"unknown Starlark identifier {node.id!r}")
    if isinstance(node, (ast.List, ast.Tuple)):
        return [eval_bzl_expr(elt, env) for elt in node.elts]
    if isinstance(node, ast.Dict):
        return {eval_bzl_expr(k, env): eval_bzl_expr(v, env) for k, v in zip(node.keys, node.values)}
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = eval_bzl_expr(node.left, env)
        right = eval_bzl_expr(node.right, env)
        return left + right
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "dict":
            result = {}
            for kw in node.keywords:
                if kw.arg is not None:
                    result[kw.arg] = eval_bzl_expr(kw.value, env)
            return result
        if isinstance(node.func, ast.Attribute) and node.func.attr == "format":
            base = eval_bzl_expr(node.func.value, env)
            args = [eval_bzl_expr(a, env) for a in node.args]
            kwargs = {kw.arg: eval_bzl_expr(kw.value, env) for kw in node.keywords if kw.arg}
            return str(base).format(*args, **kwargs)
    raise NoticesError(f"unsupported Starlark AST node: {ast.dump(node)}")


def parse_repository_locations(text: str) -> dict[str, dict]:
    """Parse REPOSITORY_LOCATIONS_SPEC from Envoy's repository_locations.bzl via AST."""
    tree = ast.parse(text)
    env: dict[str, object] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target = stmt.targets[0].id
            try:
                env[target] = eval_bzl_expr(stmt.value, env)
            except NoticesError:
                if target == REPO_SPEC_NAME:
                    raise
    spec = env.get(REPO_SPEC_NAME)
    if not isinstance(spec, dict):
        raise NoticesError(f"{REPO_SPEC_NAME} not found in repository_locations.bzl")
    return spec


def expand_url_templates(entry: dict) -> list[str]:
    """Format `{version}` / `{underscore_version}` placeholders in repository_locations URLs."""
    version = str(entry.get("version", ""))
    underscore_version = version.replace(".", "_")
    dash_version = version.replace(".", "-")
    urls = entry.get("urls", [])
    return [
        str(u).format(
            version=version,
            underscore_version=underscore_version,
            dash_version=dash_version,
        )
        for u in urls
    ]


def is_collected_root_file(rel: str) -> bool:
    if not rel or "/" in rel:
        return False
    return bool(COLLECTED_NAME.match(rel) and not NOT_TEXT_SUFFIX.search(rel))


def extract_licenses_from_archive(dep: str, url: str, data: bytes, strip_prefix: str) -> dict[str, bytes]:
    """Extract top-level (and dep-specific subpath) license/notice files from tar or zip bytes."""
    found: dict[str, bytes] = {}
    extra = set(EXTRA_LICENSE_SUBPATHS.get(dep, ()))
    excluded_files = DUAL_LICENSE_EXCLUDED_FILES.get(dep, frozenset())
    is_zip = url.endswith(ZIP_SUFFIX) or data[: len(ZIP_MAGIC)] == ZIP_MAGIC

    def normalize_rel(raw_name: str, inferred_prefix: str) -> list[str]:
        cleaned = strip_leading_dot_slash(raw_name)
        raw_pure = PurePosixPath(cleaned)
        if not cleaned or raw_pure.is_absolute() or PARENT_DIRECTORY in raw_pure.parts:
            return []
        candidates: list[str] = []
        prefixes = [inferred_prefix] if inferred_prefix else []
        if inferred_prefix and "/" in inferred_prefix.rstrip("/"):
            top_prefix = inferred_prefix.split("/", 1)[0] + "/"
            if top_prefix not in prefixes:
                prefixes.append(top_prefix)
        for pfx in prefixes:
            if cleaned.startswith(pfx):
                rel = cleaned[len(pfx) :]
                pure = PurePosixPath(rel)
                if rel and not pure.is_absolute() and PARENT_DIRECTORY not in pure.parts:
                    candidates.append(rel)
        if not prefixes:
            candidates.append(cleaned)
        return candidates

    if is_zip:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = [strip_leading_dot_slash(info.filename) for info in zf.infolist() if not info.is_dir()]
            prefix = f"{strip_prefix.rstrip('/')}/" if strip_prefix else ""
            if not prefix and names and all("/" in n for n in names):
                first_parts = {n.split("/", 1)[0] for n in names}
                if len(first_parts) == 1:
                    only = next(iter(first_parts))
                    if only != PARENT_DIRECTORY:
                        prefix = f"{only}/"
            for info in zf.infolist():
                if info.is_dir():
                    continue
                for rel in normalize_rel(info.filename, prefix):
                    if is_collected_root_file(rel) or rel in extra:
                        if Path(rel).name in excluded_files:
                            break
                        content = zf.read(info)
                        if content.strip():
                            found[Path(rel).name] = content
                        break
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode=TAR_READ_ANY_MODE) as tf:
            members = [m for m in tf.getmembers() if m.isfile()]
            prefix = f"{strip_prefix.rstrip('/')}/" if strip_prefix else ""
            if not prefix and members:
                cleaned_names = [strip_leading_dot_slash(m.name) for m in members]
                if all("/" in n for n in cleaned_names):
                    first_parts = {n.split("/", 1)[0] for n in cleaned_names}
                    if len(first_parts) == 1:
                        only = next(iter(first_parts))
                        if only != PARENT_DIRECTORY:
                            prefix = f"{only}/"
            for m in members:
                for rel in normalize_rel(m.name, prefix):
                    if is_collected_root_file(rel) or rel in extra:
                        if Path(rel).name in excluded_files:
                            break
                        extracted = tf.extractfile(m)
                        if extracted is not None:
                            content = extracted.read()
                            if content.strip():
                                found[Path(rel).name] = content
                        break

    return found


def check_license_allowed(dep_name: str, lic: str, source_desc: str) -> None:
    """Fail closed unless `lic` is an approved permissive license or audited non-SPDX label."""
    if not lic:
        raise NoticesError(f"dependency {dep_name} has empty license in {source_desc}")
    if lic in ALLOWED_PERMISSIVE_LICENSES:
        return
    if VERIFIED_DEP_LICENSE_MAP.get(dep_name) == lic:
        return
    raise NoticesError(f"dependency {dep_name} carries unapproved license {lic!r} in {source_desc}")


def check_notice_text_allowed(rel_path: str, content: bytes) -> None:
    """Reject forbidden copyleft license text unless explicitly allowlisted."""
    if rel_path in VERIFIED_TEXT_SCAN_EXCEPTIONS:
        return
    text = content.decode(ENCODING, errors=DECODE_ERRORS)
    match = FORBIDDEN_LICENSE_TEXT_RE.search(text)
    if match is not None:
        raise NoticesError(
            f"notice file {rel_path} contains disallowed copyleft license text ({match.group(0)!r})"
        )


def collect_rust_stdlib_notices(envoy_version: str) -> tuple[dict, str]:
    """Fetch Rust stdlib notices for the toolchain version pinned in Envoy's dependency_imports.bzl."""
    imports_bytes = fetch_bytes(ENVOY_RAW_URL_TEMPLATE.format(tag=envoy_version, path=DEPENDENCY_IMPORTS_PATH))
    match = RUST_TOOLCHAIN_VERSION_RE.search(imports_bytes.decode(ENCODING, errors=DECODE_ERRORS))
    if match is None:
        raise NoticesError(
            f"could not find rust_register_toolchains version in {DEPENDENCY_IMPORTS_PATH} for {envoy_version}"
        )
    rust_version = match.group(1)
    files: dict[str, bytes] = {}
    source_urls: list[str] = []
    for fname in RUST_STDLIB_ROOT_FILES:
        url = RUST_RAW_URL_TEMPLATE.format(version=rust_version, path=fname)
        content = fetch_bytes(url)
        if not content.strip():
            raise NoticesError(f"empty Rust stdlib license file: {url}")
        check_notice_text_allowed(f"{THIRD_PARTY_DIR}/{RUST_STDLIB_DEP}/{fname}", content)
        files[fname] = content
        source_urls.append(url)

    lock_url = RUST_RAW_URL_TEMPLATE.format(version=rust_version, path=RUST_STDLIB_LOCK_PATH)
    lock_bytes = fetch_bytes(lock_url)
    lock_doc = tomllib.loads(lock_bytes.decode(ENCODING))
    selected_crates = [
        pkg
        for pkg in lock_doc.get("package", [])
        if pkg.get("name") in RUST_STDLIB_LINUX_CRATES and pkg.get("source") and pkg.get("checksum")
    ]
    found_names = {pkg["name"] for pkg in selected_crates}
    missing_crates = sorted(RUST_STDLIB_LINUX_CRATES - found_names)
    if missing_crates:
        raise NoticesError(
            f"Rust {rust_version} {RUST_STDLIB_LOCK_PATH} missing expected Linux stdlib crates: {missing_crates}"
        )

    for pkg in sorted(selected_crates, key=lambda p: (p["name"], p["version"])):
        cname = pkg["name"]
        cver = pkg["version"]
        csha = pkg["checksum"]
        curl = CRATE_URL_TEMPLATE.format(name=cname, version=cver)
        _, cdata = fetch_verified_archive([curl], csha)
        cfiles = extract_licenses_from_archive(cname, curl, cdata, f"{cname}-{cver}")
        if not any(not NOT_A_LICENSE_NAME.match(fn) for fn in cfiles):
            raise NoticesError(f"Rust stdlib crate {cname}=={cver} yielded no license text file")
        for fn, content in sorted(cfiles.items()):
            rel = f"{cname}-{cver}/{fn}"
            check_notice_text_allowed(f"{THIRD_PARTY_DIR}/{RUST_STDLIB_DEP}/{rel}", content)
            files[rel] = content

    record = {
        "name": RUST_STDLIB_DEP,
        "version": rust_version,
        "license": RUST_STDLIB_LICENSE,
        "tarball_url": lock_url,
        "tarball_sha256": hashlib.sha256(lock_bytes).hexdigest(),
        "fallback_urls": source_urls,
        "files": files,
    }
    return record, hashlib.sha256(imports_bytes).hexdigest()


def check_binary_against_notices(
    binary_path: Path,
    manifest_deps: dict[str, dict],
    rust_notices_dir: Path | None,
) -> None:
    """Scan a shipped Envoy binary to verify excluded deps are absent and linked repos/crates are covered."""
    if not binary_path.is_file():
        raise NoticesError(f"Envoy binary not found: {binary_path}")
    excluded_hits: dict[str, str] = {}
    external_repos: set[str] = set()
    rust_crates: set[str] = set()
    rust_stdlib_deps: set[str] = set()

    tail = b""
    with binary_path.open("rb") as handle:
        while True:
            chunk = handle.read(BINARY_SCAN_CHUNK_BYTES)
            if not chunk:
                break
            window = tail + chunk
            for dep_name, pattern in EXCLUDED_DEP_BINARY_MARKERS.items():
                if dep_name in excluded_hits:
                    continue
                hit = pattern.search(window)
                if hit is not None:
                    excluded_hits[dep_name] = hit.group(0).decode(ENCODING, errors=DECODE_ERRORS)
            for match in BINARY_EXTERNAL_REPO_RE.finditer(window):
                repo = match.group(1).decode(ENCODING, errors=DECODE_ERRORS)
                if not repo.startswith(RUST_CRATE_INDEX_PREFIX):
                    external_repos.add(repo)
            for match in BINARY_RUST_CRATE_RE.finditer(window):
                rust_crates.add(match.group(1).decode(ENCODING, errors=DECODE_ERRORS))
            for match in BINARY_RUST_STDLIB_DEP_RE.finditer(window):
                rust_stdlib_deps.add(match.group(1).decode(ENCODING, errors=DECODE_ERRORS))
            tail = window[-BINARY_SCAN_OVERLAP_BYTES:] if len(window) > BINARY_SCAN_OVERLAP_BYTES else window

    if excluded_hits:
        details = ", ".join(f"{dep}={sample!r}" for dep, sample in sorted(excluded_hits.items()))
        raise NoticesError(f"excluded Envoy dependency marker(s) found in {binary_path}: {details}")

    missing_repos = sorted(repo for repo in external_repos if repo.replace("-", "_") not in manifest_deps)
    if missing_repos:
        raise NoticesError(
            f"Envoy binary {binary_path} references external repo(s) missing from MANIFEST.json: {missing_repos}"
        )

    if rust_crates:
        if rust_notices_dir is None:
            raise NoticesError(
                f"Envoy binary {binary_path} links {len(rust_crates)} Rust crate(s), but --rust-notices-dir was not passed"
            )
        rust_tp = rust_notices_dir / THIRD_PARTY_DIR
        missing_crates = sorted(crate for crate in rust_crates if not (rust_tp / crate).is_dir())
        if missing_crates:
            raise NoticesError(
                f"Envoy binary {binary_path} links Rust crate(s) missing from {rust_tp}: {missing_crates}"
            )

    if rust_stdlib_deps:
        stdlib_files = manifest_deps.get(RUST_STDLIB_DEP, {}).get("files", {})
        missing_stdlib = sorted(
            dep
            for dep in rust_stdlib_deps
            if not any(path.startswith(f"{THIRD_PARTY_DIR}/{RUST_STDLIB_DEP}/{dep}/") for path in stdlib_files)
        )
        if missing_stdlib:
            raise NoticesError(
                f"Envoy binary {binary_path} links Rust stdlib crate(s) missing from "
                f"{THIRD_PARTY_DIR}/{RUST_STDLIB_DEP}/: {missing_stdlib}"
            )


def generate_notices(version: str, out_dir: Path) -> int:
    """Generate version-pinned Envoy third-party notices into out_dir."""
    deps_yaml_bytes = fetch_bytes(ENVOY_RAW_URL_TEMPLATE.format(tag=version, path=DEPS_YAML_PATH))
    api_deps_yaml_bytes = fetch_bytes(ENVOY_RAW_URL_TEMPLATE.format(tag=version, path=API_DEPS_YAML_PATH))
    main_loc_bytes = fetch_bytes(ENVOY_RAW_URL_TEMPLATE.format(tag=version, path=MAIN_LOCATIONS_PATH))
    api_loc_bytes = fetch_bytes(ENVOY_RAW_URL_TEMPLATE.format(tag=version, path=API_LOCATIONS_PATH))

    main_deps = parse_simple_deps_yaml(deps_yaml_bytes.decode(ENCODING))
    api_deps = parse_simple_deps_yaml(api_deps_yaml_bytes.decode(ENCODING))
    locations = parse_repository_locations(main_loc_bytes.decode(ENCODING))
    api_locations = parse_repository_locations(api_loc_bytes.decode(ENCODING))
    locations.update(api_locations)

    selected: list[tuple[str, dict, dict]] = []
    seen_names: set[str] = set()

    def consider_dep(name: str, meta: dict, *, allow_api_only: bool) -> None:
        if name in seen_names or name in EXCLUDED_NON_COMPILED_DEPS:
            return
        categories = set(meta.get("use_category") or [])
        if categories & NON_RUNTIME_CATEGORIES:
            return
        if not allow_api_only and categories == {API_CATEGORY}:
            return
        lic = str(meta.get("license", "")).strip()
        if not lic:
            if name not in VERIFIED_MISSING_LICENSE_MAP:
                raise NoticesError(
                    f"Envoy runtime dependency {name} omits `license` in deps.yaml and is not in VERIFIED_MISSING_LICENSE_MAP"
                )
            lic = VERIFIED_MISSING_LICENSE_MAP[name]
        check_license_allowed(name, lic, "deps.yaml")
        if name not in locations:
            raise NoticesError(f"Envoy runtime dependency {name} missing from repository_locations.bzl")
        seen_names.add(name)
        selected.append((name, {**meta, "license": lic}, locations[name]))

    for name in sorted(main_deps):
        consider_dep(name, main_deps[name], allow_api_only=False)
    for name in sorted(api_deps):
        consider_dep(name, api_deps[name], allow_api_only=True)

    def process_one(item: tuple[str, dict, dict]) -> dict:
        dep_name, meta, loc = item
        dep_ver = str(loc.get("version", ""))
        sha256 = str(loc.get("sha256", ""))
        if not sha256:
            raise NoticesError(f"Envoy dependency {dep_name} has no sha256 in repository_locations.bzl")
        strip_prefix = str(loc.get("strip_prefix", "")).format(
            version=dep_ver,
            underscore_version=dep_ver.replace(".", "_"),
            dash_version=dep_ver.replace(".", "-"),
        )
        urls = expand_url_templates(loc)
        used_url, data = fetch_verified_archive(urls, sha256)
        files = extract_licenses_from_archive(dep_name, used_url, data, strip_prefix)
        has_lic = any(not NOT_A_LICENSE_NAME.match(fname) for fname in files)
        fallback_urls: list[str] = []
        if not has_lic and dep_name in UPSTREAM_LICENSE_FALLBACKS:
            for fname, url_tmpl in UPSTREAM_LICENSE_FALLBACKS[dep_name]:
                f_url = url_tmpl.format(version=dep_ver)
                content = fetch_bytes(f_url)
                if not content.strip():
                    raise NoticesError(f"empty upstream license fallback {f_url}")
                files[fname] = content
                fallback_urls.append(f_url)
            has_lic = any(not NOT_A_LICENSE_NAME.match(fname) for fname in files)
        if not has_lic:
            raise NoticesError(
                f"Envoy dependency {dep_name} ({dep_ver}) yielded no license text file from {used_url} "
                f"(found: {sorted(files)})"
            )
        for fname, content in sorted(files.items()):
            check_notice_text_allowed(f"{THIRD_PARTY_DIR}/{dep_name}/{fname}", content)
        return {
            "name": dep_name,
            "version": dep_ver,
            "license": str(meta.get("license", "")),
            "tarball_url": used_url,
            "tarball_sha256": sha256,
            "fallback_urls": fallback_urls,
            "files": files,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        results = list(executor.map(process_one, selected))

    rust_stdlib_record, dep_imports_sha = collect_rust_stdlib_notices(version)
    results.append(rust_stdlib_record)

    third_party = out_dir / THIRD_PARTY_DIR
    if third_party.exists():
        shutil.rmtree(third_party)
    third_party.mkdir(parents=True, exist_ok=True)

    manifest_deps: dict[str, dict] = {}
    for res in sorted(results, key=lambda r: r["name"]):
        dep_dir = third_party / res["name"]
        dep_dir.mkdir(parents=True, exist_ok=True)
        file_hashes: dict[str, str] = {}
        for fname, content in sorted(res["files"].items()):
            dest = dep_dir / fname
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            os.chmod(dest, FILE_MODE)
            file_hashes[f"{THIRD_PARTY_DIR}/{res['name']}/{fname}"] = hashlib.sha256(content).hexdigest()
        dep_record: dict[str, object] = {
            "version": res["version"],
            "license": res["license"],
            "tarball_sha256": res["tarball_sha256"],
            "files": file_hashes,
        }
        if res["fallback_urls"]:
            dep_record["fallback_urls"] = res["fallback_urls"]
        manifest_deps[res["name"]] = dep_record

    manifest = {
        "envoy_version": version,
        "sources": {
            DEPS_YAML_PATH: hashlib.sha256(deps_yaml_bytes).hexdigest(),
            API_DEPS_YAML_PATH: hashlib.sha256(api_deps_yaml_bytes).hexdigest(),
            MAIN_LOCATIONS_PATH: hashlib.sha256(main_loc_bytes).hexdigest(),
            API_LOCATIONS_PATH: hashlib.sha256(api_loc_bytes).hexdigest(),
            DEPENDENCY_IMPORTS_PATH: dep_imports_sha,
        },
        "excluded_non_compiled": EXCLUDED_NON_COMPILED_DEPS,
        "dependencies": manifest_deps,
    }
    manifest_path = out_dir / MANIFEST_NAME
    manifest_path.write_text(
        json.dumps(manifest, indent=MANIFEST_JSON_INDENT, sort_keys=True) + "\n",
        encoding=ENCODING,
    )
    os.chmod(manifest_path, FILE_MODE)

    readme_text = (
        f"Third-party C++, API proto, and Rust standard library license notices for Envoy ({version}).\n\n"
        "LICENSE and NOTICE: Envoy's own license and notice files.\n"
        "third_party/: license and notice files extracted from the SHA-256-verified\n"
        "upstream archives pinned in Envoy's bazel/repository_locations.bzl and\n"
        "api/bazel/repository_locations.bzl (or fetched from the dependency's upstream\n"
        "release tag where the archive omits them, with every committed file verified\n"
        "by SHA-256 in MANIFEST.json) for the runtime libraries and API protos linked\n"
        "into the standard non-contrib Envoy release binary, plus third_party/rust_stdlib/\n"
        "for the Rust standard library and its Linux runtime dependency crates.\n"
        "rust/: license and notice files of the Rust crates linked into Envoy's builtin\n"
        "dynamic-module extensions, generated from Envoy's Cargo.lock during image build.\n"
    )
    readme_path = out_dir / README_NAME
    readme_path.write_text(readme_text, encoding=ENCODING)
    os.chmod(readme_path, FILE_MODE)

    os.chmod(out_dir, DIR_MODE)
    for cur, dirs, files in os.walk(out_dir):
        cur_p = Path(cur)
        for d in dirs:
            os.chmod(cur_p / d, DIR_MODE)
        for f in files:
            os.chmod(cur_p / f, FILE_MODE)

    print(f"envoy_notices.py: generated {len(manifest_deps)} Envoy {version} dependency notice sets into {out_dir}")
    return 0


def check_notices(
    envoy_version: str,
    notices_dir: Path,
    *,
    binary_path: Path | None = None,
    rust_notices_dir: Path | None = None,
) -> int:
    """Verify committed Envoy notices offline against ENVOY_VERSION and MANIFEST.json."""
    tag = envoy_version.split("@", 1)[0].strip()
    notices_root = notices_dir.resolve()
    manifest_path = notices_root / MANIFEST_NAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise NoticesError(f"missing manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding=ENCODING))
    manifest_ver = str(manifest.get("envoy_version", ""))
    if manifest_ver != tag:
        raise NoticesError(
            f"Envoy notices in {notices_dir} are pinned to {manifest_ver!r}, not ENVOY_VERSION tag {tag!r}; "
            f"regenerate with `python3 hack/licenses/envoy_notices.py generate --version {tag} --out hack/licenses/envoy`"
        )
    readme_path = notices_root / README_NAME
    if not readme_path.is_file() or readme_path.is_symlink() or not readme_path.read_bytes().strip():
        raise NoticesError(f"missing or empty README: {readme_path}")

    deps = manifest.get("dependencies", {})
    if not deps:
        raise NoticesError(f"no dependencies listed in {manifest_path}")

    expected_rel_paths: set[str] = set()
    for dep_name, meta in sorted(deps.items()):
        lic = str(meta.get("license", "")).strip()
        check_license_allowed(dep_name, lic, str(manifest_path))
        files = meta.get("files", {})
        if not files:
            raise NoticesError(f"dependency {dep_name} lists no notice files in {manifest_path}")
        for rel_path, expected_sha in sorted(files.items()):
            pure = PurePosixPath(rel_path)
            if (
                pure.is_absolute()
                or PARENT_DIRECTORY in pure.parts
                or len(pure.parts) < MIN_MANIFEST_PATH_PARTS
                or pure.parts[:2] != (THIRD_PARTY_DIR, dep_name)
            ):
                raise NoticesError(f"unsafe or out-of-tree path in manifest for {dep_name}: {rel_path!r}")
            full = notices_root / rel_path
            if full.is_symlink():
                raise NoticesError(f"symlink not allowed in notices: {full}")
            resolved = full.resolve()
            if notices_root not in resolved.parents:
                raise NoticesError(f"manifest path escapes {notices_root}: {rel_path!r}")
            if not full.is_file():
                raise NoticesError(f"missing notice file: {full}")
            raw_bytes = full.read_bytes()
            if not raw_bytes.strip():
                raise NoticesError(f"empty notice file: {full}")
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if actual_sha != expected_sha:
                raise NoticesError(
                    f"SHA-256 mismatch for {full}: got {actual_sha}, expected {expected_sha}"
                )
            check_notice_text_allowed(rel_path, raw_bytes)
            expected_rel_paths.add(pure.as_posix())

    # Reject symlinks and stray untracked files under third_party/.
    tp_root = notices_root / THIRD_PARTY_DIR
    if not tp_root.is_dir() or tp_root.is_symlink():
        raise NoticesError(f"missing or invalid third_party directory: {tp_root}")
    actual_rel_paths: set[str] = set()
    for entry in tp_root.rglob("*"):
        if entry.is_symlink():
            raise NoticesError(f"symlink not allowed under {tp_root}: {entry}")
        if entry.is_file():
            actual_rel_paths.add(entry.relative_to(notices_root).as_posix())
    stray = sorted(actual_rel_paths - expected_rel_paths)
    if stray:
        raise NoticesError(f"unlisted files under {tp_root}: {stray}")

    if binary_path is not None:
        check_binary_against_notices(binary_path, deps, rust_notices_dir)

    print(
        f"envoy_notices.py: verified {len(deps)} Envoy {tag} dependency notice sets "
        f"({len(expected_rel_paths)} files)"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="download verified Envoy archives and extract notices")
    gen.add_argument("--version", required=True, help="Envoy release tag (e.g. v1.39.6)")
    gen.add_argument("--out", type=Path, required=True, help="output directory (e.g. hack/licenses/envoy)")

    chk = sub.add_parser("check", help="verify committed Envoy notices against ENVOY_VERSION")
    chk.add_argument("--envoy-version", required=True, help="ENVOY_VERSION ARG (tag or tag@sha256:...)")
    chk.add_argument("--dir", type=Path, required=True, help="committed notices directory")
    chk.add_argument("--binary", type=Path, default=None, help="optional Envoy binary to verify against notices")
    chk.add_argument(
        "--rust-notices-dir",
        type=Path,
        default=None,
        help="directory holding Envoy's Rust crate notices (checked when --binary links Rust crates)",
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            return generate_notices(args.version, args.out)
        return check_notices(
            args.envoy_version,
            args.dir,
            binary_path=args.binary,
            rust_notices_dir=args.rust_notices_dir,
        )
    except NoticesError as exc:
        print(f"envoy_notices.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
