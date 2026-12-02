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
DEFAULT_NAMESPACE = "default"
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
    {"requirements.yaml", "requirements.lock", "chart.lock", ".helmignore"}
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
_LOOKUP_CALL_RE = re.compile(r"(?<![.\w-])lookup\b")
_TPL_CALL_RE = re.compile(r"(?<![.\w-])tpl\b")
_CAPABILITIES_RE = re.compile(r"\.Capabilities\b")
_DYNAMIC_ROOT_ACCESS_RE = re.compile(
    r"\b(?:index|get|dig|pluck|values|keys|pick|omit|unset|merge|mergeOverwrite|"
    r"deepCopy|toJson|toYaml|toPrettyJson|toRawJson)\b[^|]*?(?:^|[\s(])(?:\.|\$)(?=[\s)|]|$)"
    r"|(?:^|[\s(])(?:\.|\$)\s*\|\s*(?:index|get|dig|pluck|values|keys|pick|omit|unset|"
    r"merge|mergeOverwrite|deepCopy|toJson|toYaml|toPrettyJson|toRawJson)\b"
    r"|(?::=|(?:^|[^=!<>])=(?!=))\s*(?:\.|\$)(?=[\s)|]|$)"
    r"|\b(?:with|range)\s+(?:\.|\$)(?=[\s)|]|$)"
)
_RELEASE_ANY_RE = re.compile(r"\.Release\b")
_RELEASE_UNSAFE_FIELD_RE = re.compile(r"\.Release(?!\.(?:Name|Namespace)\b)")
_RELEASE_DISALLOWED_ACTION_RE = re.compile(
    r":=|(?:^|[^=!<>])=(?!=)|\b(?:"
    r"if|else|with|range|define|block|end|"
    r"eq|ne|lt|le|gt|ge|and|or|not|ternary|coalesce|empty|default|"
    r"contains|hasPrefix|hasSuffix|regexMatch|regexFind|regexFindAll|"
    r"regexReplaceAll|regexReplaceAllLiteral|regexSplit|"
    r"has|mustHas|index|get|dig|pick|omit|tpl|include|template|"
    r"fromYaml|fromJson|toYaml|toJson|b64dec|b64enc"
    r")\b"
)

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


def _iter_go_template_actions(text: str, rel_path: str) -> list[str]:
    """Lex Go `text/template` `{{ ... }}` actions while respecting string/raw/rune literals."""
    actions: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        start = text.find("{{", i)
        if start == -1:
            break
        j = start + 2
        # Optional left trim marker `{{- `
        if j < n and text[j] == "-" and (j + 1 < n and text[j + 1].isspace()):
            j += 1
            while j < n and text[j].isspace():
                j += 1
        # Pure Go template comment `{{/* ... */}}`
        if text.startswith("/*", j):
            end_comment = text.find("*/", j + 2)
            if end_comment == -1:
                raise RenderValidationError(f"unclosed Go template comment in {rel_path!r}")
            k = end_comment + 2
            while k < n and text[k].isspace():
                k += 1
            if k < n and text[k] == "-":
                k += 1
            if not text.startswith("}}", k):
                raise RenderValidationError(f"malformed Go template comment in {rel_path!r}")
            i = k + 2
            continue
        body_start = j
        in_double = False
        in_raw = False
        in_rune = False
        closed = False
        while j < n:
            ch = text[j]
            if in_double:
                if ch == "\\":
                    j += 2
                    continue
                if ch == '"':
                    in_double = False
                j += 1
                continue
            if in_raw:
                if ch == "`":
                    in_raw = False
                j += 1
                continue
            if in_rune:
                if ch == "\\":
                    j += 2
                    continue
                if ch == "'":
                    in_rune = False
                j += 1
                continue
            if ch == '"':
                in_double = True
                j += 1
                continue
            if ch == "`":
                in_raw = True
                j += 1
                continue
            if ch == "'":
                in_rune = True
                j += 1
                continue
            if ch == "}" and j + 1 < n and text[j + 1] == "}":
                body = text[body_start:j].strip()
                if body.endswith("-"):
                    body = body[:-1].rstrip()
                actions.append(body)
                i = j + 2
                closed = True
                break
            j += 1
        if not closed:
            raise RenderValidationError(f"unclosed Go template action in {rel_path!r}")
    return actions


def scan_template_for_offline_directives(text: str, rel_path: str) -> None:
    """Reject Helm template directives whose behavior cannot be verified offline."""
    for trimmed in _iter_go_template_actions(text, rel_path):
        if _LOOKUP_CALL_RE.search(trimmed):
            raise RenderValidationError(
                f"offline-invisible Helm lookup directive in {rel_path!r} is not supported"
            )
        if _TPL_CALL_RE.search(trimmed):
            raise RenderValidationError(
                f"dynamic Helm tpl directive in {rel_path!r} is not supported offline"
            )
        if _CAPABILITIES_RE.search(trimmed):
            raise RenderValidationError(
                f"offline-invisible .Capabilities directive in {rel_path!r} is not supported"
            )
        if _DYNAMIC_ROOT_ACCESS_RE.search(trimmed):
            raise RenderValidationError(
                f"dynamic root context access in {rel_path!r} is not supported"
            )
        if _RELEASE_ANY_RE.search(trimmed):
            if _RELEASE_UNSAFE_FIELD_RE.search(trimmed):
                raise RenderValidationError(
                    f"offline-invisible .Release directive in {rel_path!r} is not supported"
                )
            if _RELEASE_DISALLOWED_ACTION_RE.search(trimmed):
                raise RenderValidationError(
                    f"conditional or derived .Release.Name/.Namespace in {rel_path!r} is not supported"
                )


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
            scan_template_for_offline_directives(tmpl_text, rel)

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
        argv = [
            resolved_helm,
            "template",
            release_name,
            str(chart_target),
            "--namespace",
            namespace,
        ]
        for nv in norm_values:
            argv.extend(["--values", str(dest_root / nv)])

        rc, stdout, stderr = _run_helm_bounded(
            argv,
            cwd=dest_root,
            env=_scrubbed_helm_env(str(td_resolved), resolved_helm),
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
        try:
            return stdout.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise RenderValidationError("helm template output is not valid UTF-8") from exc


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
            deadline = time.monotonic() + valid_read_timeout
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
            finally:
                render_gate.release()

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
    if not _ASCII_DIGITS_RE.fullmatch(raw_port):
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
