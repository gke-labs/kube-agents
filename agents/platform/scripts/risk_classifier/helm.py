"""Fail-closed broker-side client for offline in-repo Helm chart rendered-diff classification.

Talks to the dedicated, credential-less, network-isolated `helm_renderer_server`
over HTTP when `KUBEAGENTS_HELM_RENDERER_URL` (with `out_referenced_paths`
supplied so callers track stale-base dependencies) or an explicit `renderer_url`
is set. When unset, returns `raw_changes` unchanged so installs without a
renderer keep the exact fail-closed `unsupported` behavior.

Every invariant fails closed:
- Only local, in-repo charts (`Chart.yaml` present) with zero remote/external
  dependencies, zero `condition`/`tags` dependency gates, zero Helm v1
  `requirements.yaml`/`requirements.lock`, zero `Chart.lock`/`.helmignore`,
  zero `crds/`, zero opaque `.tgz`/`.tar.gz` subcharts under `charts/`, and
  zero offline-invisible template directives (`lookup`, `tpl`, `.Capabilities`,
  `.Release.IsUpgrade`, `.Release.IsInstall`, dynamic root-context access, or
  conditional/derived `.Release.Name`/`.Release.Namespace`) across all files
  under `templates/`.
- Rejects symlinks, gitlinks, binary/oversized/integrity-error changes,
  governance/supply-chain/Terraform files, raw-blob secrets, cross-boundary
  path aggregation, unrecognized YAML/JSON files inside the chart directory
  (including subdirectories), leftover/pre-existing files on chart delete/add,
  and charts referenced by external `Chart.yaml`, `requirements.yaml`,
  `kustomization*`, `helmfile*`, Argo CD `Application`/`ApplicationSet`, or
  Flux `HelmRelease`/`HelmChart` manifests.
- Archives are written to a scratch temp file via `git --literal-pathspecs
  archive --format=tar --output=...` (safe under text-mode git runners) and
  every member's git blob hash (SHA-1 / SHA-256) is verified against `ls-tree`.
- Uses a private HTTP opener that ignores ambient proxy env vars, refuses HTTP
  redirects, enforces a total wall-clock deadline, and preserves rendered output
  with leftover template syntax or parse errors so `classifier.py` runs its
  anti-masking escalation path.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import http.client
import io
import json
import os
import posixpath
import re
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .parser import (
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    ManifestParseError,
    _StrictYAMLLoader,
    _decode_raw_utf8,
    _scan_yaml_events,
)
from .types import CHANGE_ADDED, CHANGE_DELETED, CHANGE_MODIFIED, FileChange

HELM_RENDERER_URL_ENV = "KUBEAGENTS_HELM_RENDERER_URL"
CHART_FILENAME = "Chart.yaml"
CHART_FILENAME_LOWER = "chart.yaml"
BASE_VALUES_FILENAME = "values.yaml"
TEMPLATES_DIRNAME = "templates"
CHARTS_DIRNAME = "charts"
CRDS_DIRNAME = "crds"
GITATTRIBUTES_FILENAME = ".gitattributes"
ROOT_STALENESS_SENTINEL = ""
ARCHIVE_TMP_PREFIX = "risk-helm-arch-"
RENDER_PATH = "/v1/render"
DEFAULT_RELEASE_NAME = "release"
DEFAULT_NAMESPACE = "default"
REGULAR_FILE_MODE = "100644"
DEFAULT_KUSTOMIZE_CHART_HOME = "charts"

_REGULAR_FILE_MODES: frozenset[str] = frozenset({"100644", "100664"})
_SYMLINK_OR_GITLINK_MODES: frozenset[str] = frozenset({"120000", "160000"})
_OPAQUE_ARCHIVE_SUFFIXES: tuple[str, ...] = (".tgz", ".tar.gz", ".tar", ".zip")
_DATA_FILE_SUFFIXES: tuple[str, ...] = (".yaml", ".yml", ".json")
_YAML_SUFFIXES: tuple[str, ...] = (".yaml", ".yml")
_TEMPLATE_SUFFIXES: tuple[str, ...] = (".yaml", ".yml", ".json", ".tpl")
_NOTES_FILENAME_LOWER = "notes.txt"
_DISALLOWED_CHART_FILES_LOWER: frozenset[str] = frozenset(
    {"requirements.yaml", "requirements.lock", "chart.lock", ".helmignore"}
)
_RESERVED_ROOT_NAMES_LOWER: frozenset[str] = frozenset(
    {
        "chart.yaml",
        "chart.lock",
        "values.yaml",
        "values.yml",
        "values.schema.json",
        ".helmignore",
        "requirements.yaml",
        "requirements.lock",
    }
)
_KUSTOMIZATION_NAMES_LOWER: frozenset[str] = frozenset(
    {"kustomization.yaml", "kustomization.yml", "kustomization"}
)
_HELMFILE_NAMES_LOWER: frozenset[str] = frozenset(
    {"helmfile.yaml", "helmfile.yml", "helmfile.yaml.gotmpl", "helmfile.yml.gotmpl"}
)
_EXTERNAL_DESCRIPTOR_NAMES_LOWER: frozenset[str] = (
    frozenset({CHART_FILENAME_LOWER, "requirements.yaml"})
    | _KUSTOMIZATION_NAMES_LOWER
    | _HELMFILE_NAMES_LOWER
)
_GITOPS_CONSUMER_KINDS: frozenset[str] = frozenset(
    {"Application", "ApplicationSet", "HelmRelease", "HelmChart"}
)
_GITOPS_CONSUMER_MARKERS: tuple[bytes, ...] = (
    b"Application",
    b"ApplicationSet",
    b"HelmRelease",
    b"HelmChart",
)
_NON_PATH_TOP_KEYS: frozenset[str] = frozenset(
    {
        "apiVersion",
        "kind",
        "metadata",
        "namespace",
        "commonAnnotations",
        "commonLabels",
        "labels",
        "namePrefix",
        "nameSuffix",
        "images",
        "replicas",
        "vars",
        "sortOptions",
        "buildMetadata",
    }
)
_SAFE_DEP_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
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

MAX_HELM_CHARTS = 20
MAX_CHART_FILES = 200
MAX_TAR_MEMBERS = 400
MAX_ARCHIVE_BYTES = 4 * 1024 * 1024
MAX_VALUES_VARIANTS = 8
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_EXTERNAL_SCAN_FILES = 200
MAX_EXTERNAL_YAML_SCAN_FILES = 200
MAX_TOTAL_RENDERS = 32
MAX_TOTAL_RENDER_SECONDS = 45.0
MAX_RENDERER_ERROR_CHARS = 120
DEFAULT_HTTP_TIMEOUT_SECONDS = 15.0
HTTP_READ_CHUNK_BYTES = 65536
MIN_SOCKET_TIMEOUT_SECONDS = 0.05
SHA1_HEX_LEN = 40
SHA256_HEX_LEN = 64
_ASCII_SPACE = 0x20
_ASCII_DEL = 0x7F
_C1_CTRL_END = 0x9F

TreeEntry = tuple[str, str, str, int]  # (mode, obj_type, oid, size)


class _HelmUnsupported(Exception):
    """Raised internally when a Helm chart cannot be rendered safely offline."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP 3xx redirects so the broker cannot be steered into SSRF."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise _HelmUnsupported(f"helm renderer returned unexpected HTTP redirect ({code})")


_RENDERER_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


@dataclasses.dataclass(frozen=True)
class _ExternalConsumerEntry:
    path: str
    refs: frozenset[str]
    parse_failed: bool = False


@dataclasses.dataclass(frozen=True)
class _PreparedChart:
    chart_dir: str
    chart_yaml_path: str
    touched_indices: tuple[int, ...]
    base_files: tuple[str, ...]
    head_files: tuple[str, ...]
    external_paths: tuple[str, ...]
    base_archive: bytes | None
    head_archive: bytes | None
    targets: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]


def _is_under_dir(path: str, directory: str) -> bool:
    if not directory:
        return True
    return path == directory or path.startswith(directory + "/")


def _is_strictly_inside_dir(path: str, directory: str) -> bool:
    if not directory:
        return bool(path)
    return path.startswith(directory + "/")


def _is_overlay_values_filename(name: str) -> bool:
    low = name.lower()
    if low in _RESERVED_ROOT_NAMES_LOWER:
        return False
    if not low.endswith(_YAML_SUFFIXES):
        return False
    if low.startswith(("values.", "values-", "values_")):
        return True
    if low.endswith(
        ("-values.yaml", "-values.yml", "_values.yaml", "_values.yml", ".values.yaml", ".values.yml")
    ):
        return True
    return False


def _is_chart_rel_artifact(rel: str, *, allow_overlays: bool) -> bool:
    if not rel or rel.startswith("/") or rel.endswith("/"):
        return False
    if "/" not in rel:
        if rel in (CHART_FILENAME, BASE_VALUES_FILENAME):
            return True
        if allow_overlays and _is_overlay_values_filename(rel):
            return True
        return False
    top, rest = rel.split("/", 1)
    if not rest:
        return False
    if top == TEMPLATES_DIRNAME:
        parts = rest.split("/")
        if any(not seg or seg.startswith(".") for seg in parts):
            return False
        base_low = parts[-1].lower()
        if base_low == _NOTES_FILENAME_LOWER or base_low in _DISALLOWED_CHART_FILES_LOWER:
            return False
        return base_low.endswith(_TEMPLATE_SUFFIXES)
    if top == CHARTS_DIRNAME:
        if "/" not in rest:
            return False
        sub_name, sub_rel = rest.split("/", 1)
        if (
            not sub_name
            or sub_name.startswith(".")
            or sub_name.lower().endswith(_OPAQUE_ARCHIVE_SUFFIXES)
        ):
            return False
        return _is_chart_rel_artifact(sub_rel, allow_overlays=False)
    return False


def _is_chart_artifact_path(path: str, chart_dir: str) -> bool:
    """Whether `path` is a Helm chart file directly rendered by `helm template`."""
    if chart_dir:
        if not path.startswith(chart_dir + "/"):
            return False
        rel = path[len(chart_dir) + 1 :]
    else:
        rel = path
    return _is_chart_rel_artifact(rel, allow_overlays=True)


def _validate_renderer_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if not url:
        return ""
    if any(ord(ch) <= _ASCII_SPACE or _ASCII_DEL <= ord(ch) <= _C1_CTRL_END for ch in url):
        raise _HelmUnsupported("KUBEAGENTS_HELM_RENDERER_URL contains control or whitespace characters")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise _HelmUnsupported("invalid KUBEAGENTS_HELM_RENDERER_URL")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise _HelmUnsupported("KUBEAGENTS_HELM_RENDERER_URL must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise _HelmUnsupported("KUBEAGENTS_HELM_RENDERER_URL must not contain query or fragment")
    return url


def _list_tree(runner: Any, repo_dir: Path, rev: str) -> tuple[dict[str, TreeEntry], frozenset[str]]:
    from .git_loader import _as_bytes, _run_git

    proc = _run_git(runner, repo_dir, "ls-tree", "-r", "-l", "-z", rev)
    entries: dict[str, TreeEntry] = {}
    specials: set[str] = set()
    raw = _as_bytes(proc.stdout)
    for rec in raw.split(b"\x00"):
        if not rec:
            continue
        if b"\t" not in rec:
            raise _HelmUnsupported("malformed ls-tree record")
        meta_b, path_b = rec.split(b"\t", 1)
        parts = meta_b.decode("ascii", errors="replace").split()
        if len(parts) < 4:
            raise _HelmUnsupported("malformed ls-tree metadata")
        mode, obj_type, oid, size_s = parts[0], parts[1], parts[2], parts[3]
        size = int(size_s) if size_s.isdigit() else 0
        try:
            p_str = path_b.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise _HelmUnsupported("non-UTF-8 path in git tree") from exc
        entries[p_str] = (mode, obj_type, oid, size)
        if mode in _SYMLINK_OR_GITLINK_MODES or obj_type != "blob":
            specials.add(p_str)
    return entries, frozenset(specials)


def _git_blob_digest(blob: bytes, expected_oid: str) -> str:
    header = f"blob {len(blob)}\x00".encode("ascii")
    if len(expected_oid) == SHA1_HEX_LEN:
        return hashlib.sha1(header + blob).hexdigest()  # noqa: S324 — git SHA-1 object ID verification
    if len(expected_oid) == SHA256_HEX_LEN:
        return hashlib.sha256(header + blob).hexdigest()
    raise _HelmUnsupported("unsupported git blob OID length")


def _archive_chart_dir(
    runner: Any,
    repo_dir: Path,
    rev: str,
    chart_dir: str,
    expected_blobs: Mapping[str, tuple[str, int]],
    inspect_paths: frozenset[str],
    scratch_dir: Path,
    remaining_budget: list[int],
) -> tuple[bytes, dict[str, bytes]]:
    """Archive `chart_dir` to a temp file and verify every member's size and git blob hash."""
    from .git_loader import _run_git

    expected_total = sum(sz for _, sz in expected_blobs.values())
    if expected_total > MAX_ARCHIVE_BYTES or expected_total > remaining_budget[0]:
        raise _HelmUnsupported(f"chart {chart_dir or '.'!r} exceeds byte budget")

    fd, tmp_name = tempfile.mkstemp(dir=str(scratch_dir), prefix=ARCHIVE_TMP_PREFIX, suffix=".tar")
    os.close(fd)
    tar_path = Path(tmp_name)
    try:
        args = ["--literal-pathspecs", "archive", "--format=tar", f"--output={tar_path}", rev]
        if chart_dir:
            args.extend(["--", chart_dir])
        _run_git(runner, repo_dir, *args)
        try:
            st_size = tar_path.stat().st_size
        except OSError as exc:
            raise _HelmUnsupported(f"could not stat chart archive: {type(exc).__name__}") from exc
        if st_size <= 0 or st_size > MAX_ARCHIVE_BYTES or st_size > remaining_budget[0]:
            raise _HelmUnsupported(
                f"chart archive for {chart_dir or '.'!r} is empty or exceeds size cap"
            )
        data = tar_path.read_bytes()
    finally:
        tar_path.unlink(missing_ok=True)

    if len(data) != st_size or len(data) > MAX_ARCHIVE_BYTES or len(data) > remaining_budget[0]:
        raise _HelmUnsupported(f"chart archive for {chart_dir or '.'!r} size check failed")
    remaining_budget[0] -= len(data)

    seen: set[str] = set()
    inspected: dict[str, bytes] = {}
    member_count = 0
    try:
        with tarfile.open(
            fileobj=io.BytesIO(data),
            mode="r:",
            encoding="utf-8",
            errors="strict",
        ) as tf:
            for member in tf:
                member_count += 1
                if member_count > MAX_TAR_MEMBERS:
                    raise _HelmUnsupported("chart archive exceeds tar member cap")
                if member.issparse():
                    raise _HelmUnsupported(f"sparse tar member {member.name!r} in chart archive")
                if member.isdir():
                    continue
                if not member.isfile():
                    raise _HelmUnsupported(
                        f"non-regular tar member {member.name!r} in chart archive"
                    )
                if member.name.endswith("/"):
                    raise _HelmUnsupported(f"malformed tar member name {member.name!r}")
                name = member.name[2:] if member.name.startswith("./") else member.name
                if name in seen:
                    raise _HelmUnsupported(f"duplicate tar member {name!r} in chart archive")
                exp = expected_blobs.get(name)
                if exp is None:
                    raise _HelmUnsupported(
                        f"unexpected tar member {name!r} in chart archive"
                    )
                exp_oid, exp_sz = exp
                if member.size != exp_sz:
                    raise _HelmUnsupported(
                        "chart archive disagreed with ls-tree size "
                        "(possible .gitattributes export-ignore/subst)"
                    )
                src = tf.extractfile(member)
                if src is None:
                    raise _HelmUnsupported(f"could not extract tar member {name!r}")
                blob = src.read(exp_sz + 1)
                if len(blob) != exp_sz:
                    raise _HelmUnsupported(
                        "chart archive member read length disagreed with ls-tree"
                    )
                if _git_blob_digest(blob, exp_oid) != exp_oid.lower():
                    raise _HelmUnsupported(
                        "chart archive blob hash disagreed with ls-tree "
                        "(possible .gitattributes export-subst or filter)"
                    )
                seen.add(name)
                if name in inspect_paths:
                    inspected[name] = blob
    except (tarfile.TarError, UnicodeDecodeError, ValueError) as exc:
        if isinstance(exc, _HelmUnsupported):
            raise
        raise _HelmUnsupported(f"invalid git archive tar: {type(exc).__name__}") from exc

    if seen != set(expected_blobs.keys()):
        raise _HelmUnsupported(
            "chart archive omitted expected files (possible .gitattributes export-ignore)"
        )
    return data, inspected


def _casefold_mapping_unique(mapping: Mapping[str, Any], *, context: str) -> dict[str, Any]:
    folded: dict[str, Any] = {}
    for k, v in mapping.items():
        if not isinstance(k, str):
            raise _HelmUnsupported(f"{context} keys must be strings")
        lk = k.casefold()
        if lk in folded:
            raise _HelmUnsupported(f"{context} contains case-folded duplicate key {k!r}")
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
        if j < n and text[j] == "-" and (j + 1 < n and text[j + 1].isspace()):
            j += 1
            while j < n and text[j].isspace():
                j += 1
        if text.startswith("/*", j):
            end_comment = text.find("*/", j + 2)
            if end_comment == -1:
                raise _HelmUnsupported(f"unclosed Go template comment in {rel_path!r}")
            k = end_comment + 2
            while k < n and text[k].isspace():
                k += 1
            if k < n and text[k] == "-":
                k += 1
            if not text.startswith("}}", k):
                raise _HelmUnsupported(f"malformed Go template comment in {rel_path!r}")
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
            raise _HelmUnsupported(f"unclosed Go template action in {rel_path!r}")
    return actions


def _scan_template_for_offline_directives(text: str, rel_path: str) -> None:
    for trimmed in _iter_go_template_actions(text, rel_path):
        if _LOOKUP_CALL_RE.search(trimmed):
            raise _HelmUnsupported(f"offline-invisible Helm lookup in {rel_path!r}")
        if _TPL_CALL_RE.search(trimmed):
            raise _HelmUnsupported(f"dynamic Helm tpl directive in {rel_path!r}")
        if _CAPABILITIES_RE.search(trimmed):
            raise _HelmUnsupported(f"offline-invisible .Capabilities in {rel_path!r}")
        if _DYNAMIC_ROOT_ACCESS_RE.search(trimmed):
            raise _HelmUnsupported(f"dynamic root context access in {rel_path!r}")
        if _RELEASE_ANY_RE.search(trimmed):
            if _RELEASE_UNSAFE_FIELD_RE.search(trimmed):
                raise _HelmUnsupported(f"offline-invisible .Release directive in {rel_path!r}")
            if _RELEASE_DISALLOWED_ACTION_RE.search(trimmed):
                raise _HelmUnsupported(
                    f"conditional or derived .Release.Name/.Namespace in {rel_path!r}"
                )


def _validate_chart_rel_entry(
    sub_rel: str,
    *,
    full_path: str,
    chart_root_prefix: str,
    tree_entries: Mapping[str, TreeEntry],
    allow_overlays: bool,
    chart_yamls: list[str],
    template_files: list[str],
) -> None:
    base = posixpath.basename(sub_rel)
    base_low = base.lower()
    if base_low in _DISALLOWED_CHART_FILES_LOWER:
        raise _HelmUnsupported(f"disallowed chart file {full_path!r}")
    if "/" not in sub_rel:
        if sub_rel == CHART_FILENAME:
            chart_yamls.append(full_path)
            return
        if sub_rel == BASE_VALUES_FILENAME:
            return
        if allow_overlays and _is_overlay_values_filename(sub_rel):
            return
        if base_low in _RESERVED_ROOT_NAMES_LOWER or base_low.endswith(_DATA_FILE_SUFFIXES):
            raise _HelmUnsupported(
                f"unrecognized chart data/values file {full_path!r} is not supported"
            )
        return

    top, rest = sub_rel.split("/", 1)
    if top == CRDS_DIRNAME:
        raise _HelmUnsupported(f"chart CRD directory file {full_path!r} is not supported")
    if top == TEMPLATES_DIRNAME:
        template_files.append(full_path)
        return
    if top == CHARTS_DIRNAME:
        if base_low.endswith(_OPAQUE_ARCHIVE_SUFFIXES):
            raise _HelmUnsupported(f"opaque subchart archive {full_path!r} is not supported")
        if "/" not in rest:
            raise _HelmUnsupported(f"unexpected file {full_path!r} directly under charts/")
        sub_name, nested_rel = rest.split("/", 1)
        if not sub_name or sub_name.startswith(".") or sub_name.lower().endswith(_OPAQUE_ARCHIVE_SUFFIXES):
            raise _HelmUnsupported(f"unsupported subchart entry {full_path!r}")
        nested_root = (
            posixpath.join(chart_root_prefix, CHARTS_DIRNAME, sub_name)
            if chart_root_prefix
            else posixpath.join(CHARTS_DIRNAME, sub_name)
        )
        nested_chart_yaml = posixpath.join(nested_root, CHART_FILENAME)
        if nested_chart_yaml not in tree_entries:
            raise _HelmUnsupported(f"non-chart directory file {full_path!r} under charts/")
        _validate_chart_rel_entry(
            nested_rel,
            full_path=full_path,
            chart_root_prefix=nested_root,
            tree_entries=tree_entries,
            allow_overlays=False,
            chart_yamls=chart_yamls,
            template_files=template_files,
        )
        return

    if base_low.endswith(_DATA_FILE_SUFFIXES):
        raise _HelmUnsupported(
            f"unrecognized subdirectory YAML/JSON file {full_path!r} inside chart is not supported"
        )


def _collect_chart_entries(
    chart_dir: str,
    tree_entries: Mapping[str, TreeEntry],
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Inspect tree entries under `chart_dir`; return `(files, overlays, chart_yamls, templates)`."""
    chart_yaml = posixpath.join(chart_dir, CHART_FILENAME) if chart_dir else CHART_FILENAME
    has_chart_yaml = chart_yaml in tree_entries
    under_paths = [p for p in sorted(tree_entries) if _is_under_dir(p, chart_dir)]
    if not has_chart_yaml:
        if under_paths:
            raise _HelmUnsupported(
                f"entries remain under {chart_dir or '.'!r} without {CHART_FILENAME}"
            )
        return [], [], [], []

    mode, obj_type, _, _ = tree_entries[chart_yaml]
    if obj_type != "blob" or mode not in _REGULAR_FILE_MODES:
        raise _HelmUnsupported(f"non-regular {chart_yaml!r}")

    chart_files: list[str] = []
    overlay_values: list[str] = []
    chart_yamls: list[str] = []
    template_files: list[str] = []
    total_size = 0

    for p in under_paths:
        if chart_dir and not _is_strictly_inside_dir(p, chart_dir):
            raise _HelmUnsupported(f"file entry {p!r} collides with chart directory {chart_dir!r}")
        m, ot, _, sz = tree_entries[p]
        if ot != "blob" or m not in _REGULAR_FILE_MODES:
            raise _HelmUnsupported(f"non-regular entry {p!r} inside chart {chart_dir or '.'!r}")
        total_size += sz
        if len(chart_files) >= MAX_CHART_FILES or total_size > MAX_ARCHIVE_BYTES:
            raise _HelmUnsupported(f"chart {chart_dir or '.'!r} exceeds file/byte cap")
        sub_rel = p[len(chart_dir) + 1 :] if chart_dir else p
        _validate_chart_rel_entry(
            sub_rel,
            full_path=p,
            chart_root_prefix=chart_dir,
            tree_entries=tree_entries,
            allow_overlays=True,
            chart_yamls=chart_yamls,
            template_files=template_files,
        )
        chart_files.append(p)
        if "/" not in sub_rel and _is_overlay_values_filename(sub_rel):
            overlay_values.append(p)

    return chart_files, sorted(overlay_values), chart_yamls, template_files


def _validate_archived_chart_contents(
    chart_yamls: list[str],
    template_files: list[str],
    inspected_blobs: Mapping[str, bytes],
    tree_entries: Mapping[str, TreeEntry],
) -> None:
    """Validate every `Chart.yaml` and template file using verified archive bytes."""
    for cy_path in chart_yamls:
        raw = inspected_blobs.get(cy_path)
        if raw is None:
            raise _HelmUnsupported(f"missing verified bytes for {cy_path!r}")
        try:
            text = _decode_raw_utf8(raw)
            _scan_yaml_events(text)
            doc = yaml.load(text, Loader=_StrictYAMLLoader)  # noqa: S506 — hardened SafeLoader subclass
        except (ManifestParseError, yaml.YAMLError, ValueError) as exc:
            raise _HelmUnsupported(f"invalid YAML in {cy_path!r}: {type(exc).__name__}") from exc
        if not isinstance(doc, dict):
            raise _HelmUnsupported(f"{cy_path!r} must be a YAML mapping")
        folded = _casefold_mapping_unique(doc, context=cy_path)
        deps = folded.get("dependencies")
        if deps is None:
            continue
        if not isinstance(deps, list):
            raise _HelmUnsupported(f"{cy_path!r} dependencies must be a list")
        cy_dir = posixpath.dirname(cy_path)
        charts_prefix = posixpath.join(cy_dir, CHARTS_DIRNAME) if cy_dir else CHARTS_DIRNAME
        for dep in deps:
            if not isinstance(dep, dict):
                raise _HelmUnsupported(f"{cy_path!r} dependency entry must be a mapping")
            dep_folded = _casefold_mapping_unique(dep, context=f"{cy_path} dependency")
            if "repository" in dep_folded:
                repo_val = dep_folded["repository"]
                if repo_val is not None and repo_val != "":
                    raise _HelmUnsupported(
                        f"{cy_path!r} dependency repository values are not supported"
                    )
            for gate_key in ("condition", "tags"):
                if gate_key in dep_folded and dep_folded[gate_key] is not None:
                    raise _HelmUnsupported(
                        f"{cy_path!r} dependency {gate_key!r} gates are not supported offline"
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
                raise _HelmUnsupported(f"invalid local dependency name in {cy_path!r}")
            vendored = posixpath.join(charts_prefix, dep_name, CHART_FILENAME)
            if vendored not in tree_entries:
                raise _HelmUnsupported(f"unvendored dependency {dep_name!r} in {cy_path!r}")

    for tmpl_path in template_files:
        raw = inspected_blobs.get(tmpl_path)
        if raw is None:
            raise _HelmUnsupported(f"missing verified bytes for template {tmpl_path!r}")
        try:
            text = _decode_raw_utf8(raw)
        except ManifestParseError as exc:
            raise _HelmUnsupported(f"template {tmpl_path!r} is not valid UTF-8") from exc
        _scan_template_for_offline_directives(text, tmpl_path)


def _is_clean_consumable_change(fc: FileChange) -> bool:
    from .classifier import (
        _is_critical_governance_path,
        _is_supply_chain_path,
        _is_terraform_path,
        _normalize_path,
        _scan_raw_blob_secrets,
    )

    if fc.integrity_error or fc.oversized or fc.is_binary:
        return False
    for mode in (fc.before_mode, fc.after_mode):
        if mode and mode not in _REGULAR_FILE_MODES:
            return False
    for raw_p in (fc.path, fc.old_path):
        if not raw_p:
            continue
        norm, ok = _normalize_path(raw_p)
        if not ok:
            return False
        if (
            _is_critical_governance_path(norm)
            or _is_supply_chain_path(norm)
            or _is_terraform_path(norm)
        ):
            return False
    if fc.after and _scan_raw_blob_secrets(fc.after, fc.path, is_binary=fc.is_binary):
        return False
    return True


def _add_normalized_ref(base_dir: str, rel: str, out: set[str]) -> None:
    cleaned = rel.strip()
    if not cleaned:
        return
    if cleaned.startswith("/"):
        return
    joined = posixpath.join(base_dir, cleaned) if base_dir else cleaned
    norm = posixpath.normpath(joined)
    if norm == ".":
        out.add("")
    elif norm != ".." and not norm.startswith("../") and not norm.startswith("/"):
        out.add(norm)


def _collect_local_refs(base_dir: str, value: Any, out: set[str]) -> None:
    if isinstance(value, str):
        if "\x00" in value:
            raise _HelmUnsupported("NUL byte in external file reference")
        s = value.strip()
        if not s or "\n" in s or "\r" in s:
            return
        cands = [s]
        if "=" in s:
            rhs = s.split("=", 1)[1].strip()
            if rhs:
                cands.append(rhs)
        for raw in cands:
            c = raw
            low = c.lower()
            if low.startswith("file://"):
                c = c[len("file://") :]
                if "?" in c:
                    c = c.split("?", 1)[0]
                if "#" in c:
                    c = c.split("#", 1)[0]
                c = urllib.parse.unquote(c)
                if "\x00" in c:
                    raise _HelmUnsupported("percent-encoded NUL byte in file:// reference")
                c = c.replace("\\", "/")
            else:
                c = c.replace("\\", "/")
                low_norm = c.lower()
                if "://" in c or "::" in c or low_norm.startswith(("git@", "github.com/", "gitlab.com/")):
                    continue
                if "?" in c:
                    c = c.split("?", 1)[0].strip()
            _add_normalized_ref(base_dir, c, out)
    elif isinstance(value, list):
        for item in value:
            _collect_local_refs(base_dir, item, out)
    elif isinstance(value, Mapping):
        for v in value.values():
            _collect_local_refs(base_dir, v, out)


def _collect_kustomize_helm_chart_refs(ext_dir: str, doc: Mapping[str, Any], out: set[str]) -> None:
    """Resolve Kustomize `helmCharts[].name` under `helmGlobals.chartHome` (default `charts`)."""
    chart_home = DEFAULT_KUSTOMIZE_CHART_HOME
    helm_globals = doc.get("helmGlobals")
    if isinstance(helm_globals, Mapping):
        raw_home = helm_globals.get("chartHome")
        if isinstance(raw_home, str) and raw_home.strip():
            chart_home = raw_home.strip().replace("\\", "/")
    home_base = posixpath.join(ext_dir, chart_home) if ext_dir else chart_home
    helm_charts = doc.get("helmCharts")
    if isinstance(helm_charts, list):
        for entry in helm_charts:
            if not isinstance(entry, Mapping):
                continue
            name = entry.get("name")
            if isinstance(name, str) and name.strip():
                _add_normalized_ref(home_base, name.strip().replace("\\", "/"), out)


def _path_hits_special(path: str, specials: frozenset[str]) -> bool:
    cur = path
    while cur:
        if cur in specials:
            return True
        cur = posixpath.dirname(cur)
    return False


def _scan_external_consumers_for_rev(
    runner: Any,
    repo_dir: Path,
    rev: str,
    tree_entries: Mapping[str, TreeEntry],
    scratch_dir: Path,
    remaining_budget: list[int],
) -> list[_ExternalConsumerEntry]:
    """Batch-read and parse potential external chart consumers once per revision."""
    from .git_loader import _read_blobs_via_archive

    descriptor_paths: list[str] = []
    other_yaml_paths: list[str] = []
    for p in sorted(tree_entries):
        base_low = posixpath.basename(p).lower()
        if base_low in _EXTERNAL_DESCRIPTOR_NAMES_LOWER:
            descriptor_paths.append(p)
        elif base_low.endswith(_YAML_SUFFIXES):
            other_yaml_paths.append(p)

    if len(descriptor_paths) > MAX_EXTERNAL_SCAN_FILES:
        raise _HelmUnsupported("too many external chart/kustomization/helmfile descriptors to scan")
    if len(other_yaml_paths) > MAX_EXTERNAL_YAML_SCAN_FILES:
        raise _HelmUnsupported("too many external YAML files to verify no Argo CD/Flux consumer")

    all_to_read = descriptor_paths + other_yaml_paths
    if not all_to_read:
        return []

    expected_sizes: dict[str, int] = {}
    for p in all_to_read:
        mode, obj_type, _, size = tree_entries[p]
        if p in descriptor_paths and (obj_type != "blob" or mode not in _REGULAR_FILE_MODES):
            raise _HelmUnsupported(f"non-regular external descriptor {p!r}")
        if obj_type != "blob" or mode not in _REGULAR_FILE_MODES:
            continue
        if size > MAX_FILE_BYTES:
            raise _HelmUnsupported(f"external manifest {p!r} exceeds MAX_FILE_BYTES")
        expected_sizes[p] = size

    read_list = sorted(expected_sizes.keys())
    blobs, mismatch, oversized = _read_blobs_via_archive(
        runner,
        repo_dir,
        rev,
        read_list,
        scratch_dir,
        expected_sizes=expected_sizes,
        remaining_budget=remaining_budget,
    )
    if mismatch or oversized or len(blobs) != len(read_list):
        raise _HelmUnsupported("integrity or budget check failed scanning external chart consumers")

    results: list[_ExternalConsumerEntry] = []
    descriptor_set = set(descriptor_paths)

    for ext_path in read_list:
        raw = blobs[ext_path]
        ext_dir = posixpath.dirname(ext_path)
        base_low = posixpath.basename(ext_path).lower()

        if ext_path in descriptor_set:
            try:
                text = _decode_raw_utf8(raw)
                _scan_yaml_events(text)
                docs = [
                    d
                    for d in yaml.load_all(text, Loader=_StrictYAMLLoader)  # noqa: S506 — hardened SafeLoader
                    if d is not None
                ]
            except (ManifestParseError, yaml.YAMLError, ValueError):
                results.append(_ExternalConsumerEntry(path=ext_path, refs=frozenset(), parse_failed=True))
                continue
            if not docs or any(not isinstance(d, dict) for d in docs):
                results.append(_ExternalConsumerEntry(path=ext_path, refs=frozenset(), parse_failed=True))
                continue
            refs: set[str] = set()
            for doc in docs:
                for k, v in doc.items():
                    if k in _NON_PATH_TOP_KEYS:
                        continue
                    _collect_local_refs(ext_dir, v, refs)
                if base_low in _KUSTOMIZATION_NAMES_LOWER:
                    _collect_kustomize_helm_chart_refs(ext_dir, doc, refs)
                elif base_low in _HELMFILE_NAMES_LOWER:
                    for k, v in doc.items():
                        if k not in _NON_PATH_TOP_KEYS:
                            _collect_local_refs("", v, refs)
            results.append(_ExternalConsumerEntry(path=ext_path, refs=frozenset(refs)))
            continue

        # Ordinary `.yaml`/`.yml`: only parse files that may declare an Argo CD / Flux consumer.
        if not any(marker in raw for marker in _GITOPS_CONSUMER_MARKERS):
            continue
        try:
            text = _decode_raw_utf8(raw)
            _scan_yaml_events(text)
            docs = [
                d
                for d in yaml.load_all(text, Loader=_StrictYAMLLoader)  # noqa: S506 — hardened SafeLoader
                if d is not None
            ]
        except (ManifestParseError, yaml.YAMLError, ValueError):
            results.append(_ExternalConsumerEntry(path=ext_path, refs=frozenset(), parse_failed=True))
            continue
        refs = set()
        saw_consumer_kind = False
        for doc in docs:
            if not isinstance(doc, Mapping):
                continue
            kind = doc.get("kind")
            if isinstance(kind, str) and kind in _GITOPS_CONSUMER_KINDS:
                saw_consumer_kind = True
                for k, v in doc.items():
                    if k in _NON_PATH_TOP_KEYS:
                        continue
                    # Argo CD `spec.source.path` and Flux `spec.chart` are repo-root-relative.
                    _collect_local_refs("", v, refs)
                    _collect_local_refs(ext_dir, v, refs)
        if saw_consumer_kind:
            results.append(_ExternalConsumerEntry(path=ext_path, refs=frozenset(refs)))

    return results


def _check_external_consumers_for_chart(
    chart_dir: str,
    consumers: list[_ExternalConsumerEntry],
    specials: frozenset[str],
) -> tuple[bool, list[str]]:
    """Return `(is_externally_referenced, external_paths_checked)` for `chart_dir`."""
    checked: list[str] = []
    for entry in consumers:
        if _is_under_dir(entry.path, chart_dir):
            continue
        checked.append(entry.path)
        if entry.parse_failed:
            raise _HelmUnsupported(f"unparseable external consumer manifest {entry.path!r}")
        for ref in entry.refs:
            if _path_hits_special(ref, specials):
                raise _HelmUnsupported(f"external reference {ref!r} hits symlink or gitlink")
            if ref == chart_dir or _is_under_dir(ref, chart_dir) or _is_under_dir(chart_dir, ref):
                return True, checked
    return False, checked


def target_advances_external_consumer(
    runner: Any,
    repo_dir: Path,
    target_rev: str,
    target_changed_paths: list[str],
    scratch_dir: Path,
    *,
    disable_gitattributes: bool = True,
) -> bool:
    """Fail-closed check for whether `diff_base..target_tip` touched any external chart consumer."""
    from .git_loader import (
        _as_bytes,
        _parse_ls_tree_sizes,
        _read_blobs_via_archive,
        _run_git,
        _temporary_disable_gitattributes,
    )

    if not target_changed_paths:
        return False
    if len(target_changed_paths) > MAX_EXTERNAL_YAML_SCAN_FILES:
        return True

    yaml_candidates: list[str] = []
    for p in target_changed_paths:
        base_low = posixpath.basename(p).lower()
        if base_low == GITATTRIBUTES_FILENAME or base_low in _EXTERNAL_DESCRIPTOR_NAMES_LOWER:
            return True
        if base_low.endswith(_YAML_SUFFIXES):
            yaml_candidates.append(p)

    if not yaml_candidates:
        return False
    try:
        with _temporary_disable_gitattributes(repo_dir, enabled=disable_gitattributes):
            proc = _run_git(
                runner,
                repo_dir,
                "--literal-pathspecs",
                "ls-tree",
                "-r",
                "-l",
                "-z",
                target_rev,
                "--",
                *yaml_candidates,
            )
            sizes = _parse_ls_tree_sizes(_as_bytes(proc.stdout))
            present = sorted(sizes.keys())
            if not present:
                return False
            if any(sizes[p] > MAX_FILE_BYTES for p in present):
                return True
            budget = [MAX_TOTAL_BYTES]
            blobs, mismatch, oversized = _read_blobs_via_archive(
                runner,
                repo_dir,
                target_rev,
                present,
                scratch_dir,
                expected_sizes=sizes,
                remaining_budget=budget,
            )
        if mismatch or oversized or len(blobs) != len(present):
            return True
        for raw in blobs.values():
            if any(marker in raw for marker in _GITOPS_CONSUMER_MARKERS):
                return True
        return False
    except (ValueError, TimeoutError, OSError, subprocess.CalledProcessError):
        return True


def _read_response_bounded(resp: Any, *, max_bytes: int, deadline: float) -> bytes:
    buf = bytearray()
    reader = getattr(resp, "read1", resp.read)
    raw_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _HelmUnsupported("helm renderer response exceeded wall-clock deadline")
        if raw_sock is not None and hasattr(raw_sock, "settimeout"):
            try:
                raw_sock.settimeout(max(MIN_SOCKET_TIMEOUT_SECONDS, remaining))
            except OSError:
                pass
        to_read = min(HTTP_READ_CHUNK_BYTES, max_bytes + 1 - len(buf))
        chunk = reader(to_read)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise _HelmUnsupported("helm renderer response exceeded size cap")
    return bytes(buf)


def _post_render(
    renderer_url: str,
    *,
    archive_bytes: bytes,
    chart_dir: str,
    values_files: tuple[str, ...],
    timeout_seconds: float,
    overall_deadline: float,
) -> bytes:
    call_deadline = min(time.monotonic() + timeout_seconds, overall_deadline)
    remaining = call_deadline - time.monotonic()
    if remaining <= 0:
        raise _HelmUnsupported("helm render wall-clock budget exceeded")

    payload = json.dumps(
        {
            "archive_b64": base64.b64encode(archive_bytes).decode("ascii"),
            "chart_dir": chart_dir,
            "values_files": list(values_files),
            "release_name": DEFAULT_RELEASE_NAME,
            "namespace": DEFAULT_NAMESPACE,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{renderer_url}{RENDER_PATH}",
        data=payload,
        headers={"Content-Type": "application/json", "Connection": "close"},
        method="POST",
    )
    try:
        with _RENDERER_OPENER.open(req, timeout=remaining) as resp:  # noqa: S310 — scheme validated above
            raw = _read_response_bounded(resp, max_bytes=MAX_RESPONSE_BYTES, deadline=call_deadline)
    except _HelmUnsupported:
        raise
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise _HelmUnsupported(f"helm renderer request failed: {type(exc).__name__}") from exc
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _HelmUnsupported("helm renderer returned invalid JSON") from exc
    if not isinstance(body, dict) or body.get("ok") is not True or not isinstance(body.get("rendered"), str):
        err_snip = str(body.get("error") or "unknown")[:MAX_RENDERER_ERROR_CHARS]
        raise _HelmUnsupported(f"helm renderer rejected chart: {err_snip}")
    rendered_bytes = body["rendered"].encode("utf-8")
    if len(rendered_bytes) > MAX_FILE_BYTES:
        raise _HelmUnsupported("rendered Helm YAML exceeds MAX_FILE_BYTES")
    # Preserve rendered output even if it contains leftover template syntax or parse
    # errors so `classifier.py` runs its anti-masking escalation path instead of
    # downgrading valid embedded CRITICAL/HIGH resources to `unknown`.
    return rendered_bytes


def _discover_candidate_chart_dirs(
    raw_changes: list[FileChange],
    base_entries: Mapping[str, TreeEntry],
    head_entries: Mapping[str, TreeEntry],
) -> list[str]:
    """Return outermost chart directories containing `Chart.yaml` that are ancestors of changed files."""
    found: set[str] = set()
    for fc in raw_changes:
        for p in (fc.path, fc.old_path):
            if not p or "\x00" in p:
                continue
            cur = posixpath.dirname(p)
            while True:
                cand = posixpath.join(cur, CHART_FILENAME) if cur else CHART_FILENAME
                if cand in base_entries or cand in head_entries:
                    found.add(cur)
                if not cur:
                    break
                cur = posixpath.dirname(cur)
    ordered = sorted(found, key=lambda d: (0 if not d else d.count("/") + 1, d))
    outermost: list[str] = []
    for d in ordered:
        if any(parent != d and _is_under_dir(d, parent) for parent in outermost):
            continue
        outermost.append(d)
    return outermost[:MAX_HELM_CHARTS]


def _path_boundary_sig(path: str) -> tuple[bool, str, str]:
    from .classifier import _cluster_from_path, _is_production_path, _sync_root

    return (_is_production_path(path), _cluster_from_path(path).lower(), _sync_root(path))


def resolve_helm_changes(
    repo_dir: Path,
    base_rev: str,
    head_rev: str,
    raw_changes: list[FileChange],
    *,
    runner: Any,
    scratch_dir: Path,
    remaining_budget: list[int],
    renderer_url: str | None = None,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    disable_gitattributes: bool = False,
    out_referenced_paths: set[str] | None = None,
) -> list[FileChange]:
    """Replace safely rendered in-repo Helm chart changes with rendered manifest diffs.

    No-op when neither an explicit `renderer_url` nor `KUBEAGENTS_HELM_RENDERER_URL`
    (paired with `out_referenced_paths`) is set. Fails closed per chart on any
    unsupported feature, remote dependency, symlink, external consumer, boundary
    mismatch, secret hit, budget limit, or renderer error.
    """
    from .git_loader import _temporary_disable_gitattributes

    if not raw_changes:
        return raw_changes
    if renderer_url is None:
        if out_referenced_paths is None:
            return raw_changes
        raw_url = os.environ.get(HELM_RENDERER_URL_ENV, "")
    else:
        raw_url = renderer_url
    try:
        url = _validate_renderer_url(raw_url)
    except _HelmUnsupported:
        return raw_changes
    if not url:
        return raw_changes

    # Phase 1: keep `_temporary_disable_gitattributes` scoped strictly to git archive reads.
    prepared: list[_PreparedChart] = []
    with _temporary_disable_gitattributes(repo_dir, enabled=disable_gitattributes):
        try:
            base_entries, base_specials = _list_tree(runner, repo_dir, base_rev)
            head_entries, head_specials = _list_tree(runner, repo_dir, head_rev)
        except (_HelmUnsupported, ValueError, TimeoutError, subprocess.CalledProcessError):
            return raw_changes

        candidate_dirs = _discover_candidate_chart_dirs(raw_changes, base_entries, head_entries)
        if not candidate_dirs:
            return raw_changes

        base_consumers_cache: list[_ExternalConsumerEntry] | None = None
        head_consumers_cache: list[_ExternalConsumerEntry] | None = None
        base_consumers_failed = False
        head_consumers_failed = False
        claimed_indices: set[int] = set()

        for chart_dir in candidate_dirs:
            touched_indices = [
                idx
                for idx, fc in enumerate(raw_changes)
                if idx not in claimed_indices
                and (
                    _is_under_dir(fc.path, chart_dir)
                    or (bool(fc.old_path) and _is_under_dir(fc.old_path, chart_dir))
                )
            ]
            if not touched_indices:
                continue
            if any(not _is_clean_consumable_change(raw_changes[idx]) for idx in touched_indices):
                continue
            if any(
                not _is_chart_artifact_path(raw_changes[idx].path, chart_dir)
                or (
                    bool(raw_changes[idx].old_path)
                    and not _is_chart_artifact_path(raw_changes[idx].old_path, chart_dir)
                )
                for idx in touched_indices
            ):
                continue
            if any(
                bool(raw_changes[idx].old_path)
                and (
                    _is_under_dir(raw_changes[idx].path, chart_dir)
                    != _is_under_dir(raw_changes[idx].old_path, chart_dir)
                )
                for idx in touched_indices
            ):
                continue

            try:
                base_files, base_overlays, base_cys, base_tmpls = _collect_chart_entries(
                    chart_dir, base_entries
                )
                head_files, head_overlays, head_cys, head_tmpls = _collect_chart_entries(
                    chart_dir, head_entries
                )
                if not base_files and not head_files:
                    continue

                ext_paths: list[str] = []
                if base_files:
                    if base_consumers_failed:
                        continue
                    if base_consumers_cache is None:
                        try:
                            base_consumers_cache = _scan_external_consumers_for_rev(
                                runner, repo_dir, base_rev, base_entries, scratch_dir, remaining_budget
                            )
                        except (_HelmUnsupported, ValueError, TimeoutError, subprocess.CalledProcessError):
                            base_consumers_failed = True
                            continue
                    is_ref, checked_b = _check_external_consumers_for_chart(
                        chart_dir, base_consumers_cache, base_specials
                    )
                    if is_ref:
                        continue
                    ext_paths.extend(checked_b)

                if head_files:
                    if head_consumers_failed:
                        continue
                    if head_consumers_cache is None:
                        try:
                            head_consumers_cache = _scan_external_consumers_for_rev(
                                runner, repo_dir, head_rev, head_entries, scratch_dir, remaining_budget
                            )
                        except (_HelmUnsupported, ValueError, TimeoutError, subprocess.CalledProcessError):
                            head_consumers_failed = True
                            continue
                    is_ref, checked_h = _check_external_consumers_for_chart(
                        chart_dir, head_consumers_cache, head_specials
                    )
                    if is_ref:
                        continue
                    ext_paths.extend(checked_h)

                chart_yaml_path = posixpath.join(chart_dir, CHART_FILENAME) if chart_dir else CHART_FILENAME
                all_overlays = sorted(set(base_overlays) | set(head_overlays))
                if len(all_overlays) > MAX_VALUES_VARIANTS:
                    raise _HelmUnsupported("too many overlay values files in chart")

                touched_paths = {raw_changes[idx].path for idx in touched_indices} | {
                    raw_changes[idx].old_path for idx in touched_indices if raw_changes[idx].old_path
                }
                overlay_only = all(
                    posixpath.dirname(p) == chart_dir
                    and _is_overlay_values_filename(posixpath.basename(p))
                    for p in touched_paths
                )
                if overlay_only and base_files and head_files:
                    targets = tuple(
                        (
                            p,
                            (p,) if p in base_overlays else (),
                            (p,) if p in head_overlays else (),
                        )
                        for p in sorted(touched_paths)
                    )
                else:
                    chart_sig = _path_boundary_sig(chart_yaml_path)
                    for p in set(base_files) | set(head_files):
                        if p not in all_overlays and _path_boundary_sig(p) != chart_sig:
                            raise _HelmUnsupported(
                                "chart mixes distinct environment/cluster path boundaries"
                            )
                    t_list: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
                        (chart_yaml_path, (), ())
                    ]
                    for ov in all_overlays:
                        t_list.append(
                            (
                                ov,
                                (ov,) if ov in base_overlays else (),
                                (ov,) if ov in head_overlays else (),
                            )
                        )
                    targets = tuple(t_list)

                base_archive: bytes | None = None
                if base_files:
                    base_expected = {p: (base_entries[p][2], base_entries[p][3]) for p in base_files}
                    base_archive, base_inspected = _archive_chart_dir(
                        runner,
                        repo_dir,
                        base_rev,
                        chart_dir,
                        base_expected,
                        frozenset(base_cys) | frozenset(base_tmpls),
                        scratch_dir,
                        remaining_budget,
                    )
                    _validate_archived_chart_contents(
                        base_cys, base_tmpls, base_inspected, base_entries
                    )

                head_archive: bytes | None = None
                if head_files:
                    head_expected = {p: (head_entries[p][2], head_entries[p][3]) for p in head_files}
                    head_archive, head_inspected = _archive_chart_dir(
                        runner,
                        repo_dir,
                        head_rev,
                        chart_dir,
                        head_expected,
                        frozenset(head_cys) | frozenset(head_tmpls),
                        scratch_dir,
                        remaining_budget,
                    )
                    _validate_archived_chart_contents(
                        head_cys, head_tmpls, head_inspected, head_entries
                    )

                prepared.append(
                    _PreparedChart(
                        chart_dir=chart_dir,
                        chart_yaml_path=chart_yaml_path,
                        touched_indices=tuple(touched_indices),
                        base_files=tuple(base_files),
                        head_files=tuple(head_files),
                        external_paths=tuple(sorted(set(ext_paths))),
                        base_archive=base_archive,
                        head_archive=head_archive,
                        targets=targets,
                    )
                )
                claimed_indices.update(touched_indices)
            except (_HelmUnsupported, ValueError, TimeoutError, subprocess.CalledProcessError):
                continue

    if not prepared:
        return raw_changes

    # Phase 2: perform bounded HTTP renders outside `_temporary_disable_gitattributes`.
    overall_deadline = time.monotonic() + MAX_TOTAL_RENDER_SECONDS
    render_calls_used = 0
    cumulative_rendered_bytes = 0
    consumed_indices: set[int] = set()
    rendered_changes: list[FileChange] = []

    for item in prepared:
        try:
            needed_calls = 0
            for emit_path, b_vals, a_vals in item.targets:
                if item.base_archive is not None and (emit_path == item.chart_yaml_path or bool(b_vals)):
                    needed_calls += 1
                if item.head_archive is not None and (emit_path == item.chart_yaml_path or bool(a_vals)):
                    needed_calls += 1
            if render_calls_used + needed_calls > MAX_TOTAL_RENDERS:
                raise _HelmUnsupported("exceeded maximum total Helm render calls per PR")

            chart_rendered: list[FileChange] = []
            chart_bytes = 0
            for emit_path, b_vals, a_vals in item.targets:
                b_exists = item.base_archive is not None and (
                    emit_path == item.chart_yaml_path or bool(b_vals)
                )
                a_exists = item.head_archive is not None and (
                    emit_path == item.chart_yaml_path or bool(a_vals)
                )
                b_bytes: bytes | None = None
                if b_exists:
                    render_calls_used += 1
                    b_bytes = _post_render(
                        url,
                        archive_bytes=item.base_archive,  # type: ignore[arg-type]
                        chart_dir=item.chart_dir,
                        values_files=b_vals,
                        timeout_seconds=timeout_seconds,
                        overall_deadline=overall_deadline,
                    )
                    chart_bytes += len(b_bytes)
                a_bytes: bytes | None = None
                if a_exists:
                    render_calls_used += 1
                    a_bytes = _post_render(
                        url,
                        archive_bytes=item.head_archive,  # type: ignore[arg-type]
                        chart_dir=item.chart_dir,
                        values_files=a_vals,
                        timeout_seconds=timeout_seconds,
                        overall_deadline=overall_deadline,
                    )
                    chart_bytes += len(a_bytes)
                if cumulative_rendered_bytes + chart_bytes > MAX_TOTAL_BYTES:
                    raise _HelmUnsupported("cumulative rendered Helm YAML exceeds MAX_TOTAL_BYTES")
                if b_bytes is None and a_bytes is None:
                    continue
                if b_bytes is None:
                    ctype = CHANGE_ADDED
                elif a_bytes is None:
                    ctype = CHANGE_DELETED
                else:
                    ctype = CHANGE_MODIFIED
                chart_rendered.append(
                    FileChange(
                        path=emit_path,
                        change_type=ctype,
                        before=b_bytes,
                        after=a_bytes,
                        before_mode=REGULAR_FILE_MODE if b_bytes is not None else "",
                        after_mode=REGULAR_FILE_MODE if a_bytes is not None else "",
                        rendered=True,
                    )
                )
        except (_HelmUnsupported, ValueError, TimeoutError):
            continue

        if not chart_rendered:
            continue
        cumulative_rendered_bytes += chart_bytes
        consumed_indices.update(item.touched_indices)
        rendered_changes.extend(chart_rendered)
        if out_referenced_paths is not None:
            out_referenced_paths.update(item.base_files)
            out_referenced_paths.update(item.head_files)
            out_referenced_paths.update(item.external_paths)
            out_referenced_paths.add(GITATTRIBUTES_FILENAME)
            if item.chart_dir:
                out_referenced_paths.add(item.chart_dir)
            else:
                out_referenced_paths.add(ROOT_STALENESS_SENTINEL)

    if not rendered_changes:
        return raw_changes
    remaining = [fc for idx, fc in enumerate(raw_changes) if idx not in consumed_indices]
    return remaining + rendered_changes
