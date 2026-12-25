"""Detect what blocks an unattended merge before the autonomy dial offers Auto-merge.

Checks two things for a repository's target branch:
1. Branch protection, active rulesets, and the repository's auto-merge setting
   (via the credential broker's read-only `branch-protection` verb): required
   approvals, CODEOWNERS review, whether auto-merge is enabled, and bypass
   actors. Where the App lacks permission to read protection or rulesets
   (403/404) or the forge does not support the check, this module says so
   plainly rather than guessing.
2. Whether any workflow or CI configuration in the cloned repository tree
   references either the `kube-agents:auto-merge` label or the
   `kube-agents/auto-merge` commit status context (`.github/workflows/*.yml`,
   `.github/workflows/*.yaml`, `.gitlab-ci.yml`, `.gitlab/**/*.yml`,
   `.gitlab/**/*.yaml`).
   The same files are read for a use of the forge's own auto-merge: with a
   merge workflow and no such use, a disabled auto-merge setting is a note
   rather than a blocker.

Stdlib + `automation_rules` only: staged into the shell sandbox alongside
`automerge_switch.py`.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import automation_rules

SETUP_DOC_URL = "https://kubeagents.dev/reference/automation-rules/"
STATUS_CLEAR = "clear"
STATUS_BLOCKED = "blocked"
STATUS_UNREADABLE = "unreadable"

PROTECTION_VERB = "branch-protection"
PROTECTION_UNREADABLE = "unreadable"

AUTOMERGE_STATUS_CONTEXT = "kube-agents/auto-merge"
WORKFLOW_MARKERS = (automation_rules.AUTOMERGE_LABEL, AUTOMERGE_STATUS_CONTEXT)
# What a workflow that merges through the forge's own auto-merge writes: `gh pr merge --auto` (the
# whole flag, not `--auto-approve` or `--autostash`), the GraphQL mutation, or an action named after
# it. Such a workflow needs the repository setting.
FORGE_AUTOMERGE_PATTERN = re.compile(
    r"(?<![\w-])--auto(?![\w-])|enablePullRequestAutoMerge|enable-pull-request-automerge"
)

GITHUB_WORKFLOWS_DIR = ".github/workflows"
GITLAB_CI_FILE = ".gitlab-ci.yml"
GITLAB_CI_DIR = ".gitlab"
YAML_SUFFIXES = frozenset({".yml", ".yaml"})
COMMENT_PREFIX = "#"
DOUBLE_QUOTE = '"'
SINGLE_QUOTE = "'"
BACKSLASH = "\\"
QUOTE_START_PREDECESSORS = frozenset({" ", "\t", ":", "[", "{", ",", "=", "(", "-"})
MAX_WORKFLOW_FILE_BYTES = 256 * 1024
MAX_WORKFLOW_FILES = 100

BLOCKED_PREFIX = "Won't merge on its own: "
UNREADABLE_PREFIX = "Could not verify unattended merge: "
PR_NOTE_PREFIX = "**Unattended merge check:** "
PR_NOTE_ALSO = " (Also: {also}.)"
PR_NOTE_SETUP_LINK = " See [{label}]({url})."
REASON_SEPARATOR = "; "
SETUP_LINK_LABEL = "automation rules setup"
MISSING_ADMIN_ACCESS_HINT = "missing admin read access"
AUTOMERGE_SETTING_BLOCKER = "auto-merge disabled"
AUTOMERGE_SETTING_NOTE = (
    "the forge's auto-merge setting is off (a workflow that merges through the API does not need it;"
    " one that uses the forge's own auto-merge does)"
)


class BlockerReport(NamedTuple):
    """Outcome of checking whether a repository can merge labelled PRs unattended."""

    status: str
    blockers: tuple[str, ...]
    warnings: tuple[str, ...]
    summary: str
    pr_note: str


def _is_contained_non_symlink(tree: Path, tree_root: Path, candidate: Path) -> bool:
    """Whether `candidate` has no symlink component below `tree` and resolves inside `tree_root`."""
    try:
        rel = candidate.relative_to(tree)
    except ValueError:
        return False
    cur = tree
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return False
    try:
        return candidate.resolve().is_relative_to(tree_root)
    except OSError:
        return False


def _iter_ci_files(tree: Path) -> list[Path]:
    """Return regular, non-symlink CI/workflow YAML paths under `tree`, bounded by `MAX_WORKFLOW_FILES`."""
    try:
        tree_root = tree.resolve()
    except OSError:
        return []
    candidates: list[Path] = []
    workflows_dir = tree / GITHUB_WORKFLOWS_DIR
    if _is_contained_non_symlink(tree, tree_root, workflows_dir) and workflows_dir.is_dir():
        try:
            entries = sorted(workflows_dir.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if len(candidates) >= MAX_WORKFLOW_FILES:
                return candidates
            if not _is_contained_non_symlink(tree, tree_root, entry) or not entry.is_file():
                continue
            if entry.suffix.lower() in YAML_SUFFIXES:
                candidates.append(entry)

    gitlab_root = tree / GITLAB_CI_FILE
    if (
        len(candidates) < MAX_WORKFLOW_FILES
        and _is_contained_non_symlink(tree, tree_root, gitlab_root)
        and gitlab_root.is_file()
    ):
        candidates.append(gitlab_root)

    gitlab_dir = tree / GITLAB_CI_DIR
    if (
        len(candidates) < MAX_WORKFLOW_FILES
        and _is_contained_non_symlink(tree, tree_root, gitlab_dir)
        and gitlab_dir.is_dir()
    ):
        try:
            entries = sorted(gitlab_dir.rglob("*"))
        except OSError:
            entries = []
        for entry in entries:
            if len(candidates) >= MAX_WORKFLOW_FILES:
                return candidates
            if not _is_contained_non_symlink(tree, tree_root, entry) or not entry.is_file():
                continue
            if entry.suffix.lower() in YAML_SUFFIXES:
                candidates.append(entry)
    return candidates


def _strip_inline_comment(line: str) -> str:
    """Return `line` up to the first YAML `#` comment outside single- or double-quoted strings.

    In YAML, an unquoted `#` begins a comment only at column 0 or when preceded
    by whitespace, and quotes only open a quoted scalar at a token boundary
    (not on mid-word apostrophes such as ``Don't``).
    """
    quote = ""
    i = 0
    length = len(line)
    while i < length:
        ch = line[i]
        if quote:
            if quote == DOUBLE_QUOTE and ch == BACKSLASH and i + 1 < length:
                i += 2
                continue
            if quote == SINGLE_QUOTE and ch == SINGLE_QUOTE and i + 1 < length and line[i + 1] == SINGLE_QUOTE:
                i += 2
                continue
            if ch == quote:
                quote = ""
        else:
            if ch in (DOUBLE_QUOTE, SINGLE_QUOTE) and (i == 0 or line[i - 1] in QUOTE_START_PREDECESSORS):
                quote = ch
            elif ch == COMMENT_PREFIX and (i == 0 or line[i - 1].isspace()):
                return line[:i]
        i += 1
    return line


def _line_matches_marker(line: str, markers: tuple[str, ...]) -> bool:
    """Whether `line` contains any marker outside a full-line or unquoted inline `#` comment."""
    code = _strip_inline_comment(line).strip()
    if not code:
        return False
    return any(marker in code for marker in markers)


def _ci_file_lines(tree: Path) -> Iterator[list[str]]:
    """The lines of each readable workflow or CI file in `tree` no larger than `MAX_WORKFLOW_FILE_BYTES`."""
    for path in _iter_ci_files(tree):
        try:
            if path.stat().st_size > MAX_WORKFLOW_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        yield text.splitlines()


def has_merge_workflow(
    tree: Path,
    markers: tuple[str, ...] = WORKFLOW_MARKERS,
) -> bool:
    """Whether any workflow or CI file in `tree` references `markers` outside comments."""
    return any(
        _line_matches_marker(line, markers) for lines in _ci_file_lines(tree) for line in lines
    )


def uses_forge_automerge(tree: Path) -> bool:
    """Whether any workflow or CI file in `tree` shows a use of the forge's own auto-merge outside comments."""
    return any(
        FORGE_AUTOMERGE_PATTERN.search(_strip_inline_comment(line))
        for lines in _ci_file_lines(tree)
        for line in lines
    )


def _positive_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def inspect_protection(
    branch: str,
    forge: Callable[[str, dict], dict],
) -> tuple[list[str], list[str]]:
    """Query `branch-protection` on `forge` and return `(blockers, warnings)`.

    Never raises: a forge that does not support `branch-protection`, returns
    an error, or returns a malformed response produces an unreadable warning
    rather than guessing that the branch is clear.
    """
    blockers: list[str] = []
    warnings: list[str] = []
    try:
        answer = forge(PROTECTION_VERB, {"branch": branch})
    except Exception:  # noqa: BLE001 — unreadable protection must be reported, never guessed
        return [], [f"branch protection unreadable on {branch}"]

    if not isinstance(answer, dict) or not isinstance(answer.get("protection"), dict):
        return [], [f"branch protection unreadable on {branch}"]

    prot = answer["protection"]
    approvals = _positive_int(prot.get("requiredApprovals"))
    codeowners = bool(prot.get("requireCodeOwners"))
    bypass = bool(prot.get("hasBypassActors"))

    if approvals > 0 or codeowners:
        if approvals > 0 and codeowners:
            noun = "approval" if approvals == 1 else "approvals"
            msg = f"{branch} needs {approvals} {noun} from CODEOWNERS"
        elif approvals > 0:
            noun = "approval" if approvals == 1 else "approvals"
            msg = f"{branch} needs {approvals} {noun}"
        else:
            msg = f"{branch} requires CODEOWNERS review"
        if bypass:
            msg += " (bypass configured)"
        blockers.append(msg)

    if answer.get("allowAutoMerge") is False:
        blockers.append(AUTOMERGE_SETTING_BLOCKER)

    prot_unreadable = prot.get("status") == PROTECTION_UNREADABLE
    rulesets_unreadable = prot.get("rulesetsStatus") == PROTECTION_UNREADABLE
    if prot_unreadable and rulesets_unreadable:
        warnings.append(
            f"branch protection or rulesets unreadable on {branch} ({MISSING_ADMIN_ACCESS_HINT})"
        )
    elif prot_unreadable:
        warnings.append(
            f"branch protection unreadable on {branch} ({MISSING_ADMIN_ACCESS_HINT})"
        )
    elif rulesets_unreadable:
        warnings.append(
            f"branch rulesets unreadable on {branch} ({MISSING_ADMIN_ACCESS_HINT})"
        )

    return blockers, warnings


def _pr_note(lead: str, also: Sequence[str]) -> str:
    """The rules pull request's note: `lead`, then `also` in brackets when there is any, then the setup link."""
    note = f"{PR_NOTE_PREFIX}{lead}."
    if also:
        note += PR_NOTE_ALSO.format(also=REASON_SEPARATOR.join(also))
    return note + PR_NOTE_SETUP_LINK.format(label=SETUP_LINK_LABEL, url=SETUP_DOC_URL)


def check(
    tree: Path,
    branch: str,
    forge: Callable[[str, dict], dict],
) -> BlockerReport:
    """Check branch protection, rulesets, and merge workflow presence for `branch` in `tree`."""
    blockers, warnings = inspect_protection(branch, forge)
    # A workflow that merges through the forge's API does not need the setting: with a merge workflow
    # and no use of the forge's own auto-merge in any CI file, the setting is a note, not a blocker.
    notes: list[str] = []
    if not has_merge_workflow(tree):
        blockers.append(f"no workflow for {automation_rules.AUTOMERGE_LABEL}")
    elif AUTOMERGE_SETTING_BLOCKER in blockers and not uses_forge_automerge(tree):
        blockers.remove(AUTOMERGE_SETTING_BLOCKER)
        notes.append(AUTOMERGE_SETTING_NOTE)
    reported = tuple(warnings + notes)

    if blockers:
        summary = BLOCKED_PREFIX + REASON_SEPARATOR.join(blockers)
        return BlockerReport(STATUS_BLOCKED, tuple(blockers), reported, summary, _pr_note(summary, reported))

    if warnings:
        summary = UNREADABLE_PREFIX + REASON_SEPARATOR.join(warnings)
        return BlockerReport(STATUS_UNREADABLE, (), reported, summary, _pr_note(summary, notes))

    if notes:
        return BlockerReport(STATUS_CLEAR, (), reported, "", _pr_note(REASON_SEPARATOR.join(notes), ()))

    return BlockerReport(STATUS_CLEAR, (), (), "", "")
