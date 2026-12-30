#!/usr/bin/env python3
"""Deterministic pre-merge verification door for developer and coding-agent PRs.

Runs kube-agents' existing deterministic safety checks locally or in CI with zero
LLM calls, zero network egress, and zero cluster write permissions:

  1. Decision Memory guard evaluation (``agents/platform/scripts/okf_guard.py``)
     against OKF ``DEC-*`` / ``LES-*`` records in ``knowledge/`` (and any paths
     declared in ``.kube-agents/intent.yaml``).
  2. Deterministic 4-axis PR risk classification
     (``agents/platform/scripts/risk_classifier``) across ``risk_level``,
     ``blast_radius``, ``revertability``, and ``disruptiveness``.
  3. Optional structured pre-merge verification metadata trailer
     (``<!-- kube-agents:verify-pr ... -->``) recording
     ``post_merge_check_mode`` and ``KUBEAGENTS_POST_MERGE_CHECK`` settings for
     external or future post-merge watchers without granting CI cluster write
     credentials (automatic in-cluster ``post_merge_records`` enrollment
     currently applies only to broker-authored ``submit-suggestion`` PRs).

Can be invoked as a standalone CLI or as a zero-cluster MCP stdio server
(``--mcp``) exposing the read-only ``verify_pr`` tool.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, TextIO

import yaml

REPO_ROOT_SELF = Path(__file__).resolve().parent.parent
PLATFORM_SCRIPTS_DIR = REPO_ROOT_SELF / "agents" / "platform" / "scripts"
if str(PLATFORM_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_SCRIPTS_DIR))

import okf_guard  # noqa: E402
import risk_classifier  # noqa: E402
from risk_classifier import parser as rc_parser  # noqa: E402

# --------------------------------------------------------------------------- #
# Named constants (per .agents/rules/core_engineering.md)
# --------------------------------------------------------------------------- #

VERIFY_SCHEMA_VERSION = 1
POST_MERGE_SCHEMA_VERSION = 1
JSON_INDENT = 2

VERDICT_PASS = "pass"
VERDICT_WARN = "warn"
VERDICT_BLOCK = "block"
VERDICTS = (VERDICT_PASS, VERDICT_WARN, VERDICT_BLOCK)

FAIL_ON_BLOCK = "block"
FAIL_ON_WARN = "warn"
FAIL_ON_NEVER = "never"
FAIL_ON_CHOICES = (FAIL_ON_BLOCK, FAIL_ON_WARN, FAIL_ON_NEVER)

FORMAT_JSON = "json"
FORMAT_MARKDOWN = "markdown"
FORMAT_GITHUB_SUMMARY = "github-summary"
FORMAT_CHOICES = (FORMAT_JSON, FORMAT_MARKDOWN, FORMAT_GITHUB_SUMMARY)

POST_MERGE_MODE_REPORT = "report"
POST_MERGE_MODE_SILENT = "silent"
POST_MERGE_MODES = (POST_MERGE_MODE_REPORT, POST_MERGE_MODE_SILENT)
POST_MERGE_SWITCH_NAME = "KUBEAGENTS_POST_MERGE_CHECK"
POST_MERGE_MARKER_OPEN = "<!-- kube-agents:verify-pr"
POST_MERGE_MARKER_CLOSE = "-->"
HTML_COMMENT_CLOSE_RAW = "-->"
HTML_COMMENT_CLOSE_ESCAPED = "--\\u003e"

MAX_RISK_CHOICES = (
    risk_classifier.RISK_LOW,
    risk_classifier.RISK_MEDIUM,
    risk_classifier.RISK_HIGH,
    risk_classifier.RISK_CRITICAL,
)

WARN_RISK_LEVELS = frozenset(
    {
        risk_classifier.RISK_HIGH,
        risk_classifier.RISK_CRITICAL,
        risk_classifier.RISK_UNKNOWN,
    }
)

MANIFEST_PARSE_ERROR_CODE = "MANIFEST_PARSE_ERROR"

# Risk classifier reason codes that represent invalid or untrusted input and
# must fail closed as a blocking verification failure rather than a warning.
BLOCKING_INTEGRITY_CODES = frozenset(
    {
        MANIFEST_PARSE_ERROR_CODE,
        "INVALID_FILE_PATH",
        "ARCHIVE_INTEGRITY_ERROR",
        "SYMLINK_CHANGE",
        "SUBMODULE_CHANGE",
        "UNSUPPORTED_FILE_MODE",
        "DUPLICATE_FILE_PATH",
    }
)

EMPTY_PR_DIFF_CODE = "EMPTY_PR_DIFF"
OKF_RECORD_INVALID_CODE = "OKF_RECORD_INVALID"
MAX_RISK_EXCEEDED_CODE = "MAX_RISK_EXCEEDED"
DECISION_MEMORY_BLOCK_CODE = "DECISION_MEMORY_BLOCKED"
DECISION_MEMORY_WARN_CODE = "DECISION_MEMORY_WARN"

EXIT_OK = 0
EXIT_VERIFICATION_FAILED = 1
EXIT_USAGE_OR_ERROR = 2

DEFAULT_HEAD_REF = "HEAD"
DEFAULT_REPO_ROOT = "."
DEFAULT_GIT_TIMEOUT_SECONDS = 30.0
GIT_ARCHIVE_CHUNK_SIZE = 200
MAX_WALK_ENTRIES = 10_000
MAX_FILE_BYTES = rc_parser.MAX_FILE_BYTES
MAX_TOTAL_BYTES = rc_parser.MAX_TOTAL_BYTES
MAX_MARKDOWN_REASONS = 25
MAX_MARKDOWN_FILES_SHOWN = 20

UTF8_ENCODING = "utf-8"
DECODE_REPLACE = "replace"
NUL_CHAR = "\x00"
NUL_BYTES = b"\x00"
ASCII_SPACE = 0x20
ASCII_DEL = 0x7F
BINARY_SNIFF_BYTES = 8192

INTENT_CONFIG_REL = ".kube-agents/intent.yaml"
KNOWLEDGE_DIR_PREFIX = "knowledge"
KNOWLEDGE_EXTENSIONS = (".md", ".yaml", ".yml")
MARKDOWN_SUFFIX = ".md"
MANIFEST_SUFFIXES = (".yaml", ".yml", ".json")
INTENT_RECORD_LEAVES = ("decision", "lesson", "decisions", "lessons")
VERIFY_BLOBS_TAR_PREFIX = "verify-blobs-"
TAR_SUFFIX = ".tar"
VERIFY_TEMP_DIR_PREFIX = "kube-agents-verify-"
BASE_KNOWLEDGE_DIR_NAME = "base-knowledge"
STAGED_KNOWLEDGE_DIR_NAME = "staged-knowledge"
NAME_STATUS_PAIR_STEP = 2
SKIP_DIR_NAMES = frozenset({".git"})
GIT_EXEC_MODE = "100755"
GIT_REGULAR_MODE = "100644"
GIT_ALLOWED_BLOB_MODES = frozenset({GIT_REGULAR_MODE, GIT_EXEC_MODE})
EXEC_MODE_BITS = 0o111
LS_TREE_MIN_FIELDS = 4
LS_TREE_SIZE_FIELD_INDEX = 3
RENAME_STATUS_TOKEN_COUNT = 3
GIT_FORCED_CONFIG = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "filter.lfs.smudge=",
    "-c",
    "filter.lfs.process=",
)
GIT_REV_FORBIDDEN_PREFIXES = ("-", "^", ":", "+")
GIT_REV_FORBIDDEN_SUBSTRINGS = ("..", "@{")
HEX_SHA_CHARS = frozenset("0123456789abcdefABCDEF")
HEX_OID_LENGTHS = (40, 64)

CLUSTERS_DIR_SEGMENT = "clusters"
CLUSTER_MIN_SEGMENTS = 3
MARKDOWN_UNSAFE_RE = re.compile(r"[`\r\n|]")
PATH_HOSTILE_UNICODE = frozenset(
    {
        "\ufeff",
        "\u200b",
        "\u200c",
        "\u200d",
        "\u200e",
        "\u200f",
        "\u061c",
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
    }
)

VERDICT_BADGES = {
    VERDICT_PASS: "PASS",
    VERDICT_WARN: "WARN",
    VERDICT_BLOCK: "BLOCK",
}
OKF_VERDICT_LABELS = {
    "violates": "VIOLATES",
    "consistent": "CONSISTENT",
    "related": "RELATED",
}

# MCP stdio JSON-RPC constants
MCP_JSONRPC_VERSION = "2.0"
MCP_SERVER_NAME = "kube-agents-verify"
MCP_SERVER_VERSION = "1.0.0"
MCP_DEFAULT_PROTOCOL_VERSION = "2024-11-05"
MCP_SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MCP_TOOL_VERIFY_PR = "verify_pr"
MCP_METHOD_INITIALIZE = "initialize"
MCP_METHOD_PING = "ping"
MCP_METHOD_TOOLS_LIST = "tools/list"
MCP_METHOD_TOOLS_CALL = "tools/call"
MCP_NOTIFICATIONS_PREFIX = "notifications/"
MCP_ERR_PARSE = -32700
MCP_ERR_INVALID_REQUEST = -32600
MCP_ERR_METHOD_NOT_FOUND = -32601
MCP_ERR_INVALID_PARAMS = -32602
MCP_MAX_LINE_BYTES = 1024 * 1024
MCP_MAX_OUTPUT_BYTES = 512 * 1024
MCP_TRUNCATED_SUFFIX = "\n\n_(output truncated at size cap)_\n"
MCP_DRAIN_CHUNK_CHARS = 65536

VERIFY_PR_TOOL_DEFINITION: dict[str, Any] = {
    "name": MCP_TOOL_VERIFY_PR,
    "description": (
        "Run kube-agents deterministic pre-merge verification (Decision Memory "
        "OKF DEC-*/LES-* guards plus 4-axis PR risk classification) against a "
        "local GitOps repository or manifest paths. Requires zero cluster "
        "credentials, zero LLM calls, and zero write permissions."
    ),
    "inputSchema": {
        "type": "object",
        "required": ["repo_root"],
        "properties": {
            "repo_root": {
                "type": "string",
                "description": "Path to the target GitOps repository root.",
            },
            "base_ref": {
                "type": "string",
                "description": (
                    "Git base revision to diff against (for example 'main' or a "
                    "commit SHA). Provide base_ref, files, or both."
                ),
            },
            "head_ref": {
                "type": "string",
                "description": (
                    "Git head revision when using base_ref (default: 'HEAD'). "
                    "Ignored when worktree is true."
                ),
            },
            "worktree": {
                "type": "boolean",
                "description": (
                    "When true with base_ref, verify uncommitted working-tree "
                    "changes against base_ref instead of committed HEAD."
                ),
            },
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Explicit repository-relative manifest files or directories "
                    "to verify."
                ),
            },
            "knowledge_root": {
                "type": "string",
                "description": (
                    "Optional override directory holding OKF knowledge/ records "
                    "(defaults to base_ref in git range mode, else repo_root)."
                ),
            },
            "max_risk": {
                "type": "string",
                "enum": list(MAX_RISK_CHOICES),
                "description": (
                    "Optional risk ceiling; a higher risk level (or unknown) "
                    "produces a block verdict."
                ),
            },
            "post_merge_marker": {
                "type": "boolean",
                "description": (
                    "Include a structured <!-- kube-agents:verify-pr ... --> "
                    "pre-merge verification metadata trailer (recording "
                    "post_merge_check_mode for external or future post-merge "
                    "watchers; automatic in-cluster post_merge_records enrollment "
                    "currently applies only to broker-authored submit-suggestion PRs)."
                ),
            },
            "post_merge_mode": {
                "type": "string",
                "enum": list(POST_MERGE_MODES),
                "description": (
                    "Value for post_merge_check_mode recorded in the verification "
                    "trailer ('report' or 'silent'; default: 'report')."
                ),
            },
            "format": {
                "type": "string",
                "enum": list(FORMAT_CHOICES),
                "description": (
                    "Output format ('markdown', 'json', or 'github-summary'; "
                    "default: 'markdown')."
                ),
            },
        },
    },
}


class VerifyError(ValueError):
    """Operational, path-safety, or git error that prevents verification."""


class _LocalCandidate(NamedTuple):
    rel: str
    full: Path
    size: int


# --------------------------------------------------------------------------- #
# Path & Git safety helpers
# --------------------------------------------------------------------------- #


def _defang_markdown(text: str) -> str:
    """Escape characters that could break Markdown tables, code spans, or fences."""
    return MARKDOWN_UNSAFE_RE.sub("?", text)


def _validate_rev(rev: str, label: str) -> str:
    """Reject empty, option-like, range, or control-character git revisions."""
    if not isinstance(rev, str) or not rev:
        raise VerifyError(f"invalid git {label} revision: {rev!r}")
    if rev.startswith(GIT_REV_FORBIDDEN_PREFIXES):
        raise VerifyError(f"invalid git {label} revision: {rev!r}")
    if any(token in rev for token in GIT_REV_FORBIDDEN_SUBSTRINGS):
        raise VerifyError(f"invalid git {label} revision: {rev!r}")
    if any(ord(ch) < ASCII_SPACE or ord(ch) == ASCII_DEL or ch.isspace() for ch in rev):
        raise VerifyError(f"invalid git {label} revision: {rev!r}")
    return rev


def validate_repo_root(raw_root: str) -> Path:
    """Return the canonical path for ``raw_root``, refusing missing or non-dir paths."""
    if not isinstance(raw_root, str) or not raw_root.strip() or NUL_CHAR in raw_root:
        raise VerifyError(f"invalid --repo-root: {raw_root!r}")
    candidate = Path(raw_root)
    try:
        st = os.stat(candidate)
    except OSError as exc:
        raise VerifyError(f"repository root does not exist: {raw_root}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise VerifyError(f"repository root is not a directory: {raw_root}")
    return candidate.resolve()


def _check_no_symlink_components(root: Path, rel_posix: str) -> Path:
    """Walk every segment of ``rel_posix`` under ``root`` with ``lstat`` and refuse symlinks."""
    cur = root
    for seg in rel_posix.split("/"):
        cur = cur / seg
        try:
            st = os.lstat(cur)
        except FileNotFoundError as exc:
            raise VerifyError(f"path does not exist under repository root: {rel_posix}") from exc
        except OSError as exc:
            raise VerifyError(f"cannot inspect path {rel_posix}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise VerifyError(f"refusing symbolic link path: {rel_posix}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        raise VerifyError(f"path escapes repository root: {rel_posix}")
    return cur


def _validate_rel_posix_syntax(raw_path: str) -> str:
    """Validate and normalize a repository-relative POSIX path string."""
    if not isinstance(raw_path, str) or not raw_path or NUL_CHAR in raw_path or "\\" in raw_path:
        raise VerifyError(f"invalid relative path: {raw_path!r}")
    if raw_path.startswith("/"):
        raise VerifyError(f"path must be relative to repository root: {raw_path!r}")
    for ch in raw_path:
        if ord(ch) < ASCII_SPACE or ord(ch) == ASCII_DEL or ch in PATH_HOSTILE_UNICODE:
            raise VerifyError(f"path contains disallowed control or bidi character: {raw_path!r}")
    trimmed = raw_path.rstrip("/")
    if not trimmed:
        raise VerifyError(f"invalid relative path: {raw_path!r}")
    parts = trimmed.split("/")
    for seg in parts:
        if not seg or seg in (".", ".."):
            raise VerifyError(f"path traversal or empty segment refused: {raw_path!r}")
        if seg.lower() == ".git" or seg.lower().startswith("git~"):
            raise VerifyError(f"refusing .git path: {raw_path!r}")
    norm = posixpath.normpath(trimmed)
    if norm in (".", "..") or norm.startswith("../"):
        raise VerifyError(f"path escapes repository root: {raw_path!r}")
    return norm


def normalize_user_path(repo_root: Path, raw_path: str) -> str:
    """Normalize a user-supplied path (relative or inside ``repo_root``) and refuse escapes."""
    if not isinstance(raw_path, str) or not raw_path.strip() or NUL_CHAR in raw_path:
        raise VerifyError(f"invalid path: {raw_path!r}")
    if "\\" in raw_path:
        raise VerifyError(f"invalid path separator in: {raw_path!r}")
    stripped = raw_path.strip()
    if stripped == ".":
        return "."
    if os.path.isabs(stripped):
        candidate = Path(stripped)
        try:
            rel_obj = candidate.relative_to(repo_root)
        except ValueError as exc:
            raise VerifyError(f"absolute path escapes repository root: {raw_path!r}") from exc
        rel_str = rel_obj.as_posix()
        if rel_str == ".":
            return "."
        return _validate_rel_posix_syntax(rel_str)
    # Trim leading "./" segments without losing detection of "..".
    while stripped.startswith("./"):
        stripped = stripped[len("./") :]
    if not stripped or stripped == ".":
        return "."
    return _validate_rel_posix_syntax(stripped)


def _open_regular_nofollow(path: Path) -> int:
    """Open a regular file without following symlinks or blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise VerifyError(f"refusing non-regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_regular_file_bounded(path: Path, max_bytes: int) -> tuple[bytes | None, bool, str]:
    """Read at most ``max_bytes`` from a regular file without following symlinks."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise VerifyError(f"cannot stat file {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise VerifyError(f"refusing symbolic link: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise VerifyError(f"refusing non-regular file: {path}")
    mode = GIT_EXEC_MODE if (st.st_mode & EXEC_MODE_BITS) else GIT_REGULAR_MODE
    if st.st_size > max_bytes:
        return None, True, mode
    try:
        fd = _open_regular_nofollow(path)
    except OSError as exc:
        raise VerifyError(f"cannot open file {path}: {exc}") from exc
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(max_bytes + 1)
    if len(raw) > max_bytes:
        return None, True, mode
    return raw, False, mode


def _looks_binary(data: bytes | None) -> bool:
    return bool(data) and NUL_BYTES in data[:BINARY_SNIFF_BYTES]


def _collect_directory_files(repo_root: Path, start_dir: Path, rel_prefix: str) -> list[str]:
    """Walk regular files under ``start_dir`` without following symlinks or entering ``.git``."""
    found: list[str] = []
    stack: list[tuple[Path, str]] = [(start_dir, rel_prefix)]
    while stack:
        cur_dir, cur_rel = stack.pop()
        with os.scandir(cur_dir) as entries_iter:
            entries = sorted(entries_iter, key=lambda entry: entry.name)
        for entry in reversed(entries):
            if entry.name.lower() in SKIP_DIR_NAMES:
                continue
            child_rel = f"{cur_rel}/{entry.name}" if cur_rel else entry.name
            if entry.is_symlink():
                raise VerifyError(f"refusing symbolic link path: {child_rel}")
            if entry.is_dir(follow_symlinks=False):
                stack.append((Path(entry.path), child_rel))
            elif entry.is_file(follow_symlinks=False):
                found.append(_validate_rel_posix_syntax(child_rel))
            else:
                raise VerifyError(f"refusing special file path: {child_rel}")
            if len(found) > MAX_WALK_ENTRIES:
                raise VerifyError(
                    f"directory exceeds maximum of {MAX_WALK_ENTRIES} files: {rel_prefix or '.'}"
                )
    return sorted(found)


def collect_explicit_files(repo_root: Path, raw_paths: Sequence[str]) -> list[str]:
    """Resolve explicit file/directory arguments into validated repo-relative paths."""
    collected: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        rel = normalize_user_path(repo_root, raw)
        if rel == ".":
            for item in _collect_directory_files(repo_root, repo_root, ""):
                if item not in seen:
                    seen.add(item)
                    collected.append(item)
            continue
        full = _check_no_symlink_components(repo_root, rel)
        st = os.lstat(full)
        if stat.S_ISDIR(st.st_mode):
            for item in _collect_directory_files(repo_root, full, rel):
                if item not in seen:
                    seen.add(item)
                    collected.append(item)
        elif stat.S_ISREG(st.st_mode):
            if rel not in seen:
                seen.add(rel)
                collected.append(rel)
        else:
            raise VerifyError(f"refusing non-regular file path: {rel}")
    return sorted(collected)


def _run_git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    """Run hardened offline git plumbing against ``repo_root``."""
    is_bare = (repo_root / "HEAD").is_file() and not (repo_root / ".git").exists()
    prefix = ("--git-dir=.",) if is_bare else ()
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "",
    }
    try:
        proc = subprocess.run(
            ["git", *GIT_FORCED_CONFIG, *prefix, *args],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=False,
            check=check,
            timeout=DEFAULT_GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise VerifyError(f"git command timed out after {exc.timeout}s") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode(UTF8_ENCODING, errors=DECODE_REPLACE).strip()
        first = detail.splitlines()[0] if detail else f"exit status {exc.returncode}"
        raise VerifyError(f"git {args[0] if args else ''} failed: {first}") from exc
    except OSError as exc:
        raise VerifyError(f"failed to execute git: {exc}") from exc
    return proc


def _resolve_git_commit(repo_root: Path, rev: str, label: str) -> str:
    """Resolve ``rev`` to a full commit SHA inside ``repo_root``."""
    clean = _validate_rev(rev, label)
    proc = _run_git(repo_root, "rev-parse", "--verify", f"{clean}^{{commit}}")
    oid = proc.stdout.decode(UTF8_ENCODING, errors=DECODE_REPLACE).strip()
    if len(oid) not in HEX_OID_LENGTHS or not all(ch in HEX_SHA_CHARS for ch in oid):
        raise VerifyError(f"could not resolve git {label} revision {rev!r}")
    return oid


def _resolve_diff_base(repo_root: Path, base_oid: str, head_oid: str) -> str:
    """Return merge-base of ``base_oid`` and ``head_oid``, falling back to ``base_oid``."""
    proc = _run_git(repo_root, "merge-base", base_oid, head_oid, check=False)
    if proc.returncode == 0:
        mb = proc.stdout.decode(UTF8_ENCODING, errors=DECODE_REPLACE).strip()
        if len(mb) in HEX_OID_LENGTHS and all(ch in HEX_SHA_CHARS for ch in mb):
            return mb
    return base_oid


def _is_manifest_path(rel: str) -> bool:
    """Return True if ``rel`` is a YAML or JSON manifest path."""
    return rel.lower().endswith(MANIFEST_SUFFIXES)


def _ls_tree_sizes(repo_root: Path, rev: str, paths: Sequence[str]) -> dict[str, int]:
    """Return ``{rel_path: blob_size}`` for regular blobs in ``paths`` at ``rev``."""
    sizes: dict[str, int] = {}
    unique_paths = sorted(set(paths))
    for start in range(0, len(unique_paths), GIT_ARCHIVE_CHUNK_SIZE):
        chunk = unique_paths[start : start + GIT_ARCHIVE_CHUNK_SIZE]
        proc = _run_git(
            repo_root,
            "--literal-pathspecs",
            "ls-tree",
            "-r",
            "-l",
            "-z",
            rev,
            "--",
            *chunk,
            check=True,
        )
        for record in proc.stdout.split(NUL_BYTES):
            if not record or b"\t" not in record:
                continue
            meta_bytes, path_bytes = record.split(b"\t", 1)
            parts = meta_bytes.decode("ascii", errors=DECODE_REPLACE).split()
            if (
                len(parts) >= LS_TREE_MIN_FIELDS
                and parts[0] in GIT_ALLOWED_BLOB_MODES
                and parts[LS_TREE_SIZE_FIELD_INDEX].isdigit()
            ):
                try:
                    rel = path_bytes.decode(UTF8_ENCODING, errors="strict")
                except UnicodeDecodeError as exc:
                    raise VerifyError(f"non-UTF-8 path in git tree at {rev}: {exc}") from exc
                sizes[rel] = int(parts[LS_TREE_SIZE_FIELD_INDEX])
    return sizes


def _read_git_blobs(
    repo_root: Path,
    rev: str,
    paths: Sequence[str],
    scratch_dir: Path,
    *,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> tuple[dict[str, bytes], set[str]]:
    """Read bounded blob bytes for ``paths`` at ``rev`` via ``git archive`` in RAM."""
    if not paths:
        return {}, set()
    sizes = _ls_tree_sizes(repo_root, rev, paths)
    present_paths = [rel for rel in set(paths) if rel in sizes]
    present_paths.sort(key=lambda rel: (0 if _is_manifest_path(rel) else 1, sizes[rel], rel))
    to_fetch: list[str] = []
    oversize: set[str] = set()
    budget = max(0, max_total_bytes)
    for rel in present_paths:
        sz = sizes[rel]
        if sz > MAX_FILE_BYTES or sz > budget:
            oversize.add(rel)
            continue
        budget -= sz
        to_fetch.append(rel)

    blobs: dict[str, bytes] = {}
    if not to_fetch:
        return blobs, oversize

    fd, tar_name = tempfile.mkstemp(
        dir=str(scratch_dir), prefix=VERIFY_BLOBS_TAR_PREFIX, suffix=TAR_SUFFIX
    )
    os.close(fd)
    tar_path = Path(tar_name)
    remaining = max(0, max_total_bytes)
    try:
        for start in range(0, len(to_fetch), GIT_ARCHIVE_CHUNK_SIZE):
            chunk = to_fetch[start : start + GIT_ARCHIVE_CHUNK_SIZE]
            _run_git(
                repo_root,
                "--literal-pathspecs",
                "archive",
                "--format=tar",
                f"--output={tar_path}",
                rev,
                "--",
                *chunk,
            )
            try:
                if tar_path.stat().st_size == 0:
                    raise VerifyError(
                        f"git archive produced empty archive at {rev} "
                        "(check .gitattributes export-ignore)"
                    )
                with tarfile.open(tar_path, "r") as archive:
                    for member in archive.getmembers():
                        if member.isdir():
                            continue
                        if member.issym() or member.islnk() or not member.isreg():
                            raise VerifyError(
                                f"unexpected non-regular archive member {member.name!r} at {rev}"
                            )
                        name = _validate_rel_posix_syntax(member.name)
                        expected_size = sizes.get(name)
                        if expected_size is None:
                            raise VerifyError(f"unexpected archive member {name!r} at {rev}")
                        if name in blobs:
                            raise VerifyError(f"duplicate archive member {name!r} at {rev}")
                        if member.size != expected_size:
                            raise VerifyError(
                                f"git archive size mismatch for {name!r} at {rev} "
                                f"(expected {expected_size}, got {member.size}; "
                                "check .gitattributes export-subst or filters)"
                            )
                        if member.size > MAX_FILE_BYTES or member.size > remaining:
                            oversize.add(name)
                            continue
                        extracted = archive.extractfile(member)
                        if extracted is None:
                            raise VerifyError(f"could not extract archive member {name!r} at {rev}")
                        cap = min(MAX_FILE_BYTES + 1, remaining + 1)
                        raw = extracted.read(cap)
                        if len(raw) != expected_size:
                            raise VerifyError(
                                f"git archive byte-count mismatch for {name!r} at {rev} "
                                f"(expected {expected_size}, got {len(raw)})"
                            )
                        remaining -= len(raw)
                        blobs[name] = raw
            except (tarfile.TarError, OSError) as exc:
                raise VerifyError(
                    f"failed to read git archive at {rev} "
                    f"(check .gitattributes export-ignore): {exc}"
                ) from exc
    finally:
        tar_path.unlink(missing_ok=True)
    return blobs, oversize


def _list_git_knowledge_files(repo_root: Path, rev: str, prefixes: Sequence[str]) -> list[str]:
    """List OKF markdown/yaml paths under ``prefixes`` at ``rev``."""
    found: list[str] = []
    seen: set[str] = set()
    for prefix in prefixes:
        proc = _run_git(
            repo_root,
            "--literal-pathspecs",
            "ls-tree",
            "-r",
            "-z",
            "--name-only",
            rev,
            "--",
            prefix,
            check=True,
        )
        for raw in proc.stdout.split(NUL_BYTES):
            if not raw:
                continue
            try:
                rel = raw.decode(UTF8_ENCODING, errors="strict")
            except UnicodeDecodeError as exc:
                raise VerifyError(f"non-UTF-8 knowledge path under {prefix!r} at {rev}: {exc}") from exc
            if not rel.lower().endswith(KNOWLEDGE_EXTENSIONS):
                continue
            norm = _validate_rel_posix_syntax(rel)
            if norm not in seen:
                seen.add(norm)
                found.append(norm)
    return sorted(found)


def _extract_base_knowledge(repo_root: Path, base_oid: str, dest_root: Path, scratch_dir: Path) -> bool:
    """Extract base-branch ``knowledge/`` and ``.kube-agents/intent.yaml`` into ``dest_root``."""
    base_files = _list_git_knowledge_files(repo_root, base_oid, (KNOWLEDGE_DIR_PREFIX, INTENT_CONFIG_REL))
    if not base_files:
        return False
    blobs, oversize = _read_git_blobs(repo_root, base_oid, base_files, scratch_dir)
    if oversize:
        raise VerifyError(
            f"base-branch knowledge file(s) exceed size cap: {', '.join(sorted(oversize))}"
        )
    missing = sorted(set(base_files) - set(blobs))
    if missing:
        raise VerifyError(
            "failed to extract base-branch knowledge file(s) "
            f"(check .gitattributes export-ignore or symlinks): {', '.join(missing)}"
        )
    used_bytes = 0
    for rel, raw in blobs.items():
        used_bytes += len(raw)
        target = dest_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    intent_path = dest_root / INTENT_CONFIG_REL
    if intent_path.is_file():
        try:
            loaded = yaml.safe_load(intent_path.read_text(encoding=UTF8_ENCODING, errors=DECODE_REPLACE))
        except yaml.YAMLError as exc:
            raise VerifyError(f"invalid YAML in base-branch {INTENT_CONFIG_REL}: {exc}") from exc
        raw_extra = loaded.get("paths") if isinstance(loaded, dict) else None
        if isinstance(raw_extra, list):
            extra_prefixes: list[str] = []
            for entry in raw_extra:
                cleaned = str(entry or "").strip().strip("/")
                if not cleaned:
                    continue
                extra_prefixes.append(_validate_rel_posix_syntax(cleaned))
            if extra_prefixes:
                extra_files = [
                    rel
                    for rel in _list_git_knowledge_files(repo_root, base_oid, extra_prefixes)
                    if rel not in blobs
                ]
                if extra_files:
                    remaining_budget = max(0, MAX_TOTAL_BYTES - used_bytes)
                    extra_blobs, extra_oversize = _read_git_blobs(
                        repo_root,
                        base_oid,
                        extra_files,
                        scratch_dir,
                        max_total_bytes=remaining_budget,
                    )
                    if extra_oversize:
                        raise VerifyError(
                            "base-branch knowledge file(s) exceed size cap: "
                            f"{', '.join(sorted(extra_oversize))}"
                        )
                    missing_extra = sorted(set(extra_files) - set(extra_blobs))
                    if missing_extra:
                        raise VerifyError(
                            "failed to extract base-branch knowledge file(s) "
                            f"(check .gitattributes export-ignore or symlinks): {', '.join(missing_extra)}"
                        )
                    for rel, raw in extra_blobs.items():
                        target = dest_root / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(raw)
    return True


def _lstat_no_symlink_if_exists(root: Path, rel_posix: str) -> tuple[Path, os.stat_result] | None:
    """Walk ``rel_posix`` under ``root`` with ``lstat``; refuse symlinks, return None if absent."""
    cur = root
    st: os.stat_result | None = None
    for seg in rel_posix.split("/"):
        cur = cur / seg
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise VerifyError(f"cannot inspect knowledge path {rel_posix}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise VerifyError(f"refusing symbolic link in knowledge path: {rel_posix}")
    assert st is not None
    if not cur.resolve().is_relative_to(root):
        raise VerifyError(f"knowledge path escapes root: {rel_posix}")
    return cur, st


def _stage_local_knowledge(source_root: Path, dest_root: Path) -> bool:
    """Stage local OKF knowledge files into ``dest_root`` with symlink and size bounds."""
    remaining = MAX_TOTAL_BYTES
    staged_any = False
    record_dirs: list[str] = []

    intent_found = _lstat_no_symlink_if_exists(source_root, INTENT_CONFIG_REL)
    if intent_found is not None:
        intent_path, intent_st = intent_found
        if not stat.S_ISREG(intent_st.st_mode):
            raise VerifyError(f"refusing non-regular knowledge config: {INTENT_CONFIG_REL}")
        raw_intent, is_over, _ = _read_regular_file_bounded(
            intent_path, min(MAX_FILE_BYTES, remaining)
        )
        if is_over or raw_intent is None:
            raise VerifyError(f"knowledge config exceeds size cap: {INTENT_CONFIG_REL}")
        remaining -= len(raw_intent)
        target_intent = dest_root / INTENT_CONFIG_REL
        target_intent.parent.mkdir(parents=True, exist_ok=True)
        target_intent.write_bytes(raw_intent)
        staged_any = True
        try:
            loaded = yaml.safe_load(raw_intent.decode(UTF8_ENCODING, errors=DECODE_REPLACE))
        except yaml.YAMLError as exc:
            raise VerifyError(f"invalid YAML in {INTENT_CONFIG_REL}: {exc}") from exc
        if isinstance(loaded, dict) and isinstance(loaded.get("paths"), list):
            for raw_p in loaded["paths"]:
                cleaned = str(raw_p or "").strip().strip("/")
                if not cleaned:
                    continue
                norm_p = _validate_rel_posix_syntax(cleaned)
                if norm_p not in record_dirs:
                    record_dirs.append(norm_p)
                for leaf in INTENT_RECORD_LEAVES:
                    cand = f"{norm_p}/{leaf}"
                    if cand not in record_dirs:
                        record_dirs.append(cand)

    for default_dir in okf_guard.RECORD_DIRS:
        if default_dir not in record_dirs:
            record_dirs.append(default_dir)

    staged_files: set[str] = set()
    walked_count = 0
    for sub in record_dirs:
        found = _lstat_no_symlink_if_exists(source_root, sub)
        if found is None:
            continue
        dir_path, dir_st = found
        if not stat.S_ISDIR(dir_st.st_mode):
            continue
        with os.scandir(dir_path) as entries_iter:
            entries = sorted(entries_iter, key=lambda entry: entry.name)
        for entry in entries:
            walked_count += 1
            if walked_count > MAX_WALK_ENTRIES:
                raise VerifyError(
                    f"knowledge directory exceeds maximum of {MAX_WALK_ENTRIES} entries: {sub}"
                )
            if not entry.name.lower().endswith(MARKDOWN_SUFFIX):
                continue
            child_rel = _validate_rel_posix_syntax(f"{sub}/{entry.name}")
            if child_rel in staged_files:
                continue
            if entry.is_symlink():
                raise VerifyError(f"refusing symbolic link in knowledge path: {child_rel}")
            if entry.is_dir(follow_symlinks=False):
                continue
            if not entry.is_file(follow_symlinks=False):
                raise VerifyError(f"refusing non-regular file in knowledge path: {child_rel}")
            raw_rec, is_over, _ = _read_regular_file_bounded(
                Path(entry.path), min(MAX_FILE_BYTES, remaining)
            )
            if is_over or raw_rec is None:
                raise VerifyError(f"knowledge record exceeds size cap: {child_rel}")
            remaining -= len(raw_rec)
            target = dest_root / child_rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw_rec)
            staged_files.add(child_rel)
            staged_any = True

    return staged_any


def _parse_name_status_z(raw: bytes) -> list[tuple[str, str]]:
    """Parse ``git diff-tree/diff --name-status --no-renames -z`` output."""
    tokens = [tok for tok in raw.split(NUL_BYTES) if tok]
    entries: list[tuple[str, str]] = []
    idx = 0
    while idx < len(tokens):
        first = tokens[idx].decode(UTF8_ENCODING, errors=DECODE_REPLACE).strip()
        if len(first) in HEX_OID_LENGTHS and all(ch in HEX_SHA_CHARS for ch in first):
            idx += 1
            continue
        if idx + 1 >= len(tokens):
            break
        if first.startswith(("R", "C")) and idx + NAME_STATUS_PAIR_STEP < len(tokens):
            path_bytes = tokens[idx + NAME_STATUS_PAIR_STEP]
            idx += RENAME_STATUS_TOKEN_COUNT
        else:
            path_bytes = tokens[idx + 1]
            idx += NAME_STATUS_PAIR_STEP
        try:
            rel = path_bytes.decode(UTF8_ENCODING, errors="strict")
        except UnicodeDecodeError:
            rel = path_bytes.decode(UTF8_ENCODING, errors=DECODE_REPLACE)
        entries.append((first, rel))
    return entries


# --------------------------------------------------------------------------- #
# Verification core
# --------------------------------------------------------------------------- #


def _load_git_range_inputs(
    repo_root: Path,
    base_oid: str,
    head_oid: str,
    scratch_dir: Path,
) -> tuple[risk_classifier.ClassificationResult, dict[str, str | None], set[str], list[str]]:
    """Run risk classification and build OKF changed-file map for ``base_oid..head_oid``."""
    diff_base = _resolve_diff_base(repo_root, base_oid, head_oid)
    risk_result, changed_paths = risk_classifier.classify_git_range(
        repo_root,
        diff_base,
        head_oid,
        scratch_dir=scratch_dir,
    )
    diff_proc = _run_git(
        repo_root,
        "diff-tree",
        "-r",
        "--no-renames",
        "--name-status",
        "-z",
        diff_base,
        head_oid,
        "--",
    )
    status_entries = _parse_name_status_z(diff_proc.stdout)
    non_deleted: list[str] = []
    deleted: set[str] = set()
    ordered_paths: list[str] = []
    for status, rel in status_entries:
        ordered_paths.append(rel)
        if status.startswith("D"):
            deleted.add(rel)
        else:
            non_deleted.append(rel)

    head_blobs, oversize = _read_git_blobs(repo_root, head_oid, non_deleted, scratch_dir)
    for rel in non_deleted:
        if rel not in head_blobs and rel not in oversize:
            oversize.add(rel)

    changed_map: dict[str, str | None] = {}
    for rel in ordered_paths:
        if rel in deleted:
            changed_map[rel] = None
        elif rel in oversize:
            changed_map[rel] = None
        else:
            raw = head_blobs.get(rel, b"")
            changed_map[rel] = raw.decode(UTF8_ENCODING, errors=DECODE_REPLACE)

    return risk_result, changed_map, oversize, sorted(set(changed_paths or ordered_paths))


def _load_worktree_inputs(
    repo_root: Path,
    base_oid: str,
    scratch_dir: Path,
    explicit_files: Sequence[str] | None = None,
) -> tuple[risk_classifier.ClassificationResult, dict[str, str | None], set[str], list[str]]:
    """Compare working-tree files against ``base_oid`` for risk and OKF checks."""
    if explicit_files is not None:
        rel_files = collect_explicit_files(repo_root, explicit_files)
        deleted_set: set[str] = set()
    else:
        diff_proc = _run_git(
            repo_root,
            "diff",
            "--no-renames",
            "--name-status",
            "-z",
            base_oid,
            "--",
        )
        status_entries = _parse_name_status_z(diff_proc.stdout)
        untracked_proc = _run_git(
            repo_root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
        )
        untracked: list[str] = []
        for tok in untracked_proc.stdout.split(NUL_BYTES):
            if not tok:
                continue
            try:
                untracked.append(tok.decode(UTF8_ENCODING, errors="strict"))
            except UnicodeDecodeError as exc:
                raise VerifyError(f"untracked file path is not valid UTF-8: {exc}") from exc
        deleted_set = {rel for status, rel in status_entries if status.startswith("D")}
        all_set = {rel for _, rel in status_entries} | set(untracked)
        rel_files = sorted(_validate_rel_posix_syntax(p) for p in all_set)

    if not rel_files:
        empty_risk = risk_classifier.classify_changes([])
        return empty_risk, {}, set(), []

    base_blobs, base_oversize = _read_git_blobs(repo_root, base_oid, rel_files, scratch_dir)
    changes_by_path: dict[str, risk_classifier.FileChange] = {}
    changed_map: dict[str, str | None] = {}
    oversize_files: set[str] = set(base_oversize)
    present_candidates: list[_LocalCandidate] = []

    for rel in rel_files:
        before_bytes = base_blobs.get(rel)
        if rel in deleted_set:
            cur = repo_root
            for seg in rel.split("/"):
                cur = cur / seg
                try:
                    st = os.lstat(cur)
                except FileNotFoundError:
                    break
                except OSError as exc:
                    raise VerifyError(f"cannot inspect deleted path {rel}: {exc}") from exc
                if stat.S_ISLNK(st.st_mode):
                    raise VerifyError(f"refusing symbolic link path: {rel}")
            changes_by_path[rel] = risk_classifier.FileChange(
                path=rel,
                change_type=risk_classifier.CHANGE_DELETED,
                before=before_bytes,
                after=None,
                before_mode=GIT_REGULAR_MODE if before_bytes is not None else "",
                after_mode="",
                is_binary=_looks_binary(before_bytes),
                oversized=rel in base_oversize,
            )
            changed_map[rel] = None
            continue

        full = _check_no_symlink_components(repo_root, rel)
        try:
            st = os.lstat(full)
        except OSError as exc:
            raise VerifyError(f"cannot stat file {rel}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise VerifyError(f"refusing symbolic link path: {rel}")
        if not stat.S_ISREG(st.st_mode):
            raise VerifyError(f"refusing non-regular file path: {rel}")
        present_candidates.append(_LocalCandidate(rel=rel, full=full, size=st.st_size))

    # Prioritize manifests smallest-first under MAX_TOTAL_BYTES so large non-manifest files
    # cannot starve YAML parsing and downgrade MANIFEST_PARSE_ERROR.
    present_candidates.sort(
        key=lambda item: (0 if _is_manifest_path(item.rel) else 1, item.size, item.rel)
    )
    remaining = MAX_TOTAL_BYTES
    for item in present_candidates:
        rel = item.rel
        full = item.full
        before_bytes = base_blobs.get(rel)
        after_bytes, is_over, after_mode = _read_regular_file_bounded(
            full, min(MAX_FILE_BYTES, remaining)
        )
        if is_over:
            oversize_files.add(rel)
        elif after_bytes is not None:
            remaining -= len(after_bytes)

        is_bin = _looks_binary(before_bytes) or _looks_binary(after_bytes)
        if before_bytes is None and rel not in base_oversize:
            ctype = risk_classifier.CHANGE_ADDED
        else:
            ctype = risk_classifier.CHANGE_MODIFIED
        file_over = is_over or (rel in base_oversize)
        changes_by_path[rel] = risk_classifier.FileChange(
            path=rel,
            change_type=ctype,
            before=None if (file_over or is_bin) else before_bytes,
            after=None if (file_over or is_bin) else after_bytes,
            before_mode=GIT_REGULAR_MODE if (before_bytes is not None or rel in base_oversize) else "",
            after_mode=after_mode,
            is_binary=is_bin,
            oversized=file_over,
        )
        if is_over or after_bytes is None:
            changed_map[rel] = None
        else:
            changed_map[rel] = after_bytes.decode(UTF8_ENCODING, errors=DECODE_REPLACE)

    ordered_changes = [changes_by_path[rel] for rel in rel_files]
    risk_result = risk_classifier.classify_changes(ordered_changes)
    return risk_result, changed_map, oversize_files, rel_files


def _load_explicit_files_inputs(
    repo_root: Path,
    raw_files: Sequence[str],
) -> tuple[risk_classifier.ClassificationResult, dict[str, str | None], set[str], list[str]]:
    """Load explicit files without git history for offline verification."""
    rel_files = collect_explicit_files(repo_root, raw_files)
    if not rel_files:
        return risk_classifier.classify_changes([]), {}, set(), []

    candidates: list[_LocalCandidate] = []
    for rel in rel_files:
        full = _check_no_symlink_components(repo_root, rel)
        try:
            st = os.lstat(full)
        except OSError as exc:
            raise VerifyError(f"cannot stat file {rel}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise VerifyError(f"refusing symbolic link path: {rel}")
        if not stat.S_ISREG(st.st_mode):
            raise VerifyError(f"refusing non-regular file path: {rel}")
        candidates.append(_LocalCandidate(rel=rel, full=full, size=st.st_size))

    # Prioritize manifests smallest-first under MAX_TOTAL_BYTES so large non-manifest files
    # cannot starve YAML parsing.
    candidates.sort(
        key=lambda item: (0 if _is_manifest_path(item.rel) else 1, item.size, item.rel)
    )

    changes_by_path: dict[str, risk_classifier.FileChange] = {}
    changed_map: dict[str, str | None] = {}
    oversize_files: set[str] = set()
    remaining = MAX_TOTAL_BYTES

    for item in candidates:
        rel = item.rel
        full = item.full
        raw_bytes, is_over, mode = _read_regular_file_bounded(full, min(MAX_FILE_BYTES, remaining))
        if is_over:
            oversize_files.add(rel)
            changed_map[rel] = None
            changes_by_path[rel] = risk_classifier.FileChange(
                path=rel,
                change_type=risk_classifier.CHANGE_ADDED,
                before=None,
                after=None,
                after_mode=mode,
                oversized=True,
            )
            continue
        assert raw_bytes is not None
        remaining -= len(raw_bytes)
        is_bin = _looks_binary(raw_bytes)
        changes_by_path[rel] = risk_classifier.FileChange(
            path=rel,
            change_type=risk_classifier.CHANGE_ADDED,
            before=None,
            after=None if is_bin else raw_bytes,
            after_mode=mode,
            is_binary=is_bin,
            oversized=False,
        )
        changed_map[rel] = raw_bytes.decode(UTF8_ENCODING, errors=DECODE_REPLACE)

    ordered_changes = [changes_by_path[rel] for rel in rel_files]
    return risk_classifier.classify_changes(ordered_changes), changed_map, oversize_files, rel_files


def _clusters_from_paths(paths: Sequence[str]) -> list[str]:
    """Extract unique cluster names from ``clusters/<cluster>/...`` paths."""
    found: set[str] = set()
    for rel in paths:
        parts = rel.strip("/").split("/")
        if len(parts) >= CLUSTER_MIN_SEGMENTS and parts[0].lower() == CLUSTERS_DIR_SEGMENT and parts[1]:
            found.add(parts[1])
    return sorted(found)


def _build_post_merge_watch(
    *,
    mode: str,
    verdict: str,
    risk_dict: Mapping[str, Any],
    changed_files: Sequence[str],
    findings: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Construct ``KUBEAGENTS_POST_MERGE_CHECK`` registration metadata and trailer."""
    clusters = _clusters_from_paths(changed_files)
    raw_resources = risk_dict.get("resources") or []
    namespaces: set[str] = set()
    resource_labels: list[str] = []
    seen_res: set[str] = set()
    for item in raw_resources:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip()
        name = str(item.get("name") or "").strip()
        ns = str(item.get("namespace") or "").strip()
        group = str(item.get("group") or "").strip()
        if ns:
            namespaces.add(ns)
        if kind and name:
            gvk = f"{group}/{kind}" if group else kind
            label = f"{gvk}/{ns}/{name}" if ns else f"{gvk}/{name}"
            if label not in seen_res:
                seen_res.add(label)
                resource_labels.append(label)

    decision_ids = sorted(
        {str(f.get("id") or "").strip() for f in findings if str(f.get("id") or "").strip()}
    )
    trackable = bool(clusters) and bool(risk_dict.get("effective_changes"))
    switch_expr = f"{POST_MERGE_SWITCH_NAME}={mode}"
    payload = {
        "schema_version": POST_MERGE_SCHEMA_VERSION,
        "mode": mode,
        "post_merge_check_mode": mode,
        "switch": switch_expr,
        "verdict": verdict,
        "risk_level": str(risk_dict.get("risk_level") or risk_classifier.RISK_UNKNOWN),
        "risk_label": str(risk_dict.get("risk_label") or ""),
        "supported": bool(risk_dict.get("supported")),
        "effective_changes": bool(risk_dict.get("effective_changes")),
        "trackable": trackable,
        "clusters": clusters,
        "namespaces": sorted(namespaces),
        "resources": resource_labels,
        "changed_files": list(changed_files),
        "decision_ids": decision_ids,
    }
    encoded = json.dumps(payload, indent=JSON_INDENT, sort_keys=True).replace(
        HTML_COMMENT_CLOSE_RAW, HTML_COMMENT_CLOSE_ESCAPED
    )
    marker = f"{POST_MERGE_MARKER_OPEN}\n{encoded}\n{POST_MERGE_MARKER_CLOSE}"
    return {
        "enabled": True,
        "mode": mode,
        "post_merge_check_mode": mode,
        "switch": switch_expr,
        "trackable": trackable,
        "clusters": clusters,
        "namespaces": sorted(namespaces),
        "resources": resource_labels,
        "decision_ids": decision_ids,
        "marker": marker,
    }


def verify_repository(
    *,
    repo_root: str,
    base_ref: str = "",
    head_ref: str = DEFAULT_HEAD_REF,
    files: Sequence[str] | None = None,
    worktree: bool = False,
    knowledge_root: str = "",
    max_risk: str = "",
    post_merge_marker: bool = False,
    post_merge_mode: str = POST_MERGE_MODE_REPORT,
) -> dict[str, Any]:
    """Run deterministic Decision Memory + PR Risk verification and return structured report."""
    root = validate_repo_root(repo_root)
    if max_risk and max_risk not in MAX_RISK_CHOICES:
        raise VerifyError(f"invalid --max-risk {max_risk!r}; expected one of {MAX_RISK_CHOICES}")
    if post_merge_mode not in POST_MERGE_MODES:
        raise VerifyError(
            f"invalid --post-merge-mode {post_merge_mode!r}; expected one of {POST_MERGE_MODES}"
        )
    if not base_ref and not files:
        raise VerifyError("specify --base-ref <ref> or --files <path>... to select changes to verify")
    if worktree and not base_ref:
        raise VerifyError("--worktree requires --base-ref")

    explicit_knowledge_root: Path | None = None
    if knowledge_root:
        explicit_knowledge_root = validate_repo_root(knowledge_root)

    with tempfile.TemporaryDirectory(prefix=VERIFY_TEMP_DIR_PREFIX) as tmp:
        scratch_dir = Path(tmp)
        base_oid = ""
        head_oid = ""
        mode_name = "files"

        try:
            if base_ref:
                base_oid = _resolve_git_commit(root, base_ref, "base")
                if files is not None:
                    mode_name = "files-vs-base"
                    risk_result, changed_map, oversize_files, changed_files = _load_worktree_inputs(
                        root, base_oid, scratch_dir, explicit_files=files
                    )
                elif worktree:
                    mode_name = "worktree-vs-base"
                    risk_result, changed_map, oversize_files, changed_files = _load_worktree_inputs(
                        root, base_oid, scratch_dir, explicit_files=None
                    )
                else:
                    mode_name = "git-range"
                    head_oid = _resolve_git_commit(root, head_ref, "head")
                    risk_result, changed_map, oversize_files, changed_files = _load_git_range_inputs(
                        root, base_oid, head_oid, scratch_dir
                    )
            else:
                assert files is not None
                risk_result, changed_map, oversize_files, changed_files = _load_explicit_files_inputs(
                    root, files
                )

            empty_diff = not changed_files
            okf_error = ""
            has_knowledge = False
            dm_result: dict[str, Any] = {
                "status": "no_match",
                "verdict": "ok",
                "changed": [],
                "findings": [],
                "markdown": "",
                "has_knowledge": False,
            }

            if not empty_diff:
                k_root: Path | None = None
                if explicit_knowledge_root is not None:
                    staged_root = scratch_dir / STAGED_KNOWLEDGE_DIR_NAME
                    staged_root.mkdir(parents=True, exist_ok=True)
                    has_knowledge = _stage_local_knowledge(explicit_knowledge_root, staged_root)
                    k_root = staged_root if has_knowledge else None
                elif base_oid:
                    extracted_root = scratch_dir / BASE_KNOWLEDGE_DIR_NAME
                    extracted_root.mkdir(parents=True, exist_ok=True)
                    has_knowledge = _extract_base_knowledge(root, base_oid, extracted_root, scratch_dir)
                    k_root = extracted_root if has_knowledge else None
                else:
                    staged_root = scratch_dir / STAGED_KNOWLEDGE_DIR_NAME
                    staged_root.mkdir(parents=True, exist_ok=True)
                    has_knowledge = _stage_local_knowledge(root, staged_root)
                    k_root = staged_root if has_knowledge else None

                if k_root is not None:
                    try:
                        dm_result = okf_guard.check_changed_files(
                            k_root, changed_map, oversize_files=oversize_files
                        )
                        dm_result["has_knowledge"] = True
                    except ValueError as exc:
                        okf_error = str(exc)
                        dm_result = {
                            "status": "error",
                            "verdict": VERDICT_BLOCK,
                            "changed": sorted(changed_map),
                            "findings": [],
                            "markdown": "",
                            "has_knowledge": True,
                            "error": okf_error,
                        }
        except VerifyError:
            raise
        except (
            UnicodeDecodeError,
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            TimeoutError,
            tarfile.TarError,
            ValueError,
            OSError,
        ) as exc:
            raise VerifyError(f"verification failed: {exc}") from exc

        risk_dict = risk_result.to_dict()
        findings: list[dict[str, Any]] = list(dm_result.get("findings") or [])

        block_reasons: list[dict[str, Any]] = []
        warn_reasons: list[dict[str, Any]] = []

        if okf_error:
            block_reasons.append(
                {
                    "code": OKF_RECORD_INVALID_CODE,
                    "source": "decision_memory",
                    "message": f"invalid active OKF record in knowledge/: {okf_error}",
                }
            )

        for finding in findings:
            sev = str(finding.get("severity") or "")
            rec_id = str(finding.get("id") or "")
            title = str(finding.get("title") or "")
            guard_rule = str((finding.get("guard") or {}).get("rule") or "")
            detail_msg = f"{rec_id}: {title}"
            if guard_rule:
                detail_msg = f"{detail_msg} ({guard_rule})"
            if sev == VERDICT_BLOCK:
                block_reasons.append(
                    {
                        "code": DECISION_MEMORY_BLOCK_CODE,
                        "source": "decision_memory",
                        "record_id": rec_id,
                        "files": list(finding.get("files") or []),
                        "message": detail_msg,
                    }
                )
            elif sev == VERDICT_WARN:
                warn_reasons.append(
                    {
                        "code": DECISION_MEMORY_WARN_CODE,
                        "source": "decision_memory",
                        "record_id": rec_id,
                        "files": list(finding.get("files") or []),
                        "message": detail_msg,
                    }
                )

        if not empty_diff:
            parse_errors = int((risk_dict.get("stats") or {}).get("parse_errors") or 0)
            risk_reasons = list(risk_dict.get("reasons") or [])
            recorded_parse_block = False
            for reason in risk_reasons:
                code = str(reason.get("code") or "")
                if code == EMPTY_PR_DIFF_CODE:
                    continue
                if code in BLOCKING_INTEGRITY_CODES:
                    if code == MANIFEST_PARSE_ERROR_CODE:
                        recorded_parse_block = True
                    block_reasons.append(
                        {
                            "code": code,
                            "source": "risk_classifier",
                            "file": str(reason.get("file") or ""),
                            "message": str(reason.get("message") or code),
                        }
                    )
            if parse_errors > 0 and not recorded_parse_block:
                block_reasons.append(
                    {
                        "code": MANIFEST_PARSE_ERROR_CODE,
                        "source": "risk_classifier",
                        "message": f"failed to parse {parse_errors} manifest file(s)",
                    }
                )

            risk_level = str(risk_dict.get("risk_level") or risk_classifier.RISK_UNKNOWN)
            if max_risk:
                cur_rank = risk_classifier.CONCRETE_RISK_ORDER.get(risk_level)
                lim_rank = risk_classifier.CONCRETE_RISK_ORDER[max_risk]
                if cur_rank is None or cur_rank > lim_rank:
                    block_reasons.append(
                        {
                            "code": MAX_RISK_EXCEEDED_CODE,
                            "source": "risk_classifier",
                            "message": (
                                f"risk_level {risk_level!r} exceeds configured "
                                f"--max-risk ceiling {max_risk!r}"
                            ),
                        }
                    )
            if risk_level in WARN_RISK_LEVELS and not any(
                r.get("code") == MAX_RISK_EXCEEDED_CODE for r in block_reasons
            ):
                warn_reasons.append(
                    {
                        "code": f"RISK_{risk_level.upper()}",
                        "source": "risk_classifier",
                        "message": (
                            f"deterministic risk classification is {risk_level} "
                            f"(blast_radius={risk_dict.get('blast_radius')}, "
                            f"disruptiveness={risk_dict.get('disruptiveness')}, "
                            f"revertability={risk_dict.get('revertability')})"
                        ),
                    }
                )

        if block_reasons:
            verdict = VERDICT_BLOCK
        elif warn_reasons:
            verdict = VERDICT_WARN
        else:
            verdict = VERDICT_PASS

        blocked_count = len(block_reasons)
        warn_count = len(warn_reasons)
        info_count = sum(1 for f in findings if str(f.get("severity") or "") == "info")

        if empty_diff:
            summary = "PASS: no changed files to verify."
        else:
            summary = (
                f"{VERDICT_BADGES[verdict]}: risk={risk_dict['risk_level']} "
                f"(blast={risk_dict['blast_radius']}, "
                f"disruptiveness={risk_dict['disruptiveness']}, "
                f"revertability={risk_dict['revertability']}), "
                f"blocked={blocked_count}, warnings={warn_count}, files={len(changed_files)}"
            )

        report: dict[str, Any] = {
            "schema_version": VERIFY_SCHEMA_VERSION,
            "verdict": verdict,
            "summary": summary,
            "mode": mode_name,
            "repo_root": str(root),
            "base_ref": base_ref or None,
            "base_sha": base_oid or None,
            "head_ref": head_ref if (base_ref and not worktree and files is None) else None,
            "head_sha": head_oid or None,
            "empty_diff": empty_diff,
            "changed_files": changed_files,
            "counts": {
                "blocked": blocked_count,
                "warnings": warn_count,
                "info": info_count,
                "files": len(changed_files),
            },
            "block_reasons": block_reasons,
            "warn_reasons": warn_reasons,
            "decision_memory": {
                "has_knowledge": has_knowledge,
                "status": dm_result.get("status", "no_match"),
                "verdict": dm_result.get("verdict", "ok"),
                "error": okf_error or None,
                "findings": findings,
            },
            "risk": risk_dict,
        }
        if post_merge_marker:
            report["post_merge_watch"] = _build_post_merge_watch(
                mode=post_merge_mode,
                verdict=verdict,
                risk_dict=risk_dict,
                changed_files=changed_files,
                findings=findings,
            )
        return report


def exit_code_for(verdict: str, fail_on: str) -> int:
    """Compute CLI exit code from ``verdict`` and ``--fail-on`` policy."""
    if fail_on == FAIL_ON_NEVER:
        return EXIT_OK
    if fail_on == FAIL_ON_WARN:
        return EXIT_VERIFICATION_FAILED if verdict in (VERDICT_BLOCK, VERDICT_WARN) else EXIT_OK
    return EXIT_VERIFICATION_FAILED if verdict == VERDICT_BLOCK else EXIT_OK


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


def render_markdown(report: Mapping[str, Any], *, github_summary: bool = False) -> str:
    """Render a verification report as actionable Markdown or GitHub Step Summary."""
    verdict = str(report.get("verdict") or VERDICT_BLOCK)
    badge = VERDICT_BADGES.get(verdict, verdict.upper())
    risk = report.get("risk") or {}
    counts = report.get("counts") or {}
    dm = report.get("decision_memory") or {}
    findings = dm.get("findings") or []
    block_reasons = report.get("block_reasons") or []
    warn_reasons = report.get("warn_reasons") or []
    changed_files = report.get("changed_files") or []

    heading_prefix = "##" if github_summary else "#"
    lines: list[str] = [f"{heading_prefix} kube-agents Pre-Merge Verification: {badge}", ""]

    if report.get("empty_diff"):
        lines.append("No changed files detected in the selected range.")
    else:
        lines.extend(
            [
                "| Check | Result |",
                "| --- | --- |",
                f"| Verdict | **{badge}** |",
                f"| Risk Level | `{risk.get('risk_level', risk_classifier.RISK_UNKNOWN)}` (`{risk.get('risk_label', '')}`) |",
                f"| Blast Radius | `{risk.get('blast_radius', risk_classifier.BLAST_UNKNOWN)}` |",
                f"| Disruptiveness | `{risk.get('disruptiveness', risk_classifier.DISRUPT_UNKNOWN)}` |",
                f"| Revertability | `{risk.get('revertability', risk_classifier.REVERT_UNKNOWN)}` |",
                f"| Changed Files | {counts.get('files', len(changed_files))} |",
                f"| Blocking Findings | {counts.get('blocked', len(block_reasons))} |",
                f"| Warnings | {counts.get('warnings', len(warn_reasons))} |",
                "",
            ]
        )

    if block_reasons:
        lines.extend(["### Blocking Issues", ""])
        for item in block_reasons:
            code = _defang_markdown(str(item.get("code") or ""))
            msg = _defang_markdown(str(item.get("message") or ""))
            rec_id = str(item.get("record_id") or "")
            file_str = str(item.get("file") or "")
            loc = f" (`{_defang_markdown(file_str)}`)" if file_str else ""
            prefix = f"**{_defang_markdown(rec_id)}** " if rec_id else ""
            lines.append(f"- `{code}` {prefix}{msg}{loc}")
        lines.append("")

    if warn_reasons:
        lines.extend(["### Warnings", ""])
        for item in warn_reasons:
            code = _defang_markdown(str(item.get("code") or ""))
            msg = _defang_markdown(str(item.get("message") or ""))
            lines.append(f"- `{code}` {msg}")
        lines.append("")

    if dm.get("error"):
        lines.extend(
            [
                "### Decision Memory Error",
                "",
                f"Active OKF record validation failed (fail-closed): `{_defang_markdown(str(dm['error']))}`",
                "",
            ]
        )
    elif findings:
        lines.extend(["### Decision Memory Findings", ""])
        for finding in findings:
            rec_id = _defang_markdown(str(finding.get("id") or ""))
            rec_type = _defang_markdown(str(finding.get("type") or ""))
            status = _defang_markdown(str(finding.get("status") or ""))
            title = _defang_markdown(str(finding.get("title") or ""))
            f_verdict = str(finding.get("verdict") or "related")
            v_label = OKF_VERDICT_LABELS.get(f_verdict, f_verdict.upper())
            severity = _defang_markdown(str(finding.get("severity") or "info"))
            evidence_parts: list[str] = []
            if finding.get("breaking_pr"):
                evidence_parts.append(f"breaking PR: {_defang_markdown(str(finding['breaking_pr']))}")
            if finding.get("incident"):
                evidence_parts.append(f"incident: {_defang_markdown(str(finding['incident']))}")
            if finding.get("pull_request"):
                evidence_parts.append(f"learned in: {_defang_markdown(str(finding['pull_request']))}")
            ev_suffix = f" ({', '.join(evidence_parts)})" if evidence_parts else ""
            lines.append(
                f"- [{v_label} / {severity}] **{rec_id}** ({rec_type}, status={status}): {title}{ev_suffix}"
            )
            guard = finding.get("guard") or {}
            if guard.get("rule"):
                lines.append(f"  - Guard: {_defang_markdown(str(guard['rule']))}")
            for gr in finding.get("guard_results") or []:
                if not gr.get("ok"):
                    gfile = _defang_markdown(str(gr.get("file") or ""))
                    if gr.get("deleted"):
                        detail = "file deleted"
                    elif gr.get("oversize"):
                        detail = "file exceeded size limit"
                    else:
                        detail = f"actual value `{_defang_markdown(str(gr.get('actual')))}`"
                    lines.append(f"  - Violation in `{gfile}`: {detail}")
        lines.append("")
    elif not report.get("empty_diff"):
        lines.extend(
            [
                "### Decision Memory Findings",
                "",
                "No recorded OKF decision or lesson governs the changed files.",
                "",
            ]
        )

    risk_reasons = [
        r for r in (risk.get("reasons") or []) if str(r.get("code") or "") != EMPTY_PR_DIFF_CODE
    ]
    if risk_reasons:
        lines.extend(["### Risk Classification Details", ""])
        for reason in risk_reasons[:MAX_MARKDOWN_REASONS]:
            sev = _defang_markdown(str(reason.get("severity") or ""))
            code = _defang_markdown(str(reason.get("code") or ""))
            msg = _defang_markdown(str(reason.get("message") or ""))
            loc_parts: list[str] = []
            if reason.get("file"):
                loc_parts.append(_defang_markdown(str(reason["file"])))
            res = reason.get("resource")
            if isinstance(res, dict):
                kind = str(res.get("kind") or "")
                ns = str(res.get("namespace") or "")
                name = str(res.get("name") or "")
                target = f"{ns}/{name}" if ns else name
                if kind or target:
                    loc_parts.append(_defang_markdown(f"{kind} {target}".strip()))
            if reason.get("field_path"):
                loc_parts.append(_defang_markdown(f"field={reason['field_path']}"))
            loc = f" ({'; '.join(loc_parts)})" if loc_parts else ""
            lines.append(f"- [{sev}] `{code}`{loc}: {msg}")
        if len(risk_reasons) > MAX_MARKDOWN_REASONS:
            lines.append(f"- ... and {len(risk_reasons) - MAX_MARKDOWN_REASONS} more reason(s)")
        lines.append("")

    if changed_files:
        shown = changed_files[:MAX_MARKDOWN_FILES_SHOWN]
        lines.extend(["### Verified Files", ""])
        for rel in shown:
            lines.append(f"- `{_defang_markdown(str(rel))}`")
        if len(changed_files) > MAX_MARKDOWN_FILES_SHOWN:
            lines.append(f"- ... and {len(changed_files) - MAX_MARKDOWN_FILES_SHOWN} more file(s)")
        lines.append("")

    pm = report.get("post_merge_watch")
    if isinstance(pm, Mapping) and pm.get("enabled"):
        switch_expr = _defang_markdown(str(pm.get("switch") or ""))
        clusters = pm.get("clusters") or []
        cluster_note = (
            f"clusters: {', '.join(f'`{_defang_markdown(str(c))}`' for c in clusters)}"
            if clusters
            else "no `clusters/<cluster>/` paths detected"
        )
        lines.extend(
            [
                "### Pre-Merge Verification Metadata Trailer",
                "",
                f"Structured verification metadata emitted for `{switch_expr}` ({cluster_note}). "
                "The trailer records verdict, risk, affected targets, and `post_merge_check_mode` for "
                "external or future post-merge watchers without granting CI cluster write permissions. "
                "Automatic in-cluster `post_merge_records` enrollment currently applies only to "
                "broker-authored `submit-suggestion` pull requests.",
                "",
                str(pm.get("marker") or ""),
                "",
            ]
        )

    return "\n".join(lines).rstrip() + "\n"


def render_output(report: Mapping[str, Any], fmt: str) -> str:
    """Format ``report`` according to ``fmt``."""
    if fmt == FORMAT_JSON:
        return json.dumps(report, indent=JSON_INDENT, sort_keys=True) + "\n"
    if fmt == FORMAT_GITHUB_SUMMARY:
        return render_markdown(report, github_summary=True)
    return render_markdown(report, github_summary=False)


# --------------------------------------------------------------------------- #
# Standalone zero-cluster MCP stdio server
# --------------------------------------------------------------------------- #


def _truncate_utf8(text: str, max_bytes: int, suffix: str) -> str:
    """Truncate ``text`` cleanly on a UTF-8 boundary so encoded size stays within ``max_bytes``."""
    encoded = text.encode(UTF8_ENCODING)
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = suffix.encode(UTF8_ENCODING)
    keep = max(0, max_bytes - len(suffix_bytes))
    prefix = encoded[:keep].decode(UTF8_ENCODING, errors="ignore")
    return prefix + suffix


def _rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": MCP_JSONRPC_VERSION, "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": MCP_JSONRPC_VERSION,
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _handle_mcp_verify_call(arguments: Any) -> dict[str, Any]:
    """Execute one ``verify_pr`` MCP tool call."""
    if not isinstance(arguments, dict):
        return {
            "content": [{"type": "text", "text": "Error: verify_pr arguments must be a JSON object"}],
            "isError": True,
        }
    repo_root = arguments.get("repo_root")
    if not isinstance(repo_root, str) or not repo_root.strip():
        return {
            "content": [{"type": "text", "text": "Error: repo_root is required and must be a non-empty string"}],
            "isError": True,
        }
    base_ref = arguments.get("base_ref") or ""
    head_ref = arguments.get("head_ref") or DEFAULT_HEAD_REF
    worktree = arguments.get("worktree", False)
    files = arguments.get("files")
    knowledge_root = arguments.get("knowledge_root") or ""
    max_risk = arguments.get("max_risk") or ""
    post_merge_marker = arguments.get("post_merge_marker", False)
    post_merge_mode = arguments.get("post_merge_mode") or POST_MERGE_MODE_REPORT
    fmt = arguments.get("format") or FORMAT_MARKDOWN

    if not isinstance(base_ref, str) or not isinstance(head_ref, str):
        return {
            "content": [{"type": "text", "text": "Error: base_ref and head_ref must be strings"}],
            "isError": True,
        }
    if not isinstance(worktree, bool) or not isinstance(post_merge_marker, bool):
        return {
            "content": [{"type": "text", "text": "Error: worktree and post_merge_marker must be booleans"}],
            "isError": True,
        }
    if files is not None and (
        not isinstance(files, list) or not all(isinstance(item, str) for item in files)
    ):
        return {
            "content": [{"type": "text", "text": "Error: files must be an array of strings"}],
            "isError": True,
        }
    if not isinstance(knowledge_root, str) or not isinstance(max_risk, str) or not isinstance(post_merge_mode, str):
        return {
            "content": [{"type": "text", "text": "Error: knowledge_root, max_risk, and post_merge_mode must be strings"}],
            "isError": True,
        }
    if fmt not in FORMAT_CHOICES:
        return {
            "content": [
                {"type": "text", "text": f"Error: invalid format {fmt!r}; expected one of {FORMAT_CHOICES}"}
            ],
            "isError": True,
        }

    try:
        report = verify_repository(
            repo_root=repo_root,
            base_ref=base_ref,
            head_ref=head_ref,
            files=files,
            worktree=worktree,
            knowledge_root=knowledge_root,
            max_risk=max_risk,
            post_merge_marker=post_merge_marker,
            post_merge_mode=post_merge_mode,
        )
    except VerifyError as exc:
        return {
            "content": [{"type": "text", "text": f"Error in verify_pr: {exc}"}],
            "isError": True,
        }

    rendered = _truncate_utf8(
        render_output(report, fmt), MCP_MAX_OUTPUT_BYTES, MCP_TRUNCATED_SUFFIX
    )
    return {
        "content": [{"type": "text", "text": rendered}],
        "isError": False,
    }


def handle_mcp_request(raw_line: str) -> dict[str, Any] | None:
    """Process one newline-delimited JSON-RPC 2.0 MCP frame."""
    try:
        req = json.loads(raw_line)
    except json.JSONDecodeError:
        return _rpc_error(None, MCP_ERR_PARSE, "invalid JSON-RPC frame")
    if not isinstance(req, dict):
        return _rpc_error(None, MCP_ERR_INVALID_REQUEST, "JSON-RPC frame must be an object")

    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params")

    if "id" not in req or req_id is None:
        if isinstance(method, str) and method.startswith(MCP_NOTIFICATIONS_PREFIX):
            return None
        if not isinstance(method, str) or not method:
            return _rpc_error(None, MCP_ERR_INVALID_REQUEST, "missing method")
        return None

    if not isinstance(method, str) or not method:
        return _rpc_error(req_id, MCP_ERR_INVALID_REQUEST, "missing method")

    if method == MCP_METHOD_INITIALIZE:
        proto = MCP_DEFAULT_PROTOCOL_VERSION
        if isinstance(params, dict) and isinstance(params.get("protocolVersion"), str):
            requested = params["protocolVersion"]
            if requested in MCP_SUPPORTED_PROTOCOL_VERSIONS:
                proto = requested
            else:
                proto = MCP_SUPPORTED_PROTOCOL_VERSIONS[0]
        return _rpc_result(
            req_id,
            {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": MCP_SERVER_NAME,
                    "version": MCP_SERVER_VERSION,
                },
            },
        )

    if method == MCP_METHOD_PING:
        return _rpc_result(req_id, {})

    if method == MCP_METHOD_TOOLS_LIST:
        return _rpc_result(req_id, {"tools": [VERIFY_PR_TOOL_DEFINITION]})

    if method == MCP_METHOD_TOOLS_CALL:
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _rpc_error(req_id, MCP_ERR_INVALID_PARAMS, "tools/call requires tool name")
        name = params["name"]
        if name != MCP_TOOL_VERIFY_PR:
            return _rpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": f"Unknown tool {name!r}"}],
                    "isError": True,
                },
            )
        return _rpc_result(req_id, _handle_mcp_verify_call(params.get("arguments") or {}))

    return _rpc_error(req_id, MCP_ERR_METHOD_NOT_FOUND, f"unknown method {method!r}")


def serve_mcp_stdio(stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """Serve newline-delimited JSON-RPC 2.0 MCP over stdio until EOF with bounded framing."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    while True:
        try:
            chunk = in_stream.readline(MCP_MAX_LINE_BYTES + 1)
        except UnicodeDecodeError:
            resp = _rpc_error(None, MCP_ERR_PARSE, "invalid UTF-8 on MCP stdin")
            out_stream.write(json.dumps(resp, separators=(",", ":")) + "\n")
            out_stream.flush()
            break
        if not chunk:
            break
        oversized = len(chunk) > MCP_MAX_LINE_BYTES and not chunk.endswith("\n")
        if not oversized and len(chunk.encode(UTF8_ENCODING, errors=DECODE_REPLACE)) > MCP_MAX_LINE_BYTES:
            oversized = True
        if oversized:
            if not chunk.endswith("\n"):
                while True:
                    try:
                        discard = in_stream.readline(MCP_DRAIN_CHUNK_CHARS)
                    except UnicodeDecodeError:
                        break
                    if not discard or discard.endswith("\n"):
                        break
            resp = _rpc_error(
                None,
                MCP_ERR_INVALID_REQUEST,
                f"JSON-RPC frame exceeds {MCP_MAX_LINE_BYTES} byte limit",
            )
            out_stream.write(json.dumps(resp, separators=(",", ":")) + "\n")
            out_stream.flush()
            continue
        line = chunk.strip()
        if not line:
            continue
        resp = handle_mcp_request(line)
        if resp is not None:
            out_stream.write(json.dumps(resp, separators=(",", ":")) + "\n")
            out_stream.flush()
    return EXIT_OK


# --------------------------------------------------------------------------- #
# CLI entrypoint
# --------------------------------------------------------------------------- #


class _VerifyArgumentParser(argparse.ArgumentParser):
    """ArgumentParser exiting 2 on usage errors so exit 1 stays reserved for verdicts."""

    def error(self, message: str) -> Any:
        self.exit(EXIT_USAGE_OR_ERROR, f"error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = _VerifyArgumentParser(
        prog="kube-agents-verify",
        description=(
            "Deterministic pre-merge verification door: evaluates OKF Decision Memory "
            "guards and 4-axis PR risk classification with zero cluster permissions."
        ),
    )
    parser.add_argument(
        "--mcp",
        action="store_true",
        help="Run as a zero-cluster MCP stdio server exposing the verify_pr tool.",
    )
    parser.add_argument(
        "--repo-root",
        default=DEFAULT_REPO_ROOT,
        help="Target GitOps repository root (default: current directory).",
    )
    parser.add_argument(
        "--base-ref",
        default="",
        help="Git base revision to diff against (e.g. main or PR base SHA).",
    )
    parser.add_argument(
        "--head-ref",
        default=DEFAULT_HEAD_REF,
        help="Git head revision to verify when using --base-ref (default: HEAD).",
    )
    parser.add_argument(
        "--worktree",
        action="store_true",
        help="With --base-ref, verify uncommitted working-tree changes instead of HEAD.",
    )
    parser.add_argument(
        "--files",
        nargs="+",
        default=None,
        help="Explicit repository-relative manifest files or directories to verify.",
    )
    parser.add_argument(
        "--knowledge-root",
        default="",
        help="Optional directory containing OKF knowledge/ records (default: base-ref or repo-root).",
    )
    parser.add_argument(
        "--format",
        choices=FORMAT_CHOICES,
        default=FORMAT_JSON,
        help="Output format written to stdout (default: json).",
    )
    parser.add_argument(
        "--fail-on",
        choices=FAIL_ON_CHOICES,
        default=FAIL_ON_BLOCK,
        help="Exit non-zero on block (default), warn (block or warn), or never.",
    )
    parser.add_argument(
        "--max-risk",
        choices=MAX_RISK_CHOICES,
        default="",
        help="Optional deterministic risk ceiling; exceeding it (or unknown) blocks.",
    )
    parser.add_argument(
        "--post-merge-marker",
        action="store_true",
        help=(
            "Emit a structured <!-- kube-agents:verify-pr ... --> pre-merge "
            "verification metadata trailer (recording post_merge_check_mode for "
            "external or future post-merge watchers)."
        ),
    )
    parser.add_argument(
        "--post-merge-mode",
        choices=POST_MERGE_MODES,
        default=POST_MERGE_MODE_REPORT,
        help="Value for post_merge_check_mode recorded in the verification trailer (default: report).",
    )
    parser.add_argument(
        "--output-file",
        default="",
        help="Optional file path to write the rendered JSON report.",
    )
    parser.add_argument(
        "--summary-file",
        default="",
        help="Optional file path to append the GitHub Step Summary Markdown.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (EXIT_USAGE_OR_ERROR if code else EXIT_OK)

    if args.mcp:
        return serve_mcp_stdio()

    try:
        report = verify_repository(
            repo_root=args.repo_root,
            base_ref=args.base_ref,
            head_ref=args.head_ref,
            files=args.files,
            worktree=bool(args.worktree),
            knowledge_root=args.knowledge_root,
            max_risk=args.max_risk,
            post_merge_marker=bool(args.post_merge_marker),
            post_merge_mode=args.post_merge_mode,
        )
    except VerifyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE_OR_ERROR

    rendered = render_output(report, args.format)
    sys.stdout.write(rendered)

    try:
        if args.output_file:
            out_path = Path(args.output_file)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(report, indent=JSON_INDENT, sort_keys=True) + "\n", encoding=UTF8_ENCODING
            )

        if args.summary_file:
            summary_path = Path(args.summary_file)
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            summary_md = render_markdown(report, github_summary=True)
            with summary_path.open("a", encoding=UTF8_ENCODING) as handle:
                handle.write(summary_md)
    except OSError as exc:
        print(f"error: failed to write report output: {exc}", file=sys.stderr)
        return EXIT_USAGE_OR_ERROR

    return exit_code_for(str(report["verdict"]), args.fail_on)


if __name__ == "__main__":
    raise SystemExit(main())
