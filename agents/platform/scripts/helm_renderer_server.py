#!/usr/bin/env python3
"""Credential-less, offline HTTP runner for rendering in-repo Helm charts.

Security boundary:
- Runs in a separate, network-isolated container/Pod (`egress: []`,
  `automountServiceAccountToken: false`, `readOnlyRootFilesystem: true`) with
  zero forge, cloud, or Kubernetes credentials.
- Accepts a bounded tar archive of a single local Helm chart directory over
  `POST /v1/render`, validates every tar member (rejecting symlinks, hardlinks,
  devices, FIFOs, sparse entries, path traversal, non-UTF-8 names, unexpected
  PAX headers, members outside `chart_dir`, and opaque `.tgz` subcharts),
  recursively validates every `Chart.yaml` with a strict YAML loader (rejecting
  anchors, aliases, merge keys, duplicate keys, case-folded duplicates, remote
  or unvendored dependencies, `condition`/`tags` gates, `requirements.yaml`,
  `Chart.lock`, `.helmignore`, and `crds/`), rejects offline-invisible template
  directives (`lookup`, `tpl`, `.Capabilities`, `.Release.IsUpgrade`,
  `.Release.IsInstall`, dynamic root-context access, and non-trivial
  `.Release.*` expressions) across all files under `templates/`, and runs
  `helm template` with a scrubbed environment, disabled plugins/registries,
  strict wall-clock timeout, guaranteed process-group cleanup, and bounded
  output capture.
- Any validation error, timeout, or oversized output returns HTTP 422 so the
  caller (`risk_classifier.helm`) fails closed to `unsupported`.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import io
import json
import logging
import math
import os
import posixpath
import re
import selectors
import shutil
import signal
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

LOGGER = logging.getLogger("helm_renderer")

ENV_HOST = "HELM_RENDERER_HOST"
ENV_PORT = "HELM_RENDERER_PORT"
ENV_HELM_BIN = "HELM_BIN"
ENV_TIMEOUT_SECONDS = "HELM_RENDERER_TIMEOUT_SECONDS"
ENV_TMP_DIR = "HELM_RENDERER_TMP_DIR"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8091
MIN_PORT = 1
MAX_PORT = 65535
DEFAULT_HELM_BIN = "helm"
DEFAULT_RELEASE_NAME = "release"
DEFAULT_NAMESPACE = "kubeagents-unknown-namespace"
DEFAULT_KUBE_VERSION_PRIMARY = "1.30.0"
DEFAULT_KUBE_VERSION_BACKSTOP = "1.25.0"
DEFAULT_PATH_ENV = "/usr/local/bin:/usr/bin:/bin"
DISABLED_PATH_SENTINEL = "/nonexistent"

HEALTHZ_PATH = "/healthz"
RENDER_PATH = "/v1/render"
TMPDIR_PREFIX = "helm-render-"
TMPDIR_REDACT_PLACEHOLDER = "<tmpdir>"
TMPDIR_MODE = 0o700
EXTRACTED_FILE_MODE = 0o600
CHART_FILENAME = "Chart.yaml"
CHART_FILENAME_LOWER = "chart.yaml"
TEMPLATES_DIRNAME = "templates"
CHARTS_DIRNAME = "charts"
CRDS_DIRNAME = "crds"

MAX_ARCHIVE_BYTES = 4 * 1024 * 1024  # 4 MiB raw tar
MAX_REQUEST_BYTES = 6 * 1024 * 1024  # 6 MiB JSON wrapper around base64 tar
MAX_TAR_MEMBERS = 250
MAX_MEMBER_BYTES = 1 * 1024 * 1024  # 1 MiB per file
MAX_UNCOMPRESSED_BYTES = 4 * 1024 * 1024  # 4 MiB total extracted
MAX_OUTPUT_BYTES = 1 * 1024 * 1024  # 1 MiB rendered YAML stdout
MAX_STDERR_BYTES = 8 * 1024
MAX_VALUES_FILES = 8
MAX_CONCURRENT_RENDERS = 4
MAX_ACTIVE_CONNECTIONS = 16
MAX_YAML_NODES = 10_000
MAX_YAML_DEPTH = 32
MAX_ERROR_DETAIL_CHARS = 200
MAX_CONTENT_LENGTH_DIGITS = 16
MAX_TEMPLATE_TOKENS = 50_000
MAX_TEMPLATE_AST_DEPTH = 64
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 60.0
DEFAULT_REQUEST_READ_TIMEOUT_SECONDS = 10.0
MIN_SOCKET_TIMEOUT_SECONDS = 0.05
PROCESS_REAP_TIMEOUT_SECONDS = 2.0
PROCESS_EXIT_POLL_INTERVAL_SECONDS = 0.01
SELECTOR_POLL_INTERVAL_SECONDS = 0.25
PIPE_READ_CHUNK_BYTES = 65536
HTTP_READ_CHUNK_BYTES = 65536

_ASCII_SPACE = 0x20
_ASCII_DEL = 0x7F
_C1_CTRL_END = 0x9F
_SURROGATE_START = 0xD800
_SURROGATE_END = 0xDFFF

_ASCII_DIGITS_RE = re.compile(r"\A[0-9]+\Z")
_DNS_LABEL_RE = re.compile(r"\A[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?\Z")
_RELEASE_NAME_RE = re.compile(r"\A[a-z0-9](?:[-a-z0-9]{0,51}[a-z0-9])?\Z")
_SAFE_DEP_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_OPAQUE_ARCHIVE_SUFFIXES = (".tgz", ".tar.gz", ".tar", ".zip")
_VALUES_SUFFIXES = (".yaml", ".yml")
_DISALLOWED_CHART_FILES_LOWER = frozenset(
    {"requirements.yaml", "requirements.lock", "chart.lock", ".helmignore", "values.schema.json"}
)
_ALLOWED_PAX_KEYS = frozenset({"comment", "path", "size", "mtime"})
_ALLOWED_YAML_TAGS = frozenset(
    {
        "tag:yaml.org,2002:null",
        "tag:yaml.org,2002:bool",
        "tag:yaml.org,2002:int",
        "tag:yaml.org,2002:float",
        "tag:yaml.org,2002:str",
        "tag:yaml.org,2002:seq",
        "tag:yaml.org,2002:map",
    }
)
# Strict allow-list of pure, deterministic Go text/template + Sprig + Helm functions.
# Cluster-querying (`lookup`), dynamic template eval (`tpl`), clock/time (`now`, `date*`,
# `unixEpoch`, `ago`, `toDate`), randomness (`rand*`, `uuidv4`, `shuffle`, `gen*`), and
# environment/network functions are intentionally excluded and fail closed.
_ALLOWED_TEMPLATE_FUNCS = frozenset(
    {
        # Go text/template builtins
        "and",
        "or",
        "not",
        "eq",
        "ne",
        "lt",
        "le",
        "gt",
        "ge",
        "len",
        "index",
        "slice",
        "print",
        "printf",
        "println",
        "urlquery",
        "html",
        "js",
        # Helm helpers
        "include",
        "toYaml",
        "fromYaml",
        "fromYamlArray",
        "toJson",
        "fromJson",
        "fromJsonArray",
        "toToml",
        "fromToml",
        "required",
        "fail",
        # Sprig pure strings
        "trim",
        "trimAll",
        "trimSuffix",
        "trimPrefix",
        "upper",
        "lower",
        "title",
        "untitle",
        "repeat",
        "substr",
        "nospace",
        "trunc",
        "abbrev",
        "abbrevboth",
        "initials",
        "wrap",
        "wrapWith",
        "contains",
        "hasPrefix",
        "hasSuffix",
        "quote",
        "squote",
        "cat",
        "indent",
        "nindent",
        "replace",
        "plural",
        "snakecase",
        "camelcase",
        "kebabcase",
        "swapcase",
        "regexMatch",
        "mustRegexMatch",
        "regexFindAll",
        "mustRegexFindAll",
        "regexFind",
        "mustRegexFind",
        "regexReplaceAll",
        "mustRegexReplaceAll",
        "regexReplaceAllLiteral",
        "mustRegexReplaceAllLiteral",
        "regexSplit",
        "mustRegexSplit",
        "regexQuoteMeta",
        "split",
        "splitList",
        "splitn",
        "join",
        "sortAlpha",
        "toString",
        "toStrings",
        # Sprig pure math/conversion
        "add",
        "add1",
        "sub",
        "div",
        "mod",
        "mul",
        "max",
        "min",
        "floor",
        "ceil",
        "round",
        "atoi",
        "int",
        "int64",
        "float64",
        "seq",
        "until",
        "untilStep",
        "addf",
        "add1f",
        "subf",
        "divf",
        "mulf",
        "maxf",
        "minf",
        # Sprig pure defaults/logic
        "default",
        "empty",
        "coalesce",
        "all",
        "any",
        "compact",
        "ternary",
        "typeOf",
        "typeIs",
        "typeIsLike",
        "kindOf",
        "kindIs",
        "deepEqual",
        "semver",
        "semverCompare",
        # Sprig pure lists/dicts
        "list",
        "first",
        "mustFirst",
        "rest",
        "mustRest",
        "last",
        "mustLast",
        "initial",
        "mustInitial",
        "append",
        "mustAppend",
        "prepend",
        "mustPrepend",
        "concat",
        "reverse",
        "mustReverse",
        "uniq",
        "mustUniq",
        "without",
        "mustWithout",
        "has",
        "mustHas",
        "mustSlice",
        "chunk",
        "dict",
        "get",
        "set",
        "unset",
        "hasKey",
        "pluck",
        "dig",
        "merge",
        "mustMerge",
        "mergeOverwrite",
        "mustMergeOverwrite",
        "keys",
        "pick",
        "omit",
        "values",
        "deepCopy",
        "mustDeepCopy",
        # Sprig deterministic encoding/hashing
        "b64enc",
        "b64dec",
        "b32enc",
        "b32dec",
        "sha1sum",
        "sha256sum",
        "adler32sum",
        "toPrettyJson",
        "toRawJson",
        # Sprig pure path/url
        "base",
        "dir",
        "ext",
        "clean",
        "isAbs",
        "osBase",
        "osDir",
        "osExt",
        "osClean",
        "osIsAbs",
        "urlParse",
        "urlJoin",
    }
)
# Functions that may format/emit a `.Release.Name`/`.Release.Namespace`-derived value
# without inspecting or branching on it.
_RELEASE_TAINT_FORMAT_FUNCS = frozenset(
    {
        "print",
        "printf",
        "println",
        "quote",
        "squote",
        "indent",
        "nindent",
        "trunc",
        "trimSuffix",
        "trimPrefix",
        "trim",
        "trimAll",
        "lower",
        "upper",
        "title",
        "untitle",
        "cat",
        "toString",
        "toYaml",
        "toJson",
        "toPrettyJson",
        "toRawJson",
        "b64enc",
        "urlquery",
        "html",
        "js",
    }
)
_FULLNAME_SAFE_PRINTF_FORMATS = frozenset({"%s-%s", "%s.%s", "%s_%s"})
_MIN_FULLNAME_TRUNC_LEN = 16
_SAFE_ROOT_FIELDS = frozenset({"Values", "Chart", "Files", "Template"})
_TAINT_SAFE = "safe"
_TAINT_RELEASE = "release"
_TAINT_ROOT = "root"

_BaseYAMLLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class _StrictChartYAMLLoader(_BaseYAMLLoader):
    """SafeLoader subclass rejecting merge keys, non-string keys, and duplicate keys."""


def _construct_strict_mapping(loader: Any, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
    if not isinstance(node, yaml.MappingNode):
        raise RenderValidationError("expected YAML mapping")
    mapping: dict[str, Any] = {}
    for key_node, value_node in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            raise RenderValidationError("YAML merge keys are not allowed in Chart.yaml")
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise RenderValidationError("Chart.yaml mapping keys must be strings")
        if key == "<<" and not getattr(key_node, "style", None):
            raise RenderValidationError("YAML merge keys are not allowed in Chart.yaml")
        if key in mapping:
            raise RenderValidationError(f"duplicate key {key!r} in Chart.yaml")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictChartYAMLLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_strict_mapping,
)
_StrictChartYAMLLoader.yaml_implicit_resolvers = {
    k: [(tag, rx) for tag, rx in v if tag not in ("tag:yaml.org,2002:merge", "tag:yaml.org,2002:value")]
    for k, v in _BaseYAMLLoader.yaml_implicit_resolvers.items()
}


class RenderValidationError(ValueError):
    """Raised when a render request or chart archive violates safety bounds."""


def _has_control_or_surrogate(value: str, *, allow_whitespace: bool = False) -> bool:
    for ch in value:
        cp = ord(ch)
        if _SURROGATE_START <= cp <= _SURROGATE_END:
            return True
        if cp == 0:
            return True
        if cp < _ASCII_SPACE:
            if allow_whitespace and ch in ("\t", "\n", "\r"):
                continue
            return True
        if _ASCII_DEL <= cp <= _C1_CTRL_END:
            return True
    return False


def _sanitize_control_chars(value: str) -> str:
    """Escape ASCII C0, DEL, and C1 control characters to prevent log/output injection."""
    out: list[str] = []
    for ch in value:
        cp = ord(ch)
        if cp < _ASCII_SPACE or _ASCII_DEL <= cp <= _C1_CTRL_END:
            out.append(f"\\x{cp:02x}")
        else:
            out.append(ch)
    return "".join(out)


def _validate_timeout_seconds(timeout_seconds: Any) -> float:
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
        or timeout_seconds > MAX_TIMEOUT_SECONDS
    ):
        raise RenderValidationError(
            f"timeout_seconds must be a finite number in (0, {MAX_TIMEOUT_SECONDS}]"
        )
    return float(timeout_seconds)


def _validate_rel_path(raw: Any, *, field: str, allow_empty: bool = False) -> str:
    if not isinstance(raw, str):
        raise RenderValidationError(f"{field} must be a string")
    if _has_control_or_surrogate(raw) or "\\" in raw or raw.strip() != raw:
        raise RenderValidationError(f"{field} contains disallowed characters")
    if not raw:
        if allow_empty:
            return ""
        raise RenderValidationError(f"{field} must not be empty")
    if raw.startswith("/") or raw.startswith("-"):
        raise RenderValidationError(f"{field} must be a relative non-flag path")
    norm = posixpath.normpath(raw)
    if norm == ".":
        if allow_empty:
            return ""
        raise RenderValidationError(f"{field} must not be '.'")
    if norm == ".." or norm.startswith("../") or norm.startswith("/") or norm.startswith("-"):
        raise RenderValidationError(f"{field} escapes archive root")
    for part in norm.split("/"):
        if part in ("", ".", ".."):
            raise RenderValidationError(f"{field} contains invalid segment")
    return norm


def _is_under_dir(path: str, directory: str) -> bool:
    if not directory:
        return True
    return path == directory or path.startswith(directory + "/")


def _validate_pax_headers(headers: Any, *, context: str) -> None:
    if not headers:
        return
    if not isinstance(headers, dict):
        raise RenderValidationError(f"invalid PAX headers in {context}")
    for key, val in headers.items():
        if not isinstance(key, str) or key not in _ALLOWED_PAX_KEYS:
            raise RenderValidationError(f"disallowed PAX header key {key!r} in {context}")
        if not isinstance(val, str) or _has_control_or_surrogate(val):
            raise RenderValidationError(f"disallowed PAX header value for {key!r} in {context}")


def _extract_safe_tar(archive_bytes: bytes, dest_root: Path, norm_chart_dir: str) -> set[str]:
    """Validate and extract only regular files and directories inside `norm_chart_dir`."""
    if len(archive_bytes) > MAX_ARCHIVE_BYTES:
        raise RenderValidationError(f"archive exceeds {MAX_ARCHIVE_BYTES} bytes")

    extracted_files: set[str] = set()
    extracted_dirs: set[str] = set()
    member_count = 0
    total_bytes = 0
    root_resolved = dest_root.resolve()

    try:
        tf = tarfile.open(
            fileobj=io.BytesIO(archive_bytes),
            mode="r:",
            encoding="utf-8",
            errors="strict",
        )
    except (tarfile.TarError, UnicodeDecodeError, ValueError) as exc:
        raise RenderValidationError(f"invalid tar archive: {type(exc).__name__}") from exc

    with tf:
        _validate_pax_headers(tf.pax_headers, context="archive")
        try:
            for member in tf:
                member_count += 1
                if member_count > MAX_TAR_MEMBERS:
                    raise RenderValidationError(f"archive exceeds {MAX_TAR_MEMBERS} members")
                if member.issparse():
                    raise RenderValidationError(f"sparse tar member {member.name!r} is not supported")
                _validate_pax_headers(member.pax_headers, context="tar member")
                if (
                    member.issym()
                    or member.islnk()
                    or member.ischr()
                    or member.isblk()
                    or member.isfifo()
                ):
                    raise RenderValidationError(f"disallowed tar member type for {member.name!r}")
                if not (member.isfile() or member.isdir()):
                    raise RenderValidationError(f"unsupported tar member type for {member.name!r}")

                raw_name = member.name
                if raw_name.startswith("./"):
                    raw_name = raw_name[2:]
                if member.isdir():
                    if raw_name in ("", ".", "/"):
                        continue
                    norm = _validate_rel_path(raw_name.rstrip("/"), field="tar directory")
                    if norm_chart_dir and not (
                        _is_under_dir(norm, norm_chart_dir) or _is_under_dir(norm_chart_dir, norm)
                    ):
                        raise RenderValidationError(f"tar directory {norm!r} is outside chart_dir")
                    if norm in extracted_files:
                        raise RenderValidationError(f"tar directory {norm!r} collides with file")
                    target = (root_resolved / norm).resolve()
                    if not target.is_relative_to(root_resolved):
                        raise RenderValidationError(f"tar directory {norm!r} escapes temp root")
                    try:
                        target.mkdir(parents=True, exist_ok=True)
                    except OSError as exc:
                        raise RenderValidationError(
                            f"could not create directory {norm!r}: {type(exc).__name__}"
                        ) from exc
                    extracted_dirs.add(norm)
                    continue

                if raw_name.endswith("/"):
                    raise RenderValidationError(f"regular tar member {member.name!r} ends with '/'")
                norm = _validate_rel_path(raw_name, field="tar member")
                if norm_chart_dir and not norm.startswith(norm_chart_dir + "/"):
                    raise RenderValidationError(f"tar member {norm!r} is outside chart_dir")
                if norm in extracted_files or norm in extracted_dirs:
                    raise RenderValidationError(f"duplicate or colliding tar member {norm!r}")
                parent_rel = posixpath.dirname(norm)
                while parent_rel:
                    if parent_rel in extracted_files:
                        raise RenderValidationError(f"tar member {norm!r} collides with file parent")
                    parent_rel = posixpath.dirname(parent_rel)

                target = (root_resolved / norm).resolve()
                if not target.is_relative_to(root_resolved):
                    raise RenderValidationError(f"tar member {norm!r} escapes temp root")

                if member.size < 0 or member.size > MAX_MEMBER_BYTES:
                    raise RenderValidationError(
                        f"tar member {norm!r} exceeds {MAX_MEMBER_BYTES} bytes"
                    )
                if total_bytes + member.size > MAX_UNCOMPRESSED_BYTES:
                    raise RenderValidationError(
                        f"uncompressed archive exceeds {MAX_UNCOMPRESSED_BYTES} bytes"
                    )

                src = tf.extractfile(member)
                if src is None:
                    raise RenderValidationError(f"could not read tar member {norm!r}")
                data = src.read(MAX_MEMBER_BYTES + 1)
                if len(data) != member.size or len(data) > MAX_MEMBER_BYTES:
                    raise RenderValidationError(f"tar member {norm!r} size mismatch")
                total_bytes += len(data)
                if total_bytes > MAX_UNCOMPRESSED_BYTES:
                    raise RenderValidationError(
                        f"uncompressed archive exceeds {MAX_UNCOMPRESSED_BYTES} bytes"
                    )

                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(target, flags, EXTRACTED_FILE_MODE)
                except OSError as exc:
                    raise RenderValidationError(
                        f"could not write tar member {norm!r}: {type(exc).__name__}"
                    ) from exc
                try:
                    with os.fdopen(fd, "wb") as fp:
                        fp.write(data)
                except OSError as exc:
                    raise RenderValidationError(
                        f"could not flush tar member {norm!r}: {type(exc).__name__}"
                    ) from exc
                extracted_files.add(norm)
        except (tarfile.TarError, UnicodeDecodeError, ValueError) as exc:
            if isinstance(exc, RenderValidationError):
                raise
            raise RenderValidationError(f"invalid tar member: {type(exc).__name__}") from exc

    return extracted_files


def _load_strict_chart_yaml(text: str, rel_path: str) -> dict[str, Any]:
    """Parse `Chart.yaml` rejecting aliases, anchors, merge keys, custom tags, and duplicate keys."""
    if _has_control_or_surrogate(text, allow_whitespace=True):
        raise RenderValidationError(f"{rel_path!r} contains disallowed control characters")
    doc_count = 0
    node_count = 0
    depth = 0
    try:
        for ev in yaml.parse(text, Loader=_BaseYAMLLoader):
            if isinstance(ev, yaml.DocumentStartEvent):
                doc_count += 1
                if doc_count > 1:
                    raise RenderValidationError(f"{rel_path!r} must contain a single YAML document")
            elif isinstance(ev, yaml.AliasEvent):
                raise RenderValidationError(f"YAML aliases are not allowed in {rel_path!r}")
            elif isinstance(ev, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                if ev.anchor:
                    raise RenderValidationError(f"YAML anchors are not allowed in {rel_path!r}")
                if ev.tag is not None and ev.tag not in _ALLOWED_YAML_TAGS:
                    raise RenderValidationError(f"disallowed YAML tag {ev.tag!r} in {rel_path!r}")
                depth += 1
                node_count += 1
                if depth > MAX_YAML_DEPTH or node_count > MAX_YAML_NODES:
                    raise RenderValidationError(f"{rel_path!r} exceeds YAML complexity limits")
            elif isinstance(ev, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth = max(0, depth - 1)
            elif isinstance(ev, yaml.ScalarEvent):
                if ev.anchor:
                    raise RenderValidationError(f"YAML anchors are not allowed in {rel_path!r}")
                if ev.tag is not None and ev.tag not in _ALLOWED_YAML_TAGS:
                    raise RenderValidationError(f"disallowed YAML tag {ev.tag!r} in {rel_path!r}")
                node_count += 1
                if node_count > MAX_YAML_NODES:
                    raise RenderValidationError(f"{rel_path!r} exceeds YAML node limit")
        doc = yaml.load(text, Loader=_StrictChartYAMLLoader)  # noqa: S506 — hardened SafeLoader subclass
    except RenderValidationError:
        raise
    except (yaml.YAMLError, ValueError) as exc:
        raise RenderValidationError(f"invalid {rel_path!r}: {type(exc).__name__}") from exc
    if not isinstance(doc, dict):
        raise RenderValidationError(f"{rel_path!r} must be a YAML mapping")
    return doc


def _casefold_mapping_unique(mapping: dict[str, Any], *, context: str) -> dict[str, Any]:
    """Build a case-folded key map, failing closed on case-insensitive duplicate keys."""
    folded: dict[str, Any] = {}
    for k, v in mapping.items():
        if not isinstance(k, str):
            raise RenderValidationError(f"{context} keys must be strings")
        lk = k.casefold()
        if lk in folded:
            raise RenderValidationError(f"{context} contains case-folded duplicate key {k!r}")
        folded[lk] = v
    return folded


_TEMPLATE_KEYWORDS = frozenset(
    {"if", "else", "end", "range", "with", "define", "template", "block", "break", "continue"}
)


@dataclasses.dataclass(frozen=True)
class _TmplToken:
    kind: str  # TEXT, LDELIM, RDELIM, KW, IDENT, VAR, FIELD, DOT, STRING, NUMBER, BOOL, NIL, LPAREN, RPAREN, PIPE, COMMA, DECLARE, ASSIGN, EOF
    value: Any
    adjacent: bool = False


@dataclasses.dataclass(frozen=True)
class _TextNode:
    text: str


@dataclasses.dataclass(frozen=True)
class _ListNode:
    nodes: tuple[Any, ...]


@dataclasses.dataclass(frozen=True)
class _ActionNode:
    pipe: _PipeNode


@dataclasses.dataclass(frozen=True)
class _IfNode:
    pipe: _PipeNode
    then_list: _ListNode
    else_list: _ListNode | None


@dataclasses.dataclass(frozen=True)
class _WithNode:
    pipe: _PipeNode
    then_list: _ListNode
    else_list: _ListNode | None


@dataclasses.dataclass(frozen=True)
class _RangeNode:
    pipe: _PipeNode
    then_list: _ListNode
    else_list: _ListNode | None


@dataclasses.dataclass(frozen=True)
class _TemplateNode:
    name: str
    pipe: _PipeNode | None


@dataclasses.dataclass(frozen=True)
class _DefineNode:
    name: str
    body: _ListNode


@dataclasses.dataclass(frozen=True)
class _BlockNode:
    name: str
    pipe: _PipeNode
    body: _ListNode


@dataclasses.dataclass(frozen=True)
class _ControlFlowNode:
    kind: str  # "break" or "continue"


@dataclasses.dataclass(frozen=True)
class _PipeNode:
    decls: tuple[tuple[str, bool], ...]  # (var_name, is_declare)
    cmds: tuple[_CommandNode, ...]


@dataclasses.dataclass(frozen=True)
class _CommandNode:
    args: tuple[Any, ...]


@dataclasses.dataclass(frozen=True)
class _IdentNode:
    name: str


@dataclasses.dataclass(frozen=True)
class _DotNode:
    pass


@dataclasses.dataclass(frozen=True)
class _FieldNode:
    idents: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class _VarNode:
    name: str  # "$" or "$foo"
    idents: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class _ChainNode:
    node: Any
    idents: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class _PipeExprNode:
    pipe: _PipeNode


@dataclasses.dataclass(frozen=True)
class _LiteralNode:
    kind: str  # "string", "number", "bool", "nil"
    value: Any


def _unescape_go_string(raw: str, rel_path: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            raise RenderValidationError(f"unterminated string escape in {rel_path!r}")
        esc = raw[i]
        i += 1
        simple = {
            "a": "\a",
            "b": "\b",
            "f": "\f",
            "n": "\n",
            "r": "\r",
            "t": "\t",
            "v": "\v",
            "\\": "\\",
            '"': '"',
            "'": "'",
        }
        if esc in simple:
            out.append(simple[esc])
        elif esc == "x" and i + 2 <= n:
            try:
                out.append(chr(int(raw[i : i + 2], 16)))
            except ValueError as exc:
                raise RenderValidationError(f"invalid hex escape in {rel_path!r}") from exc
            i += 2
        elif esc == "u" and i + 4 <= n:
            try:
                out.append(chr(int(raw[i : i + 4], 16)))
            except ValueError as exc:
                raise RenderValidationError(f"invalid unicode escape in {rel_path!r}") from exc
            i += 4
        elif esc == "U" and i + 8 <= n:
            try:
                out.append(chr(int(raw[i : i + 8], 16)))
            except ValueError as exc:
                raise RenderValidationError(f"invalid unicode escape in {rel_path!r}") from exc
            i += 8
        elif "0" <= esc <= "7":
            oct_digits = esc
            for _ in range(2):
                if i < n and "0" <= raw[i] <= "7":
                    oct_digits += raw[i]
                    i += 1
            out.append(chr(int(oct_digits, 8)))
        else:
            raise RenderValidationError(f"unsupported string escape \\{esc} in {rel_path!r}")
    return "".join(out)


def _is_go_ident_start(ch: str) -> bool:
    return ch == "_" or ch.isalpha()


def _is_go_ident_cont(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _lex_go_template(text: str, rel_path: str) -> list[_TmplToken]:
    """Tokenize a Go `text/template` document into a token stream."""
    tokens: list[_TmplToken] = []
    n = len(text)
    i = 0

    def emit(kind: str, value: Any, *, adjacent: bool = False) -> None:
        if len(tokens) >= MAX_TEMPLATE_TOKENS:
            raise RenderValidationError(f"template {rel_path!r} exceeds token limit")
        tokens.append(_TmplToken(kind, value, adjacent=adjacent))

    while i < n:
        start = text.find("{{", i)
        if start == -1:
            if i < n:
                emit("TEXT", text[i:])
            break
        if start > i:
            emit("TEXT", text[i:start])
        j = start + 2
        if j < n and text[j] == "-" and j + 1 < n and text[j + 1].isspace():
            j += 1
        while j < n and text[j].isspace():
            j += 1
        # Pure template comment `{{/* ... */}}`
        if text.startswith("/*", j):
            end_c = text.find("*/", j + 2)
            if end_c == -1:
                raise RenderValidationError(f"unclosed Go template comment in {rel_path!r}")
            k = end_c + 2
            while k < n and text[k].isspace():
                k += 1
            if k < n and text[k] == "-":
                k += 1
            if not text.startswith("}}", k):
                raise RenderValidationError(f"malformed Go template comment in {rel_path!r}")
            i = k + 2
            continue

        emit("LDELIM", "{{")
        closed = False
        saw_space = True
        while j < n:
            ch = text[j]
            if ch.isspace():
                saw_space = True
                j += 1
                continue
            is_adj = not saw_space
            saw_space = False
            if text.startswith("/*", j):
                end_c = text.find("*/", j + 2)
                if end_c == -1:
                    raise RenderValidationError(f"unclosed Go template comment in {rel_path!r}")
                j = end_c + 2
                continue
            if ch == "-" and j + 2 < n and text[j + 1] == "}" and text[j + 2] == "}":
                emit("RDELIM", "}}")
                i = j + 3
                closed = True
                break
            if ch == "}" and j + 1 < n and text[j + 1] == "}":
                emit("RDELIM", "}}")
                i = j + 2
                closed = True
                break
            if ch == "(":
                emit("LPAREN", "(")
                j += 1
                continue
            if ch == ")":
                emit("RPAREN", ")")
                j += 1
                continue
            if ch == "|":
                emit("PIPE", "|")
                j += 1
                continue
            if ch == ",":
                emit("COMMA", ",")
                j += 1
                continue
            if ch == ":" and j + 1 < n and text[j + 1] == "=":
                emit("DECLARE", ":=")
                j += 2
                continue
            if ch == "=":
                emit("ASSIGN", "=")
                j += 1
                continue
            if ch == '"':
                k = j + 1
                while k < n:
                    if text[k] == "\\":
                        k += 2
                        continue
                    if text[k] == '"':
                        break
                    if text[k] == "\n":
                        raise RenderValidationError(f"unterminated quoted string in {rel_path!r}")
                    k += 1
                if k >= n or text[k] != '"':
                    raise RenderValidationError(f"unterminated quoted string in {rel_path!r}")
                emit("STRING", _unescape_go_string(text[j + 1 : k], rel_path))
                j = k + 1
                continue
            if ch == "`":
                k = text.find("`", j + 1)
                if k == -1:
                    raise RenderValidationError(f"unterminated raw string in {rel_path!r}")
                emit("STRING", text[j + 1 : k])
                j = k + 1
                continue
            if ch == "'":
                k = j + 1
                while k < n:
                    if text[k] == "\\":
                        k += 2
                        continue
                    if text[k] == "'":
                        break
                    if text[k] == "\n":
                        raise RenderValidationError(f"unterminated rune literal in {rel_path!r}")
                    k += 1
                if k >= n or text[k] != "'":
                    raise RenderValidationError(f"unterminated rune literal in {rel_path!r}")
                emit("NUMBER", 0)
                j = k + 1
                continue
            if ch == "$":
                k = j + 1
                while k < n and _is_go_ident_cont(text[k]):
                    k += 1
                emit("VAR", text[j:k])
                j = k
                continue
            if ch == ".":
                if j + 1 < n and _is_go_ident_start(text[j + 1]):
                    k = j + 1
                    while k < n and _is_go_ident_cont(text[k]):
                        k += 1
                    emit("FIELD", text[j + 1 : k], adjacent=is_adj)
                    j = k
                    continue
                if j + 1 < n and text[j + 1].isdigit():
                    k = j + 1
                    while k < n and (text[k].isalnum() or text[k] in "._+-"):
                        if text[k] in "+-" and text[k - 1] not in "eEpP":
                            break
                        k += 1
                    emit("NUMBER", text[j:k])
                    j = k
                    continue
                emit("DOT", ".")
                j += 1
                continue
            if ch.isdigit() or (ch in "+-" and j + 1 < n and (text[j + 1].isdigit() or text[j + 1] == ".")):
                k = j + 1
                while k < n and (text[k].isalnum() or text[k] in "._+-"):
                    if text[k] in "+-" and text[k - 1] not in "eEpP":
                        break
                    k += 1
                raw_num = text[j:k]
                num_val: Any = raw_num
                try:
                    num_val = int(raw_num.replace("_", ""), 0)
                except ValueError:
                    pass
                emit("NUMBER", num_val)
                j = k
                continue
            if _is_go_ident_start(ch):
                k = j + 1
                while k < n and _is_go_ident_cont(text[k]):
                    k += 1
                word = text[j:k]
                if word in _TEMPLATE_KEYWORDS:
                    emit("KW", word)
                elif word == "true":
                    emit("BOOL", True)
                elif word == "false":
                    emit("BOOL", False)
                elif word == "nil":
                    emit("NIL", None)
                else:
                    emit("IDENT", word)
                j = k
                continue
            raise RenderValidationError(f"unexpected character {ch!r} in template action in {rel_path!r}")
        if not closed:
            raise RenderValidationError(f"unclosed Go template action in {rel_path!r}")

    emit("EOF", None)
    return tokens


class _GoTemplateParser:
    """Recursive-descent parser for Go `text/template` syntax."""

    def __init__(self, tokens: list[_TmplToken], rel_path: str) -> None:
        self._tokens = tokens
        self._rel_path = rel_path
        self._pos = 0
        self._depth = 0

    def _peek(self, offset: int = 0) -> _TmplToken:
        idx = self._pos + offset
        if idx >= len(self._tokens):
            return self._tokens[-1]
        return self._tokens[idx]

    def _next(self) -> _TmplToken:
        tok = self._peek()
        if self._pos < len(self._tokens) - 1:
            self._pos += 1
        return tok

    def _expect(self, kind: str, value: Any = None) -> _TmplToken:
        tok = self._next()
        if tok.kind != kind or (value is not None and tok.value != value):
            raise RenderValidationError(
                f"unexpected template token {tok.kind}({tok.value!r}) in {self._rel_path!r}"
            )
        return tok

    def parse(self) -> _ListNode:
        body, stop = self._parse_list(stop_keywords=frozenset())
        if stop is not None:
            raise RenderValidationError(f"unexpected {stop!r} in {self._rel_path!r}")
        return body

    def _parse_list(self, *, stop_keywords: frozenset[str]) -> tuple[_ListNode, str | None]:
        self._depth += 1
        if self._depth > MAX_TEMPLATE_AST_DEPTH:
            raise RenderValidationError(f"template {self._rel_path!r} exceeds nesting depth limit")
        nodes: list[Any] = []
        try:
            while True:
                tok = self._peek()
                if tok.kind == "EOF":
                    if stop_keywords:
                        raise RenderValidationError(f"unclosed template block in {self._rel_path!r}")
                    return _ListNode(tuple(nodes)), None
                if tok.kind == "TEXT":
                    nodes.append(_TextNode(self._next().value))
                    continue
                if tok.kind != "LDELIM":
                    raise RenderValidationError(
                        f"unexpected token {tok.kind} in {self._rel_path!r}"
                    )
                self._next()  # consume LDELIM
                head = self._peek()
                if head.kind == "KW" and head.value in stop_keywords:
                    kw = self._next().value
                    return _ListNode(tuple(nodes)), kw
                nodes.append(self._parse_action())
        finally:
            self._depth -= 1

    def _parse_action(self) -> Any:
        tok = self._peek()
        if tok.kind == "KW":
            kw = tok.value
            if kw == "if":
                self._next()
                return self._parse_branch("if")
            if kw == "with":
                self._next()
                return self._parse_branch("with")
            if kw == "range":
                self._next()
                return self._parse_branch("range")
            if kw == "define":
                self._next()
                name = self._expect("STRING").value
                self._expect("RDELIM")
                body, stop = self._parse_list(stop_keywords=frozenset({"end"}))
                if stop != "end":
                    raise RenderValidationError(f"unclosed define in {self._rel_path!r}")
                self._expect("RDELIM")
                return _DefineNode(name=name, body=body)
            if kw == "block":
                self._next()
                name = self._expect("STRING").value
                pipe = self._parse_pipeline(end_kinds=frozenset({"RDELIM"}))
                self._expect("RDELIM")
                body, stop = self._parse_list(stop_keywords=frozenset({"end"}))
                if stop != "end":
                    raise RenderValidationError(f"unclosed block in {self._rel_path!r}")
                self._expect("RDELIM")
                return _BlockNode(name=name, pipe=pipe, body=body)
            if kw == "template":
                self._next()
                name = self._expect("STRING").value
                pipe: _PipeNode | None = None
                if self._peek().kind != "RDELIM":
                    pipe = self._parse_pipeline(end_kinds=frozenset({"RDELIM"}))
                self._expect("RDELIM")
                return _TemplateNode(name=name, pipe=pipe)
            if kw in ("break", "continue"):
                self._next()
                self._expect("RDELIM")
                return _ControlFlowNode(kind=kw)
            raise RenderValidationError(f"unexpected keyword {kw!r} in {self._rel_path!r}")

        pipe = self._parse_pipeline(end_kinds=frozenset({"RDELIM"}))
        self._expect("RDELIM")
        return _ActionNode(pipe=pipe)

    def _parse_branch(self, kind: str) -> Any:
        pipe = self._parse_pipeline(end_kinds=frozenset({"RDELIM"}))
        self._expect("RDELIM")
        then_list, stop = self._parse_list(stop_keywords=frozenset({"else", "end"}))
        else_list: _ListNode | None = None
        if stop == "else":
            nxt = self._peek()
            if nxt.kind == "KW" and nxt.value == kind and kind in ("if", "with"):
                self._next()
                nested = self._parse_branch(kind)
                else_list = _ListNode((nested,))
                return _IfNode(pipe, then_list, else_list) if kind == "if" else _WithNode(pipe, then_list, else_list)
            self._expect("RDELIM")
            else_list, stop = self._parse_list(stop_keywords=frozenset({"end"}))
        if stop != "end":
            raise RenderValidationError(f"unclosed {kind} block in {self._rel_path!r}")
        self._expect("RDELIM")
        if kind == "if":
            return _IfNode(pipe=pipe, then_list=then_list, else_list=else_list)
        if kind == "with":
            return _WithNode(pipe=pipe, then_list=then_list, else_list=else_list)
        return _RangeNode(pipe=pipe, then_list=then_list, else_list=else_list)

    def _parse_pipeline(self, *, end_kinds: frozenset[str]) -> _PipeNode:
        self._depth += 1
        if self._depth > MAX_TEMPLATE_AST_DEPTH:
            raise RenderValidationError(f"template {self._rel_path!r} exceeds expression depth limit")
        try:
            decls: list[tuple[str, bool]] = []
            # Look ahead for `$v :=`, `$v =`, `$k, $v :=`, `$k, $v =`
            if self._peek(0).kind == "VAR":
                if self._peek(1).kind in ("DECLARE", "ASSIGN"):
                    v1 = self._next().value
                    op = self._next().kind
                    decls.append((v1, op == "DECLARE"))
                elif (
                    self._peek(1).kind == "COMMA"
                    and self._peek(2).kind == "VAR"
                    and self._peek(3).kind in ("DECLARE", "ASSIGN")
                ):
                    v1 = self._next().value
                    self._next()  # COMMA
                    v2 = self._next().value
                    op = self._next().kind
                    decls.append((v1, op == "DECLARE"))
                    decls.append((v2, op == "DECLARE"))

            cmds: list[_CommandNode] = []
            while True:
                cmds.append(self._parse_command(end_kinds=end_kinds | frozenset({"PIPE"})))
                if self._peek().kind == "PIPE":
                    self._next()
                    continue
                if self._peek().kind in end_kinds:
                    break
                raise RenderValidationError(
                    f"unexpected token {self._peek().kind}({self._peek().value!r}) in pipeline in {self._rel_path!r}"
                )
            return _PipeNode(decls=tuple(decls), cmds=tuple(cmds))
        finally:
            self._depth -= 1

    def _parse_command(self, *, end_kinds: frozenset[str]) -> _CommandNode:
        args: list[Any] = []
        while self._peek().kind not in end_kinds:
            tok = self._peek()
            if tok.kind == "EOF":
                raise RenderValidationError(f"unexpected EOF in template command in {self._rel_path!r}")
            node = self._parse_operand()
            # Optional `.Field1.Field2` chain immediately adjacent to operand (no whitespace)
            if self._peek().kind == "FIELD" and self._peek().adjacent:
                chained: list[str] = []
                while self._peek().kind == "FIELD" and self._peek().adjacent:
                    chained.append(self._next().value)
                if isinstance(node, _VarNode):
                    node = _VarNode(name=node.name, idents=node.idents + tuple(chained))
                elif isinstance(node, _FieldNode):
                    node = _FieldNode(idents=node.idents + tuple(chained))
                else:
                    node = _ChainNode(node=node, idents=tuple(chained))
            args.append(node)
        if not args:
            raise RenderValidationError(f"empty template command in {self._rel_path!r}")
        return _CommandNode(args=tuple(args))

    def _parse_operand(self) -> Any:
        tok = self._next()
        if tok.kind == "IDENT":
            return _IdentNode(tok.value)
        if tok.kind == "DOT":
            return _DotNode()
        if tok.kind == "FIELD":
            idents = [tok.value]
            while self._peek().kind == "FIELD" and self._peek().adjacent:
                idents.append(self._next().value)
            return _FieldNode(tuple(idents))
        if tok.kind == "VAR":
            idents_v: list[str] = []
            while self._peek().kind == "FIELD" and self._peek().adjacent:
                idents_v.append(self._next().value)
            return _VarNode(name=tok.value, idents=tuple(idents_v))
        if tok.kind == "STRING":
            return _LiteralNode("string", tok.value)
        if tok.kind == "NUMBER":
            return _LiteralNode("number", tok.value)
        if tok.kind == "BOOL":
            return _LiteralNode("bool", tok.value)
        if tok.kind == "NIL":
            return _LiteralNode("nil", None)
        if tok.kind == "LPAREN":
            pipe = self._parse_pipeline(end_kinds=frozenset({"RPAREN"}))
            self._expect("RPAREN")
            return _PipeExprNode(pipe)
        raise RenderValidationError(
            f"unexpected operand {tok.kind}({tok.value!r}) in {self._rel_path!r}"
        )


def _eval_root_field(idents: tuple[str, ...], rel_path: str) -> str:
    """Evaluate a field chain starting from the Helm root context."""
    if not idents:
        return _TAINT_ROOT
    top = idents[0]
    if top in _SAFE_ROOT_FIELDS:
        return _TAINT_SAFE
    if top == "Release":
        if len(idents) == 2 and idents[1] == "Service":
            return _TAINT_SAFE
        if len(idents) == 2 and idents[1] in ("Name", "Namespace"):
            return _TAINT_RELEASE
        raise RenderValidationError(
            f"offline-invisible .Release directive in {rel_path!r} is not supported"
        )
    raise RenderValidationError(
        f"offline-invisible root field .{top} in {rel_path!r} is not supported"
    )


class _ChartTemplateAuditor:
    """AST-based static analyzer enforcing function allow-list, root-context isolation, and Release taint."""

    def __init__(self, parsed_files: dict[str, _ListNode]) -> None:
        self._parsed_files = parsed_files
        self._defines: dict[str, tuple[str, _ListNode]] = {}
        self._define_cache: dict[tuple[str, str], str] = {}
        self._active_defines: set[tuple[str, str]] = set()
        for rel_path, tree in parsed_files.items():
            self._collect_defines(tree, rel_path)

    def _collect_defines(self, lst: _ListNode, rel_path: str) -> None:
        for node in lst.nodes:
            if isinstance(node, _DefineNode):
                self._defines[node.name] = (rel_path, node.body)
                self._collect_defines(node.body, rel_path)
            elif isinstance(node, _BlockNode):
                self._defines[node.name] = (rel_path, node.body)
                self._collect_defines(node.body, rel_path)
            elif isinstance(node, (_IfNode, _WithNode, _RangeNode)):
                self._collect_defines(node.then_list, rel_path)
                if node.else_list is not None:
                    self._collect_defines(node.else_list, rel_path)

    def audit_all(self) -> None:
        for rel_path, tree in self._parsed_files.items():
            self._audit_list(tree, rel_path, dot_kind=_TAINT_ROOT, dollar_kind=_TAINT_ROOT, scopes=[{}])
        # Also audit any uncalled defines conservatively under ROOT context.
        for name, (rel_path, body) in self._defines.items():
            if (name, _TAINT_ROOT) not in self._define_cache and (name, _TAINT_SAFE) not in self._define_cache:
                self._eval_define(name, _TAINT_ROOT, caller_path=rel_path)

    def _lookup_var(self, name: str, dollar_kind: str, scopes: list[dict[str, str]], rel_path: str) -> str:
        if name == "$":
            return dollar_kind
        for scope in reversed(scopes):
            if name in scope:
                return scope[name]
        raise RenderValidationError(f"undefined template variable {name!r} in {rel_path!r}")

    def _assign_var(self, name: str, kind: str, is_declare: bool, scopes: list[dict[str, str]], rel_path: str) -> None:
        if kind == _TAINT_ROOT:
            raise RenderValidationError(
                f"assigning root context to variable {name!r} in {rel_path!r} is not supported"
            )
        if is_declare:
            scopes[-1][name] = kind
            return
        for scope in reversed(scopes):
            if name in scope:
                if kind == _TAINT_RELEASE:
                    scope[name] = _TAINT_RELEASE
                return
        raise RenderValidationError(f"assignment to undefined variable {name!r} in {rel_path!r}")

    def _eval_define(self, name: str, arg_kind: str, *, caller_path: str) -> str:
        if name not in self._defines:
            raise RenderValidationError(f"undefined template {name!r} referenced in {caller_path!r}")
        if arg_kind == _TAINT_RELEASE:
            raise RenderValidationError(
                f"passing .Release-derived context to template {name!r} in {caller_path!r} is not supported"
            )
        key = (name, arg_kind)
        if key in self._define_cache:
            return self._define_cache[key]
        if key in self._active_defines:
            raise RenderValidationError(f"recursive template {name!r} in {caller_path!r} is not supported")
        self._active_defines.add(key)
        try:
            def_path, body = self._defines[name]
            taint = self._audit_list(body, def_path, dot_kind=arg_kind, dollar_kind=arg_kind, scopes=[{}])
            self._define_cache[key] = taint
            return taint
        finally:
            self._active_defines.discard(key)

    def _is_release_name_expr(self, expr: Any, dot_kind: str, dollar_kind: str) -> bool:
        if isinstance(expr, _FieldNode) and dot_kind == _TAINT_ROOT:
            return expr.idents == ("Release", "Name")
        if isinstance(expr, _VarNode) and expr.name == "$" and dollar_kind == _TAINT_ROOT:
            return expr.idents == ("Release", "Name")
        return False

    def _is_safe_fullname_branch(
        self,
        branch: _ListNode | None,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
    ) -> bool:
        """Check whether a branch matches helm create's pure `.Release.Name` fullname formatter."""
        if branch is None:
            return False
        actions: list[_ActionNode] = []
        for node in branch.nodes:
            if isinstance(node, _TextNode):
                if node.text.strip():
                    return False
            elif isinstance(node, _ActionNode):
                actions.append(node)
            else:
                return False
        if len(actions) != 1:
            return False
        pipe = actions[0].pipe
        if pipe.decls or not pipe.cmds:
            return False
        first = pipe.cmds[0]
        if len(first.args) == 1 and self._is_release_name_expr(first.args[0], dot_kind, dollar_kind):
            pass
        elif (
            len(first.args) == 4
            and isinstance(first.args[0], _IdentNode)
            and first.args[0].name == "printf"
            and isinstance(first.args[1], _LiteralNode)
            and first.args[1].kind == "string"
            and first.args[1].value in _FULLNAME_SAFE_PRINTF_FORMATS
        ):
            a1, a2 = first.args[2], first.args[3]
            if self._is_release_name_expr(a1, dot_kind, dollar_kind):
                if self._eval_expr(a2, rel_path, dot_kind, dollar_kind, scopes) != _TAINT_SAFE:
                    return False
            elif self._is_release_name_expr(a2, dot_kind, dollar_kind):
                if self._eval_expr(a1, rel_path, dot_kind, dollar_kind, scopes) != _TAINT_SAFE:
                    return False
            else:
                return False
        else:
            return False

        for cmd in pipe.cmds[1:]:
            if not cmd.args or not isinstance(cmd.args[0], _IdentNode):
                return False
            fn = cmd.args[0].name
            if fn == "trunc":
                if (
                    len(cmd.args) != 2
                    or not isinstance(cmd.args[1], _LiteralNode)
                    or cmd.args[1].kind != "number"
                    or not isinstance(cmd.args[1].value, int)
                    or cmd.args[1].value < _MIN_FULLNAME_TRUNC_LEN
                ):
                    return False
            elif fn in ("trimSuffix", "trimPrefix"):
                if (
                    len(cmd.args) != 2
                    or not isinstance(cmd.args[1], _LiteralNode)
                    or cmd.args[1].kind != "string"
                ):
                    return False
            elif fn == "lower":
                if len(cmd.args) != 1:
                    return False
            else:
                return False
        return True

    def _is_safe_fullname_dedup_if(
        self,
        node: _IfNode,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
    ) -> bool:
        """Allow helm create's `if contains $name .Release.Name` fullname dedup idiom safely."""
        if node.pipe.decls or len(node.pipe.cmds) != 1:
            return False
        cmd = node.pipe.cmds[0]
        if (
            len(cmd.args) != 3
            or not isinstance(cmd.args[0], _IdentNode)
            or cmd.args[0].name != "contains"
        ):
            return False
        if not self._is_release_name_expr(cmd.args[2], dot_kind, dollar_kind):
            return False
        if self._eval_expr(cmd.args[1], rel_path, dot_kind, dollar_kind, scopes) != _TAINT_SAFE:
            return False
        return self._is_safe_fullname_branch(
            node.then_list, rel_path, dot_kind, dollar_kind, scopes
        ) and self._is_safe_fullname_branch(
            node.else_list, rel_path, dot_kind, dollar_kind, scopes
        )

    def _audit_list(
        self,
        lst: _ListNode,
        rel_path: str,
        *,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
    ) -> str:
        taint = _TAINT_SAFE
        for node in lst.nodes:
            if isinstance(node, (_TextNode, _DefineNode, _ControlFlowNode)):
                continue
            if isinstance(node, _ActionNode):
                k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, scopes, allow_root_result=False)
                if k == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
            elif isinstance(node, _TemplateNode):
                arg_k = (
                    self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, scopes, allow_root_result=True)
                    if node.pipe is not None
                    else _TAINT_SAFE
                )
                if self._eval_define(node.name, arg_k, caller_path=rel_path) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
            elif isinstance(node, _BlockNode):
                arg_k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, scopes, allow_root_result=True)
                if self._eval_define(node.name, arg_k, caller_path=rel_path) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
            elif isinstance(node, _IfNode):
                if self._is_safe_fullname_dedup_if(node, rel_path, dot_kind, dollar_kind, scopes):
                    taint = _TAINT_RELEASE
                    continue
                child_scopes = scopes + [{}]
                cond_k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, child_scopes, allow_root_result=False)
                if cond_k != _TAINT_SAFE:
                    raise RenderValidationError(
                        f"conditional branching on .Release or root context in {rel_path!r} is not supported"
                    )
                if self._audit_list(node.then_list, rel_path, dot_kind=dot_kind, dollar_kind=dollar_kind, scopes=child_scopes) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
                if node.else_list is not None:
                    if self._audit_list(node.else_list, rel_path, dot_kind=dot_kind, dollar_kind=dollar_kind, scopes=scopes + [{}]) == _TAINT_RELEASE:
                        taint = _TAINT_RELEASE
            elif isinstance(node, _WithNode):
                child_scopes = scopes + [{}]
                val_k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, child_scopes, allow_root_result=False)
                if val_k != _TAINT_SAFE:
                    raise RenderValidationError(
                        f"with-block on .Release or root context in {rel_path!r} is not supported"
                    )
                if self._audit_list(node.then_list, rel_path, dot_kind=_TAINT_SAFE, dollar_kind=dollar_kind, scopes=child_scopes) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
                if node.else_list is not None:
                    if self._audit_list(node.else_list, rel_path, dot_kind=dot_kind, dollar_kind=dollar_kind, scopes=scopes + [{}]) == _TAINT_RELEASE:
                        taint = _TAINT_RELEASE
            elif isinstance(node, _RangeNode):
                child_scopes = scopes + [{}]
                val_k = self._eval_pipe(node.pipe, rel_path, dot_kind, dollar_kind, child_scopes, allow_root_result=False)
                if val_k != _TAINT_SAFE:
                    raise RenderValidationError(
                        f"range-block on .Release or root context in {rel_path!r} is not supported"
                    )
                if self._audit_list(node.then_list, rel_path, dot_kind=_TAINT_SAFE, dollar_kind=dollar_kind, scopes=child_scopes) == _TAINT_RELEASE:
                    taint = _TAINT_RELEASE
                if node.else_list is not None:
                    if self._audit_list(node.else_list, rel_path, dot_kind=dot_kind, dollar_kind=dollar_kind, scopes=scopes + [{}]) == _TAINT_RELEASE:
                        taint = _TAINT_RELEASE
        return taint

    def _eval_pipe(
        self,
        pipe: _PipeNode,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
        *,
        allow_root_result: bool,
    ) -> str:
        cur_kind: str | None = None
        for idx, cmd in enumerate(pipe.cmds):
            is_last = idx == len(pipe.cmds) - 1
            cur_kind = self._eval_command(
                cmd,
                rel_path,
                dot_kind,
                dollar_kind,
                scopes,
                piped_kind=cur_kind,
                allow_root_result=allow_root_result and is_last and not pipe.decls,
            )
        assert cur_kind is not None
        if pipe.decls:
            for var_name, is_declare in pipe.decls:
                self._assign_var(var_name, cur_kind, is_declare, scopes, rel_path)
            return _TAINT_SAFE
        if cur_kind == _TAINT_ROOT and not allow_root_result:
            raise RenderValidationError(
                f"direct use of root context in {rel_path!r} is not supported"
            )
        return cur_kind

    def _eval_command(
        self,
        cmd: _CommandNode,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
        *,
        piped_kind: str | None,
        allow_root_result: bool,
    ) -> str:
        head = cmd.args[0]
        if isinstance(head, _IdentNode):
            fn = head.name
            if fn not in _ALLOWED_TEMPLATE_FUNCS:
                raise RenderValidationError(
                    f"disallowed Helm template function {fn!r} in {rel_path!r}"
                )
            if fn == "include":
                arg_nodes = list(cmd.args[1:])
                if piped_kind is None:
                    if len(arg_nodes) != 2:
                        raise RenderValidationError(f"invalid include call in {rel_path!r}")
                    name_node, ctx_node = arg_nodes[0], arg_nodes[1]
                    if not isinstance(name_node, _LiteralNode) or name_node.kind != "string":
                        raise RenderValidationError(
                            f"dynamic include template name in {rel_path!r} is not supported"
                        )
                    ctx_k = self._eval_expr(
                        ctx_node, rel_path, dot_kind, dollar_kind, scopes, allow_root=True
                    )
                    return self._eval_define(name_node.value, ctx_k, caller_path=rel_path)
                if len(arg_nodes) != 1:
                    raise RenderValidationError(f"invalid piped include call in {rel_path!r}")
                name_node = arg_nodes[0]
                if not isinstance(name_node, _LiteralNode) or name_node.kind != "string":
                    raise RenderValidationError(
                        f"dynamic include template name in {rel_path!r} is not supported"
                    )
                return self._eval_define(name_node.value, piped_kind, caller_path=rel_path)

            arg_kinds = [
                self._eval_expr(a, rel_path, dot_kind, dollar_kind, scopes, allow_root=False)
                for a in cmd.args[1:]
            ]
            if piped_kind is not None:
                arg_kinds.append(piped_kind)

            if any(k == _TAINT_ROOT for k in arg_kinds):
                raise RenderValidationError(
                    f"passing root context to {fn!r} in {rel_path!r} is not supported"
                )
            if fn == "default":
                if len(arg_kinds) < 2:
                    raise RenderValidationError(f"invalid default call in {rel_path!r}")
                # `default <fallback> <value>` branches on `<value>` (last arg).
                if arg_kinds[-1] != _TAINT_SAFE:
                    raise RenderValidationError(
                        f"conditional default on .Release in {rel_path!r} is not supported"
                    )
                return _TAINT_RELEASE if _TAINT_RELEASE in arg_kinds[:-1] else _TAINT_SAFE

            if _TAINT_RELEASE in arg_kinds:
                if fn not in _RELEASE_TAINT_FORMAT_FUNCS:
                    raise RenderValidationError(
                        f"inspecting or branching on .Release via {fn!r} in {rel_path!r} is not supported"
                    )
                return _TAINT_RELEASE
            return _TAINT_SAFE

        # Value or method-call command (not a bare function identifier)
        if len(cmd.args) == 1 and piped_kind is None:
            return self._eval_expr(
                head, rel_path, dot_kind, dollar_kind, scopes, allow_root=allow_root_result
            )
        head_k = self._eval_expr(head, rel_path, dot_kind, dollar_kind, scopes, allow_root=False)
        arg_kinds = [
            self._eval_expr(a, rel_path, dot_kind, dollar_kind, scopes, allow_root=False)
            for a in cmd.args[1:]
        ]
        if piped_kind is not None:
            arg_kinds.append(piped_kind)
        if head_k == _TAINT_ROOT or any(k == _TAINT_ROOT for k in arg_kinds):
            raise RenderValidationError(
                f"dynamic root context access in {rel_path!r} is not supported"
            )
        if head_k == _TAINT_RELEASE or _TAINT_RELEASE in arg_kinds:
            raise RenderValidationError(
                f"method call on .Release-derived value in {rel_path!r} is not supported"
            )
        return _TAINT_SAFE

    def _eval_expr(
        self,
        expr: Any,
        rel_path: str,
        dot_kind: str,
        dollar_kind: str,
        scopes: list[dict[str, str]],
        *,
        allow_root: bool = False,
    ) -> str:
        if isinstance(expr, _LiteralNode):
            return _TAINT_SAFE
        if isinstance(expr, _DotNode):
            if dot_kind == _TAINT_ROOT and not allow_root:
                raise RenderValidationError(
                    f"dynamic root context access in {rel_path!r} is not supported"
                )
            return dot_kind
        if isinstance(expr, _FieldNode):
            if dot_kind == _TAINT_ROOT:
                return _eval_root_field(expr.idents, rel_path)
            return dot_kind
        if isinstance(expr, _VarNode):
            base_k = self._lookup_var(expr.name, dollar_kind, scopes, rel_path)
            if base_k == _TAINT_ROOT:
                if expr.idents:
                    return _eval_root_field(expr.idents, rel_path)
                if not allow_root:
                    raise RenderValidationError(
                        f"dynamic root context access via {expr.name!r} in {rel_path!r} is not supported"
                    )
                return _TAINT_ROOT
            return base_k
        if isinstance(expr, _ChainNode):
            base_k = self._eval_expr(
                expr.node, rel_path, dot_kind, dollar_kind, scopes, allow_root=True
            )
            if base_k == _TAINT_ROOT:
                return _eval_root_field(expr.idents, rel_path)
            return base_k
        if isinstance(expr, _PipeExprNode):
            return self._eval_pipe(
                expr.pipe, rel_path, dot_kind, dollar_kind, scopes, allow_root_result=allow_root
            )
        if isinstance(expr, _IdentNode):
            if expr.name not in _ALLOWED_TEMPLATE_FUNCS:
                raise RenderValidationError(
                    f"disallowed Helm template function {expr.name!r} in {rel_path!r}"
                )
            return _TAINT_SAFE
        raise RenderValidationError(f"unsupported template expression in {rel_path!r}")


def scan_chart_templates_for_offline_directives(templates: dict[str, str]) -> None:
    """Parse and audit all templates in a Helm chart using a Go `text/template` AST analyzer."""
    parsed: dict[str, _ListNode] = {}
    for rel_path, text in sorted(templates.items()):
        tokens = _lex_go_template(text, rel_path)
        parsed[rel_path] = _GoTemplateParser(tokens, rel_path).parse()
    _ChartTemplateAuditor(parsed).audit_all()


def scan_template_for_offline_directives(text: str, rel_path: str) -> None:
    """Reject Helm template directives whose behavior cannot be verified offline."""
    scan_chart_templates_for_offline_directives({rel_path: text})


def _is_under_templates_dir(rel_from_root: str) -> bool:
    parts = rel_from_root.split("/")
    for i, part in enumerate(parts[:-1]):
        if part == TEMPLATES_DIRNAME and (i == 0 or (i >= 2 and parts[i - 2] == CHARTS_DIRNAME)):
            return True
    return False


def _is_under_crds_dir(rel_from_root: str) -> bool:
    parts = rel_from_root.split("/")
    for i, part in enumerate(parts[:-1]):
        if part == CRDS_DIRNAME and (i == 0 or (i >= 2 and parts[i - 2] == CHARTS_DIRNAME)):
            return True
    return False


def _validate_chart_yaml_doc(
    doc: dict[str, Any],
    *,
    chart_yaml_rel: str,
    chart_sub_dir: str,
    extracted_files: set[str],
) -> None:
    folded = _casefold_mapping_unique(doc, context=chart_yaml_rel)
    if "dependencies" not in folded or folded["dependencies"] is None:
        return
    deps = folded["dependencies"]
    if not isinstance(deps, list):
        raise RenderValidationError(f"{chart_yaml_rel!r} dependencies must be a list")
    sub_charts_prefix = posixpath.join(chart_sub_dir, CHARTS_DIRNAME) if chart_sub_dir else CHARTS_DIRNAME
    for dep in deps:
        if not isinstance(dep, dict):
            raise RenderValidationError(f"{chart_yaml_rel!r} dependency entry must be a mapping")
        dep_folded = _casefold_mapping_unique(dep, context=f"{chart_yaml_rel} dependency")
        if "repository" in dep_folded:
            repo_val = dep_folded["repository"]
            if repo_val is not None and repo_val != "":
                raise RenderValidationError(
                    f"{chart_yaml_rel!r} dependencies with repository values are not supported"
                )
        for gate_key in ("condition", "tags"):
            if gate_key in dep_folded and dep_folded[gate_key] is not None:
                raise RenderValidationError(
                    f"{chart_yaml_rel!r} dependency {gate_key!r} gates are not supported offline"
                )
        dep_name = dep_folded.get("name")
        if (
            not isinstance(dep_name, str)
            or not dep_name
            or dep_name.strip() != dep_name
            or dep_name in (".", "..")
            or "/" in dep_name
            or "\\" in dep_name
            or not _SAFE_DEP_NAME_RE.fullmatch(dep_name)
        ):
            raise RenderValidationError(f"invalid local dependency name in {chart_yaml_rel!r}")
        vendored_chart = posixpath.join(sub_charts_prefix, dep_name, CHART_FILENAME)
        if vendored_chart not in extracted_files:
            raise RenderValidationError(
                f"unvendored dependency {dep_name!r} in {chart_yaml_rel!r} is not supported"
            )


def _validate_chart_tree(dest_root: Path, chart_dir: str, extracted_files: set[str]) -> None:
    """Enforce in-repo-only chart invariants across root chart and all nested subcharts."""
    chart_yaml_rel = posixpath.join(chart_dir, CHART_FILENAME) if chart_dir else CHART_FILENAME
    if chart_yaml_rel not in extracted_files:
        raise RenderValidationError(f"missing {chart_yaml_rel}")

    chart_yamls: list[tuple[str, str]] = []
    chart_templates: dict[str, str] = {}
    for rel in sorted(extracted_files):
        sub_rel = rel[len(chart_dir) + 1 :] if chart_dir else rel
        base = posixpath.basename(sub_rel)
        base_low = base.lower()
        if base_low in _DISALLOWED_CHART_FILES_LOWER:
            raise RenderValidationError(f"disallowed chart file {rel!r} is not supported")
        if _is_under_crds_dir(sub_rel):
            raise RenderValidationError(f"chart CRD file {rel!r} is not supported")
        parts = sub_rel.split("/")
        if CHARTS_DIRNAME in parts[:-1] and base_low.endswith(_OPAQUE_ARCHIVE_SUFFIXES):
            raise RenderValidationError(f"opaque chart archive {rel!r} is not supported")
        if base_low == CHART_FILENAME_LOWER:
            if base != CHART_FILENAME:
                raise RenderValidationError(f"case-variant Chart.yaml {rel!r} is not supported")
            chart_sub_dir = posixpath.dirname(rel)
            chart_yamls.append((rel, chart_sub_dir))
        if _is_under_templates_dir(sub_rel):
            try:
                tmpl_text = (dest_root / rel).read_text(encoding="utf-8", errors="strict")
            except (OSError, UnicodeDecodeError) as exc:
                raise RenderValidationError(
                    f"could not read template {rel!r} as UTF-8: {type(exc).__name__}"
                ) from exc
            chart_templates[rel] = tmpl_text

    if chart_templates:
        scan_chart_templates_for_offline_directives(chart_templates)

    for cy_rel, cy_dir in chart_yamls:
        try:
            raw_text = (dest_root / cy_rel).read_text(encoding="utf-8", errors="strict")
        except (OSError, UnicodeDecodeError) as exc:
            raise RenderValidationError(f"invalid {cy_rel!r}: {type(exc).__name__}") from exc
        doc = _load_strict_chart_yaml(raw_text, cy_rel)
        _validate_chart_yaml_doc(
            doc,
            chart_yaml_rel=cy_rel,
            chart_sub_dir=cy_dir,
            extracted_files=extracted_files,
        )


def _scrubbed_helm_env(tmpdir: str, helm_bin: str) -> dict[str, str]:
    path_dir = os.path.dirname(helm_bin) if os.path.sep in helm_bin else DEFAULT_PATH_ENV
    return {
        "PATH": path_dir or DEFAULT_PATH_ENV,
        "HOME": tmpdir,
        "TMPDIR": tmpdir,
        "HELM_PLUGINS": DISABLED_PATH_SENTINEL,
        "HELM_CACHE_HOME": DISABLED_PATH_SENTINEL,
        "HELM_CONFIG_HOME": DISABLED_PATH_SENTINEL,
        "HELM_DATA_HOME": DISABLED_PATH_SENTINEL,
        "HELM_REPOSITORY_CONFIG": DISABLED_PATH_SENTINEL,
        "HELM_REPOSITORY_CACHE": DISABLED_PATH_SENTINEL,
        "HELM_REGISTRY_CONFIG": DISABLED_PATH_SENTINEL,
        "KUBECONFIG": DISABLED_PATH_SENTINEL,
        "HTTP_PROXY": "",
        "HTTPS_PROXY": "",
        "http_proxy": "",
        "https_proxy": "",
        "NO_PROXY": "*",
        "no_proxy": "*",
    }


def _kill_process_group_only(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    _kill_process_group_only(proc.pid)
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=PROCESS_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _wait_and_cleanup_group(proc: subprocess.Popen[bytes], deadline: float, timeout_seconds: float) -> int:
    """Wait for `proc` to exit without reaping, kill surviving descendants, then reap `proc`."""
    if hasattr(os, "waitid") and hasattr(os, "WEXITED") and hasattr(os, "WNOWAIT"):
        while True:
            try:
                info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            except ChildProcessError:
                break
            if info is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process_group(proc)
                raise RenderValidationError(f"helm template timed out after {timeout_seconds:.1f}s")
            time.sleep(min(PROCESS_EXIT_POLL_INTERVAL_SECONDS, remaining))
        # `proc` is now a zombie (still unreaped, so PID/PGID cannot be reused); kill any descendants.
        _kill_process_group_only(proc.pid)
        try:
            return proc.wait(timeout=PROCESS_REAP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            _kill_process_group(proc)
            raise RenderValidationError(f"helm template timed out after {timeout_seconds:.1f}s") from exc

    remaining = max(PROCESS_EXIT_POLL_INTERVAL_SECONDS, deadline - time.monotonic())
    try:
        rc = proc.wait(timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        _kill_process_group(proc)
        raise RenderValidationError(f"helm template timed out after {timeout_seconds:.1f}s") from exc
    _kill_process_group_only(proc.pid)
    return rc


def _run_helm_bounded(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, bytes, bytes]:
    """Run `helm template` with strict wall-clock timeout and bounded stdout/stderr."""
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    out_buf = bytearray()
    err_buf = bytearray()
    selector = selectors.DefaultSelector()
    open_streams = {proc.stdout, proc.stderr}
    deadline = time.monotonic() + timeout_seconds

    try:
        for stream in open_streams:
            os.set_blocking(stream.fileno(), False)
            is_stdout = stream is proc.stdout
            selector.register(stream, selectors.EVENT_READ, data=is_stdout)

        while open_streams:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process_group(proc)
                raise RenderValidationError(f"helm template timed out after {timeout_seconds:.1f}s")
            events = selector.select(timeout=min(remaining, SELECTOR_POLL_INTERVAL_SECONDS))
            for key, _ in events:
                stream = key.fileobj
                assert stream is proc.stdout or stream is proc.stderr
                try:
                    chunk = os.read(stream.fileno(), PIPE_READ_CHUNK_BYTES)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(stream)
                    stream.close()
                    open_streams.discard(stream)
                    continue
                if key.data:
                    out_buf.extend(chunk)
                    if len(out_buf) > MAX_OUTPUT_BYTES:
                        _kill_process_group(proc)
                        raise RenderValidationError(
                            f"rendered output exceeds {MAX_OUTPUT_BYTES} bytes"
                        )
                else:
                    if len(err_buf) < MAX_STDERR_BYTES:
                        err_buf.extend(chunk[: MAX_STDERR_BYTES - len(err_buf)])

        rc = _wait_and_cleanup_group(proc, deadline, timeout_seconds)
        return rc, bytes(out_buf), bytes(err_buf)
    except BaseException:
        if proc.poll() is None:
            _kill_process_group(proc)
        else:
            _kill_process_group_only(proc.pid)
        raise
    finally:
        for stream in list(open_streams):
            try:
                selector.unregister(stream)
            except (KeyError, ValueError):
                pass
            try:
                stream.close()
            except OSError:
                pass
        selector.close()


def _redact_tmpdir(text: str, raw_td: str, resolved_td: str) -> str:
    redacted = text
    for needle in sorted({raw_td, resolved_td}, key=len, reverse=True):
        if needle:
            redacted = redacted.replace(needle, TMPDIR_REDACT_PLACEHOLDER)
    return redacted


def render_chart_archive(
    archive_bytes: bytes,
    *,
    chart_dir: str,
    values_files: list[str] | tuple[str, ...] = (),
    release_name: str = DEFAULT_RELEASE_NAME,
    namespace: str = DEFAULT_NAMESPACE,
    helm_bin: str = DEFAULT_HELM_BIN,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    tmp_root: str | None = None,
) -> str:
    """Validate and render a bounded in-repo Helm chart tar archive offline."""
    valid_timeout = _validate_timeout_seconds(timeout_seconds)
    norm_chart_dir = _validate_rel_path(chart_dir, field="chart_dir", allow_empty=True)
    if not isinstance(release_name, str) or not _RELEASE_NAME_RE.fullmatch(release_name):
        raise RenderValidationError("invalid release_name")
    if not isinstance(namespace, str) or not _DNS_LABEL_RE.fullmatch(namespace):
        raise RenderValidationError("invalid namespace")
    if not isinstance(values_files, (list, tuple)) or len(values_files) > MAX_VALUES_FILES:
        raise RenderValidationError(
            f"values_files must be a list of at most {MAX_VALUES_FILES} paths"
        )

    norm_values: list[str] = []
    for vf in values_files:
        nv = _validate_rel_path(vf, field="values_files entry")
        if not nv.lower().endswith(_VALUES_SUFFIXES):
            raise RenderValidationError(f"values file {nv!r} must end with .yaml or .yml")
        if norm_chart_dir and not nv.startswith(norm_chart_dir + "/"):
            raise RenderValidationError(f"values file {nv!r} must reside inside chart_dir")
        norm_values.append(nv)

    resolved_candidate = shutil.which(helm_bin) if os.path.sep not in helm_bin else helm_bin
    if (
        not resolved_candidate
        or not os.path.isfile(resolved_candidate)
        or not os.access(resolved_candidate, os.X_OK)
    ):
        raise RenderValidationError("helm binary is not available")
    resolved_helm = str(Path(resolved_candidate).resolve())

    with tempfile.TemporaryDirectory(prefix=TMPDIR_PREFIX, dir=tmp_root) as td:
        td_resolved = Path(td).resolve()
        dest_root = td_resolved / "tree"
        dest_root.mkdir(mode=TMPDIR_MODE)
        extracted = _extract_safe_tar(archive_bytes, dest_root, norm_chart_dir)
        _validate_chart_tree(dest_root, norm_chart_dir, extracted)

        for nv in norm_values:
            if nv not in extracted:
                raise RenderValidationError(f"values file {nv!r} not found in archive")

        chart_target = dest_root / norm_chart_dir if norm_chart_dir else dest_root
        common_tail = ["--skip-schema-validation"]
        for nv in norm_values:
            common_tail.extend(["--values", str(dest_root / nv)])

        base_argv = [
            resolved_helm,
            "template",
            release_name,
            str(chart_target),
            "--namespace",
            namespace,
        ]
        primary_argv = base_argv + ["--kube-version", DEFAULT_KUBE_VERSION_PRIMARY] + common_tail
        backstop_argv = (
            base_argv
            + ["--is-upgrade", "--kube-version", DEFAULT_KUBE_VERSION_BACKSTOP]
            + common_tail
        )
        helm_env = _scrubbed_helm_env(str(td_resolved), resolved_helm)
        render_deadline = time.monotonic() + valid_timeout

        rc, stdout, stderr = _run_helm_bounded(
            primary_argv,
            cwd=dest_root,
            env=helm_env,
            timeout_seconds=valid_timeout,
        )
        if rc != 0:
            decoded_err = _redact_tmpdir(
                stderr.decode("utf-8", errors="replace"),
                td,
                str(td_resolved),
            )
            lines = decoded_err.strip().splitlines()
            first = _sanitize_control_chars(lines[0][:MAX_ERROR_DETAIL_CHARS]) if lines else f"exit {rc}"
            raise RenderValidationError(f"helm template failed: {first}")

        # Dual-render backstop: re-render with `--is-upgrade` and an alternate
        # `--kube-version` and fail closed if the rendered manifests differ.
        remaining_timeout = render_deadline - time.monotonic()
        if remaining_timeout <= 0:
            raise RenderValidationError(f"helm template timed out after {valid_timeout:.1f}s")
        rc2, stdout2, _ = _run_helm_bounded(
            backstop_argv,
            cwd=dest_root,
            env=helm_env,
            timeout_seconds=remaining_timeout,
        )
        if rc2 != 0 or stdout2 != stdout:
            raise RenderValidationError(
                "helm template output depends on cluster capabilities or upgrade state"
            )
        try:
            return stdout.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise RenderValidationError("helm template output is not valid UTF-8") from exc


class _DeadlineSocketIO(io.RawIOBase):
    """Raw socket reader enforcing a single monotonic deadline across all recv calls."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        super().__init__()
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request header read timed out")
        self._sock.settimeout(max(MIN_SOCKET_TIMEOUT_SECONDS, remaining))
        return self._sock.recv_into(b)


def make_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    helm_bin: str = DEFAULT_HELM_BIN,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    request_read_timeout_seconds: float = DEFAULT_REQUEST_READ_TIMEOUT_SECONDS,
    tmp_root: str | None = None,
    max_concurrent: int = MAX_CONCURRENT_RENDERS,
    max_connections: int = MAX_ACTIVE_CONNECTIONS,
) -> ThreadingHTTPServer:
    """Create a hardened `ThreadingHTTPServer` serving `/healthz` and `/v1/render`."""
    valid_timeout = _validate_timeout_seconds(timeout_seconds)
    valid_read_timeout = _validate_timeout_seconds(request_read_timeout_seconds)
    render_gate = threading.Semaphore(max(1, max_concurrent))
    conn_gate = threading.Semaphore(max(1, max_connections, max_concurrent))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            self.request.settimeout(valid_read_timeout)
            super().setup()
            # Replace rfile with a single-deadline buffered reader so slow-drip headers
            # cannot hold a connection slot past `valid_read_timeout`.
            try:
                self.rfile.close()
            except OSError:
                pass
            self._request_deadline = time.monotonic() + valid_read_timeout
            self.rfile = io.BufferedReader(_DeadlineSocketIO(self.connection, self._request_deadline))

        def log_message(self, fmt: str, *args: Any) -> None:
            raw = fmt % args
            LOGGER.info("%s - %s", self.address_string(), _sanitize_control_chars(raw))

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            self.close_connection = True
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_exact_bounded(self, length: int) -> tuple[bytes | None, int, str]:
            deadline = getattr(self, "_request_deadline", time.monotonic() + valid_read_timeout)
            buf = bytearray()
            while len(buf) < length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None, HTTPStatus.REQUEST_TIMEOUT, "request body read timed out"
                self.request.settimeout(max(MIN_SOCKET_TIMEOUT_SECONDS, remaining))
                to_read = min(HTTP_READ_CHUNK_BYTES, length - len(buf))
                try:
                    reader = getattr(self.rfile, "read1", self.rfile.read)
                    chunk = reader(to_read)
                except (TimeoutError, socket.timeout):
                    return None, HTTPStatus.REQUEST_TIMEOUT, "request body read timed out"
                except OSError:
                    return None, HTTPStatus.BAD_REQUEST, "connection error reading request body"
                if not chunk:
                    return None, HTTPStatus.BAD_REQUEST, "incomplete request body"
                buf.extend(chunk)
            return bytes(buf), HTTPStatus.OK, ""

        def do_GET(self) -> None:  # noqa: N802
            self.close_connection = True
            if self.path == HEALTHZ_PATH:
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            self.close_connection = True
            if self.path != RENDER_PATH:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return
            if self.headers.get_all("Transfer-Encoding"):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "Transfer-Encoding is not supported"},
                )
                return
            cl_headers = self.headers.get_all("Content-Length") or []
            if not cl_headers:
                self._send_json(
                    HTTPStatus.LENGTH_REQUIRED,
                    {"ok": False, "error": "missing Content-Length"},
                )
                return
            if len(cl_headers) > 1:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "duplicate Content-Length header"},
                )
                return
            raw_len = cl_headers[0].strip()
            if not _ASCII_DIGITS_RE.fullmatch(raw_len):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "invalid Content-Length header"},
                )
                return
            if len(raw_len) > MAX_CONTENT_LENGTH_DIGITS:
                stripped = raw_len.lstrip("0")
                if len(stripped) > len(str(MAX_REQUEST_BYTES)):
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"ok": False, "error": f"request body exceeds {MAX_REQUEST_BYTES} bytes"},
                    )
                else:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "invalid Content-Length header"},
                    )
                return
            length = int(raw_len)
            if length == 0:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "request body must not be empty"},
                )
                return
            if length > MAX_REQUEST_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"ok": False, "error": f"request body exceeds {MAX_REQUEST_BYTES} bytes"},
                )
                return

            # Read and parse the full bounded body BEFORE acquiring a render slot so
            # slow or stalled clients cannot starve concurrent renders.
            raw_body, read_status, read_err = self._read_exact_bounded(length)
            if raw_body is None:
                self._send_json(read_status, {"ok": False, "error": read_err})
                return
            try:
                req = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid JSON body"})
                return
            if not isinstance(req, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "request body must be an object"},
                )
                return
            archive_b64 = req.get("archive_b64")
            if not isinstance(archive_b64, str) or not archive_b64:
                self._send_json(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    {"ok": False, "error": "missing archive_b64"},
                )
                return
            try:
                archive_bytes = base64.b64decode(archive_b64, validate=True)
            except (binascii.Error, ValueError):
                self._send_json(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    {"ok": False, "error": "invalid base64 archive"},
                )
                return

            chart_dir_val = req["chart_dir"] if "chart_dir" in req else ""
            raw_values = req.get("values_files")
            values_val = () if raw_values is None else raw_values
            raw_release = req.get("release_name")
            release_val = DEFAULT_RELEASE_NAME if raw_release is None else raw_release
            raw_ns = req.get("namespace")
            ns_val = DEFAULT_NAMESPACE if raw_ns is None else raw_ns

            if not render_gate.acquire(blocking=False):
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": "renderer busy"},
                )
                return
            try:
                try:
                    rendered = render_chart_archive(
                        archive_bytes,
                        chart_dir=chart_dir_val,
                        values_files=values_val,
                        release_name=release_val,
                        namespace=ns_val,
                        helm_bin=helm_bin,
                        timeout_seconds=valid_timeout,
                        tmp_root=tmp_root,
                    )
                finally:
                    render_gate.release()
                self._send_json(HTTPStatus.OK, {"ok": True, "rendered": rendered})
            except RenderValidationError as exc:
                self._send_json(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    {"ok": False, "error": str(exc)},
                )
            except Exception as exc:  # noqa: BLE001 — fail closed without leaking tracebacks
                LOGGER.warning("helm render failed unexpectedly: %s", type(exc).__name__)
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": "internal render error"},
                )

    class _HardenedThreadingHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def process_request(self, request: Any, client_address: Any) -> None:
            if not conn_gate.acquire(blocking=False):
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except BaseException:
                conn_gate.release()
                raise

        def process_request_thread(self, request: Any, client_address: Any) -> None:
            try:
                super().process_request_thread(request, client_address)
            finally:
                conn_gate.release()

    return _HardenedThreadingHTTPServer((host, port), Handler)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host = os.environ.get(ENV_HOST, DEFAULT_HOST).strip() or DEFAULT_HOST
    raw_port = os.environ.get(ENV_PORT, str(DEFAULT_PORT)).strip()
    if not _ASCII_DIGITS_RE.fullmatch(raw_port) or len(raw_port) > 5:
        raise SystemExit(f"invalid {ENV_PORT}: {raw_port!r}")
    port = int(raw_port)
    if port < MIN_PORT or port > MAX_PORT:
        raise SystemExit(f"{ENV_PORT} must be in [{MIN_PORT}, {MAX_PORT}], got {port}")
    helm_bin = os.environ.get(ENV_HELM_BIN, DEFAULT_HELM_BIN).strip() or DEFAULT_HELM_BIN
    raw_timeout = os.environ.get(ENV_TIMEOUT_SECONDS, str(DEFAULT_TIMEOUT_SECONDS)).strip()
    try:
        timeout_s = _validate_timeout_seconds(float(raw_timeout))
    except (ValueError, RenderValidationError) as exc:
        raise SystemExit(f"invalid {ENV_TIMEOUT_SECONDS}: {exc}") from exc
    tmp_root = os.environ.get(ENV_TMP_DIR) or None
    server = make_server(
        host,
        port,
        helm_bin=helm_bin,
        timeout_seconds=timeout_s,
        tmp_root=tmp_root,
    )
    LOGGER.info("helm-renderer listening on %s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
