"""Pre-merge/post-merge task evaluation and Markdown formatting for self-update PRs.

Pure evaluation and formatting logic (no network or VCS calls). Shared between
``self_update_worker.py`` and unit tests.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import credential_shapes
import release_broker
import repo_ref

ACTION_BUMP = "bump"
ACTION_BOOTSTRAP = "bootstrap"

RECONCILER_ARGOCD = "argocd"
RECONCILER_FLUX = "flux"
RECONCILER_CONFIGSYNC = "configsync"
RECONCILER_TERRAFORM = "terraform"

DEFAULT_AGENT_NAME = "platform-agent"
DEFAULT_CREDENTIALS_NAME = "platform-agent-secrets"
SHELL_KEYS_NAME_SUFFIX = "-shell-authorized-keys"
DEFAULT_SHELL_KEYS_NAME = f"{DEFAULT_AGENT_NAME}{SHELL_KEYS_NAME_SUFFIX}"
DEFAULT_MINTER_APP_CRED_NAME = "github-app-credentials"
ARGOCD_NAMESPACE = "argocd"
CLUSTERS_DIR_BASENAME = "clusters"
FLUX_NAMESPACE = "flux-system"
DEFAULT_HOST_LABEL = "host"
DEFAULT_SLUG = "default"
MAX_SLUG_CHARS = 40

PR_MARKER_TEMPLATE = "<!-- kube-agents:self-update:{slug} -->"
PR_MARKER_PREFIX = "<!-- kube-agents:self-update:"
PRE_MERGE_START = "<!-- kube-agents:pre-merge-tasks-start -->"
PRE_MERGE_END = "<!-- kube-agents:pre-merge-tasks-end -->"
POST_MERGE_START = "<!-- kube-agents:post-merge-tasks-start -->"
POST_MERGE_END = "<!-- kube-agents:post-merge-tasks-end -->"
POST_MERGE_COMMENT_MARKER_TEMPLATE = "<!-- kube-agents:self-update-post-merge:{slug}:{version}:{state} -->"

TASK_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[([ xX])\]\s+.*?<!--\s*task:([a-z0-9-]+)(?::([^>\s]+))?\s*-->")
UNCHECKED_BOX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[\s*\](?:\s|$)", re.MULTILINE)
FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
LEADING_DOT_SLASH_RE = re.compile(r"^(?:\./)+")
HCL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
HCL_LINE_COMMENT_RE = re.compile(r"(?:^|\s)(?:#|//).*$", re.MULTILINE)

TERRAFORM_SUFFIXES = (".tf", ".tfvars", ".tfvars.json")
SKIP_SCAN_DIRS = frozenset({".git", ".github", "node_modules", ".terraform", ".venv", "__pycache__"})
TF_HELM_RELEASE_BLOCK_RE = re.compile(r'\bresource\s+"helm_release"\s+"kube_agents"\s*\{')
TF_MODULE_BLOCK_RE = re.compile(r'\bmodule\s+"[^"]+"\s*\{')
TF_SOURCE_ATTR_RE = re.compile(r'\bsource\s*=\s*"([^"]+)"')
TF_HELM_MODULE_SOURCE_RE = re.compile(
    r"github\.com[:/]gke-labs/kube-agents(?:\.git)?(?://terraform(?:/examples/full-install)?)?(?:\?|$)"
)
TF_COUNT_INSTALL_HELM_RE = re.compile(r"\bcount\s*=\s*var\.install_helm_releases\s*\?")
TF_INSTALL_HELM_FALSE_RE = re.compile(r"\binstall_helm_releases\s*=\s*false\b")
TF_INSTALL_HELM_TRUE_RE = re.compile(r"\binstall_helm_releases\s*=\s*true\b")
TF_VAR_INSTALL_HELM_BLOCK_RE = re.compile(r'\bvariable\s+"install_helm_releases"\s*\{([^}]*)\}', re.DOTALL)
TF_DEFAULT_FALSE_RE = re.compile(r"\bdefault\s*=\s*false\b")
TF_DEFAULT_TRUE_RE = re.compile(r"\bdefault\s*=\s*true\b")
HOSTNAME_RE = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+(?::\d+)?"
)
MAX_SCAN_FILE_BYTES = 256 * 1024
MAX_SCAN_FILES = 2000

PR_BODY_MAX_CHARS = 60000
MAX_FEATURES_IN_BODY = 20
MAX_FIXES_IN_BODY = 12
MAX_BREAKING_IN_BODY = 20
MAX_RELEASES_TABLE_ROWS = 30
MAX_EVIDENCE_ITEMS = 4
PUBLISHED_DATE_LEN = 10

BAD_WAITING_REASONS = frozenset(
    {
        "CrashLoopBackOff",
        "ImagePullBackOff",
        "ErrImagePull",
        "CreateContainerConfigError",
        "CreateContainerError",
        "InvalidImageName",
        "RunContainerError",
    }
)
IN_CLUSTER_SERVERS = frozenset(
    {"", "https://kubernetes.default.svc", "https://kubernetes.default.svc.cluster.local", "in-cluster"}
)
IN_CLUSTER_NAMES = frozenset({"", "in-cluster"})


@dataclass(frozen=True)
class TaskCheck:
    """One verifiable pre-merge or post-merge task line rendered in the PR body."""

    task_id: str
    checked: bool
    auto_verified: bool
    text: str
    evidence: str = ""
    scope: str = ""


def cluster_slug(name: str) -> str:
    slug = SLUG_NON_ALNUM_RE.sub("-", (name or DEFAULT_SLUG).strip().lower()).strip("-")
    slug = slug[:MAX_SLUG_CHARS].rstrip("-")
    return slug or DEFAULT_SLUG


def pr_marker_for(cluster_name: str) -> str:
    return PR_MARKER_TEMPLATE.format(slug=cluster_slug(cluster_name))


def canonical_repo_key(value: Any, *, default_host: str = repo_ref.GITHUB_CANONICAL_HOST) -> str:
    """Host- and subgroup-preserving lowercase repo key using :mod:`repo_ref`.

    Matches ``gitops_workspace`` conventions: URLs, scp remotes, and known-host
    shorthands keep their parsed host (normalizing ``GITHUB_HOSTS`` to
    ``github.com``); schemeless ``host/group/project`` (3+ segments starting
    with a dotted hostname) splits off the host; bare two-segment ``owner/repo``
    attaches ``default_host`` (``github.com`` by default) while rejecting bare
    ``github.com``-spelling owners such as ``www.github.com/o``.
    """
    parsed = repo_ref.try_parse(value)
    if parsed is None or len(parsed.segments) < repo_ref.GITHUB_PATH_DEPTH:
        return ""
    if parsed.host:
        host = repo_ref.GITHUB_CANONICAL_HOST if parsed.is_github else parsed.host
        return f"{host}/{parsed.path}".lower()
    if len(parsed.segments) > repo_ref.GITHUB_PATH_DEPTH and HOSTNAME_RE.fullmatch(parsed.segments[0]):
        host = parsed.segments[0]
        if host.lower() in repo_ref.GITHUB_HOSTS:
            host = repo_ref.GITHUB_CANONICAL_HOST
        return f"{host}/{'/'.join(parsed.segments[1:])}".lower()
    if len(parsed.segments) == repo_ref.GITHUB_PATH_DEPTH and parsed.segments[0].lower() in repo_ref.GITHUB_HOSTS:
        return ""
    fallback = (default_host or repo_ref.GITHUB_CANONICAL_HOST).strip().lower()
    return f"{fallback}/{parsed.path}".lower()


def normalize_rel_dir(raw: str) -> str:
    """Strip leading ``./`` prefixes and outer slashes without stripping dotfile dots."""
    cleaned = LEADING_DOT_SLASH_RE.sub("", (raw or "").strip()).strip("/")
    return "" if cleaned == "." else cleaned


def destination_matches_host(server: str, name: str, cluster_name: str) -> bool:
    srv = (server or "").strip().lower()
    nm = (name or "").strip().lower()
    cname = (cluster_name or "").strip().lower()
    if srv in IN_CLUSTER_SERVERS and (not nm or nm in IN_CLUSTER_NAMES or (cname and nm == cname)):
        return True
    return False


def parse_iso_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def pod_is_ready(pod: Mapping[str, Any]) -> bool:
    status = pod.get("status")
    if not isinstance(status, Mapping):
        return False
    for cond in status.get("conditions") or []:
        if isinstance(cond, Mapping) and cond.get("type") == "Ready" and cond.get("status") == "True":
            return True
    return False


def _strip_html_markers(text: str) -> str:
    return release_broker.sanitize_untrusted_line(str(text or ""))


def _aggregate_releases(releases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    breaking: list[str] = []
    affected: list[str] = []
    known_issues: list[str] = []
    features: list[str] = []
    fixes: list[str] = []
    breaking_total = 0
    affected_total = 0
    known_issues_total = 0
    features_total = 0
    fixes_total = 0
    other_total = 0
    total_changes = 0
    for rel in releases:
        tag = _strip_html_markers(str(rel.get("tag") or ""))
        for item in rel.get("breaking") or []:
            breaking.append(f"`{tag}`: {_strip_html_markers(item)}")
        for item in rel.get("affected_security") or []:
            affected.append(f"`{tag}`: {_strip_html_markers(item)}")
        for item in rel.get("known_issues") or []:
            known_issues.append(f"`{tag}`: {_strip_html_markers(item)}")
        for item in rel.get("features") or []:
            features.append(f"`{tag}`: {_strip_html_markers(item)}")
        for item in rel.get("fixes") or []:
            fixes.append(f"`{tag}`: {_strip_html_markers(item)}")
        breaking_total += int(rel.get("breaking_total") or 0)
        affected_total += int(rel.get("affected_security_total") or 0)
        known_issues_total += int(rel.get("known_issues_total") or 0)
        features_total += int(rel.get("features_total") or 0)
        fixes_total += int(rel.get("fixes_total") or 0)
        other_total += int(rel.get("other_count") or 0)
        total_changes += int(rel.get("total_changes") or 0)
    return {
        "breaking": breaking[:MAX_BREAKING_IN_BODY],
        "breaking_total": breaking_total,
        "affected": affected[:MAX_BREAKING_IN_BODY],
        "affected_total": affected_total,
        "known_issues": known_issues[:MAX_BREAKING_IN_BODY],
        "known_issues_total": known_issues_total,
        "features": list(reversed(features))[:MAX_FEATURES_IN_BODY],
        "features_total": features_total,
        "fixes": list(reversed(fixes))[:MAX_FIXES_IN_BODY],
        "fixes_total": fixes_total,
        "other_total": other_total,
        "total_changes": total_changes,
    }


def extract_marked_block(body: str, start: str, end: str) -> str:
    """Return the single balanced ``start..end`` slice, or ``""`` if missing or duplicated."""
    if not body or body.count(start) != 1 or body.count(end) != 1:
        return ""
    s_idx = body.index(start)
    e_idx = body.index(end)
    if e_idx < s_idx + len(start):
        return ""
    return body[s_idx : e_idx + len(end)]


def splice_marked_block(body: str, start: str, end: str, replacement: str) -> str:
    existing = extract_marked_block(body, start, end)
    if not existing:
        return body
    return body.replace(existing, replacement, 1)


def parse_checked_tasks(body: str) -> dict[str, str]:
    """Return ``{task_id: scope}`` for checked lines strictly inside the pre-merge block."""
    checked: dict[str, str] = {}
    block = extract_marked_block(body, PRE_MERGE_START, PRE_MERGE_END)
    if not block:
        return checked
    inner = block[len(PRE_MERGE_START) : -len(PRE_MERGE_END)]
    fence = ""
    in_comment = False
    for line in inner.splitlines():
        fence_match = FENCE_RE.match(line)
        if fence_match is not None and not in_comment:
            run, info = fence_match.group(1), fence_match.group(2)
            if not fence:
                if not (run[0] == "`" and "`" in info):
                    fence = run
            elif run[0] == fence[0] and len(run) >= len(fence) and not info.strip():
                fence = ""
            continue
        if fence:
            continue
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        stripped = line.lstrip()
        if stripped.startswith("<!--"):
            if "-->" not in stripped:
                in_comment = True
            continue
        match = TASK_LINE_RE.match(line)
        if match is not None and match.group(1).lower() == "x":
            checked[match.group(2)] = str(match.group(3) or "")
    return checked


def count_unchecked_pre_merge_tasks(body: str) -> int:
    """Count unchecked checkbox lines inside the single pre-merge task marker block."""
    block = extract_marked_block(body, PRE_MERGE_START, PRE_MERGE_END)
    if not block:
        return 0
    inner = block[len(PRE_MERGE_START) : -len(PRE_MERGE_END)]
    return len(UNCHECKED_BOX_RE.findall(inner))


def render_task_block(start: str, end: str, tasks: Sequence[TaskCheck]) -> str:
    rows = [start]
    for task in tasks:
        box = "x" if task.checked else " "
        tag = f"<!-- task:{task.task_id}:{task.scope} -->" if task.scope else f"<!-- task:{task.task_id} -->"
        detail = f" ({task.evidence})" if task.evidence else ""
        rows.append(f"- [{box}] {task.text}{detail} {tag}")
    rows.append(end)
    return "\n".join(rows)


def tasks_to_dicts(tasks: Sequence[TaskCheck]) -> list[dict[str, Any]]:
    return [
        {
            "id": t.task_id,
            "checked": t.checked,
            "auto_verified": t.auto_verified,
            "text": t.text,
            "evidence": t.evidence,
        }
        for t in tasks
    ]


def _strip_hcl_comments(text: str) -> str:
    without_blocks = HCL_BLOCK_COMMENT_RE.sub("", text)
    return HCL_LINE_COMMENT_RE.sub("", without_blocks)


def _iter_hcl_block_bodies(text: str, header_re: re.Pattern[str]) -> list[str]:
    """Return the brace-balanced body of each HCL block matching ``header_re`` (ending at ``{``)."""
    bodies: list[str] = []
    n = len(text)
    for match in header_re.finditer(text):
        idx = match.end()
        depth = 1
        in_string = False
        escaped = False
        while idx < n and depth > 0:
            ch = text[idx]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            idx += 1
        if depth == 0:
            bodies.append(text[match.end() : idx - 1])
    return bodies


def scan_repo_terraform_helm(repo_root: Path | None) -> tuple[list[str], list[str]]:
    """Return ``(active_files, disabled_files)`` referencing kube-agents Helm in Terraform.

    Inspects individual ``module`` and ``resource "helm_release" "kube_agents"``
    blocks (ignoring reusable non-Helm submodules under ``terraform/modules/``
    and honoring ``count = var.install_helm_releases ? ...`` on vendored roots),
    evaluating ``install_helm_releases`` per directory across sibling ``.tfvars``,
    ``.tfvars.json``, and ``variable`` defaults. Strips HCL comments before
    matching. Any Helm-installing block without an effective ``false`` counts as
    active.
    """
    if repo_root is None or not repo_root.is_dir():
        return [], []
    active: list[str] = []
    disabled: list[str] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_SCAN_DIRS)
        # Per-file list of block states: (explicit_false, explicit_true, obeys_dir_var).
        file_blocks: list[tuple[str, list[tuple[bool, bool, bool]]]] = []
        var_default_false = False
        var_default_true = False
        tfvars_false = False
        tfvars_true = False
        for fname in sorted(filenames):
            if not fname.endswith(TERRAFORM_SUFFIXES):
                continue
            scanned += 1
            if scanned > MAX_SCAN_FILES:
                break
            fpath = Path(dirpath) / fname
            try:
                if fpath.is_symlink() or fpath.stat().st_size > MAX_SCAN_FILE_BYTES:
                    continue
                raw_text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if fname.endswith(".tfvars.json"):
                try:
                    parsed_vars = json.loads(raw_text)
                except ValueError:
                    continue
                if isinstance(parsed_vars, Mapping):
                    val = parsed_vars.get("install_helm_releases")
                    if val is False:
                        tfvars_false = True
                    elif val is True:
                        tfvars_true = True
                continue
            text = _strip_hcl_comments(raw_text)
            if fname.endswith(".tfvars"):
                if TF_INSTALL_HELM_FALSE_RE.search(text):
                    tfvars_false = True
                if TF_INSTALL_HELM_TRUE_RE.search(text):
                    tfvars_true = True
                continue
            for block_match in TF_VAR_INSTALL_HELM_BLOCK_RE.finditer(text):
                body = block_match.group(1)
                if TF_DEFAULT_FALSE_RE.search(body):
                    var_default_false = True
                if TF_DEFAULT_TRUE_RE.search(body):
                    var_default_true = True
            blocks: list[tuple[bool, bool, bool]] = []
            for body in _iter_hcl_block_bodies(text, TF_HELM_RELEASE_BLOCK_RE):
                obeys_var = TF_COUNT_INSTALL_HELM_RE.search(body) is not None
                blocks.append((False, False, obeys_var))
            for body in _iter_hcl_block_bodies(text, TF_MODULE_BLOCK_RE):
                src_match = TF_SOURCE_ATTR_RE.search(body)
                if src_match is None or TF_HELM_MODULE_SOURCE_RE.search(src_match.group(1)) is None:
                    continue
                blocks.append(
                    (
                        TF_INSTALL_HELM_FALSE_RE.search(body) is not None,
                        TF_INSTALL_HELM_TRUE_RE.search(body) is not None,
                        True,
                    )
                )
            if blocks:
                file_blocks.append((fpath.relative_to(repo_root).as_posix(), blocks))
        dir_sets_false = (tfvars_false and not tfvars_true) or (
            not tfvars_true and var_default_false and not var_default_true
        )
        for rel, blocks in file_blocks:
            all_disabled = all(
                (has_false or (obeys_var and dir_sets_false)) and not has_true
                for has_false, has_true, obeys_var in blocks
            )
            if all_disabled:
                disabled.append(rel)
            else:
                active.append(rel)
        if scanned > MAX_SCAN_FILES:
            return active, disabled
    return active, disabled


def matching_parent_reconciler(snap: Any, repo_name: str, rel_path: str) -> str:
    rkey = canonical_repo_key(repo_name)
    parent_dir = normalize_rel_dir(Path(rel_path).parent.as_posix())
    if snap.has_argocd and rkey:
        for app in snap.argocd_apps:
            src = (app.get("spec") or {}).get("source") or {}
            dest = (app.get("spec") or {}).get("destination") or {}
            if not isinstance(src, Mapping) or not isinstance(dest, Mapping):
                continue
            if canonical_repo_key(src.get("repoURL")) != rkey:
                continue
            if str(dest.get("namespace") or "") != ARGOCD_NAMESPACE:
                continue
            if not destination_matches_host(str(dest.get("server") or ""), str(dest.get("name") or ""), snap.cluster_name):
                continue
            raw_path = str(src.get("path") or "").strip()
            if not raw_path:
                continue
            src_path = normalize_rel_dir(raw_path)
            if src_path.startswith("/") or "\\" in src_path or ".." in src_path.split("/"):
                continue
            if src_path and src_path.rsplit("/", 1)[-1].lower() == CLUSTERS_DIR_BASENAME:
                continue
            if src_path == "" or parent_dir == src_path or parent_dir.startswith(src_path + "/"):
                meta = app.get("metadata") or {}
                return f"{ARGOCD_NAMESPACE}/{meta.get('name') or 'unknown'}"
    if snap.has_flux and rkey:
        git_by_ref = {
            ((g.get("metadata") or {}).get("namespace", ""), (g.get("metadata") or {}).get("name", "")): g
            for g in snap.flux_git_repos
        }
        for kust in snap.flux_kustomizations:
            spec = kust.get("spec") or {}
            sref = spec.get("sourceRef") or {}
            if not isinstance(spec, Mapping) or not isinstance(sref, Mapping) or spec.get("kubeConfig"):
                continue
            if sref.get("kind") != "GitRepository":
                continue
            meta = kust.get("metadata") or {}
            gns = str(sref.get("namespace") or meta.get("namespace") or "")
            grepo = git_by_ref.get((gns, str(sref.get("name") or "")))
            if not grepo or canonical_repo_key((grepo.get("spec") or {}).get("url")) != rkey:
                continue
            raw_path = str(spec.get("path") or "").strip()
            if not raw_path:
                continue
            kpath = normalize_rel_dir(raw_path)
            if kpath == "" or parent_dir == kpath or parent_dir.startswith(kpath + "/"):
                return f"{meta.get('namespace') or FLUX_NAMESPACE}/{meta.get('name') or 'unknown'}"
    return ""


def evaluate_pre_merge_tasks(
    *,
    action: str,
    snap: Any,
    current_version: str,
    target_version: str,
    rel_path: str,
    reconciler: str,
    repo_name: str,
    repo_root: Path | None,
    desired_text: str,
    release_data: Mapping[str, Any],
    synced_automatically: bool,
    previous_checked: Mapping[str, str] | None = None,
    desired_values: Mapping[str, Any] | None = None,
    minter_cross_project: bool = False,
) -> list[TaskCheck]:
    """Evaluate pre-merge tasks, preserving reviewer checkmarks where still valid."""
    prev = previous_checked or {}
    releases = list(release_data.get("releases") or [])
    range_complete = bool(release_data.get("range_complete", True))
    agg = _aggregate_releases(releases)
    tasks: list[TaskCheck] = []

    if action == ACTION_BOOTSTRAP:
        creds_name = str(getattr(snap, "credentials_ref_name", "") or "").strip() or DEFAULT_CREDENTIALS_NAME
        shell_keys_name = f"{snap.agent_name or DEFAULT_AGENT_NAME}{SHELL_KEYS_NAME_SUFFIX}"
        required_refs = [creds_name, shell_keys_name]
        if snap.minter_present:
            required_refs.append(DEFAULT_MINTER_APP_CRED_NAME)
        present_parts: list[str] = []
        missing_refs: list[str] = []
        for rname in required_refs:
            pods = snap.mounted_ref_pods.get(rname) or []
            if pods:
                present_parts.append(f"`{rname}` in `{pods[0]}`")
            else:
                missing_refs.append(f"`{rname}`")
        ref_list_text = ", ".join(f"`{r}`" for r in required_refs)
        if not missing_refs:
            tasks.append(
                TaskCheck(
                    task_id="credentials-present",
                    checked=True,
                    auto_verified=True,
                    text=f"Confirm required Kubernetes credentials exist in `{snap.namespace}`: {ref_list_text}",
                    evidence=f"auto-verified via Ready pod required refs: {', '.join(present_parts)}; values were not read",
                )
            )
        elif "credentials-present" in prev:
            tasks.append(
                TaskCheck(
                    task_id="credentials-present",
                    checked=True,
                    auto_verified=False,
                    text=f"Confirm required Kubernetes credentials exist in `{snap.namespace}`: {ref_list_text}",
                    evidence="marked complete by reviewer",
                )
            )
        else:
            tasks.append(
                TaskCheck(
                    task_id="credentials-present",
                    checked=False,
                    auto_verified=False,
                    text=f"Confirm required Kubernetes credentials exist in `{snap.namespace}`: {ref_list_text}",
                    evidence=(
                        f"could not verify {', '.join(missing_refs)} via Ready pod required refs "
                        "(agent RBAC cannot read Secrets); confirm in cluster and check off"
                    ),
                )
            )

        shape_clean = bool(desired_text) and credential_shapes.find_credential_shape(desired_text) is None
        if reconciler == RECONCILER_TERRAFORM:
            no_cred_ok = shape_clean
            no_cred_ev = "auto-verified: credential-shape scan clean" if no_cred_ok else "verify no credentials appear in manifest"
        else:
            vals = desired_values or {}
            pa_creds = ((vals.get("platformAgent") or {}).get("credentials") or {}) if isinstance(vals, Mapping) else {}
            lit_mk = ((vals.get("litellm") or {}).get("masterKey") or {}) if isinstance(vals, Mapping) else {}
            has_create_false = pa_creds.get("create") is False
            has_gen_false = lit_mk.get("generate") is False
            no_cred_ok = shape_clean and has_create_false and has_gen_false
            no_cred_ev = (
                "auto-verified: credential-shape scan clean, `create: false`, `masterKey.generate: false`"
                if no_cred_ok
                else "failed static credential-free check; inspect manifest before merging"
            )
        tasks.append(
            TaskCheck(
                task_id="no-credentials-committed",
                checked=no_cred_ok,
                auto_verified=no_cred_ok,
                text="No credentials were read or committed into Git",
                evidence=no_cred_ev,
            )
        )

        if reconciler == RECONCILER_ARGOCD:
            prune_off = "prune: false" in desired_text and "prune: true" not in desired_text
            tasks.append(
                TaskCheck(
                    task_id="prune-disabled-on-adopt",
                    checked=prune_off,
                    auto_verified=prune_off,
                    text="Keep `syncPolicy.automated.prune: false` during initial Helm adoption",
                    evidence=(
                        "auto-verified: avoids pruning pre-existing `app.kubernetes.io/instance=kube-agents` Secrets"
                        if prune_off
                        else "set `prune: false` or confirm annotation tracking before adopting"
                    ),
                )
            )

        if snap.shell_sandbox_runtime_detected and reconciler != RECONCILER_TERRAFORM:
            rc_val = snap.shell_sandbox_runtime_class
            rc_label = f"`{rc_val}`" if rc_val else '`""` (default node runtime)'
            vals = desired_values or {}
            rendered_rc = (
                ((((vals.get("platformAgent") or {}).get("harness") or {}).get("experimental") or {}).get("shellSandbox") or {}).get("runtimeClassName")
                if isinstance(vals, Mapping)
                else None
            )
            rc_ok = rendered_rc == rc_val
            tasks.append(
                TaskCheck(
                    task_id="runtime-class-preserved",
                    checked=rc_ok,
                    auto_verified=rc_ok,
                    text=f"Preserve `shellSandbox.runtimeClassName` ({rc_label}) so shell pods match the cluster's node runtime",
                    evidence="auto-verified against live shell StatefulSet" if rc_ok else "verify runtimeClassName matches cluster",
                )
            )

        # Agent RBAC cannot read Helm release Secrets, so reviewers must verify
        # chart sections that cannot be reconstructed strictly from live objects.
        vals_ack = "verify-uninspectable-values" in prev
        extra_note = (
            " Also verify cross-project `githubMinter` GSA annotation." if minter_cross_project else ""
        )
        tasks.append(
            TaskCheck(
                task_id="verify-uninspectable-values",
                checked=vals_ack,
                auto_verified=False,
                text=(
                    "Diff generated Helm values against `helm get values kube-agents` for sections "
                    "not observable without Helm release Secrets (`litellm.*`, `profiles.*`, `plugins.*`, "
                    "`global.*`, `telemetry.*`, `admissionPolicy.*`, `webConsole.*`)"
                ),
                evidence=(
                    "marked complete by reviewer"
                    if vals_ack
                    else f"agent RBAC cannot read Helm release Secrets; confirm and check off before merging.{extra_note}"
                ),
            )
        )

        if reconciler != RECONCILER_TERRAFORM:
            active_tf, disabled_tf = scan_repo_terraform_helm(repo_root)
            tf_text = (
                "Hand off Terraform Helm ownership safely: run `terraform state rm` on "
                "`kube-agents` and `cert-manager` Helm releases FIRST, then set `install_helm_releases = false` "
                "(setting `install_helm_releases = false` before `state rm` uninstalls them on the next apply)"
            )
            if active_tf:
                listed = ", ".join(f"`{p}`" for p in active_tf[:MAX_EVIDENCE_ITEMS])
                tasks.append(
                    TaskCheck(
                        task_id="terraform-ownership",
                        checked=False,
                        auto_verified=False,
                        text=tf_text,
                        evidence=f"found active Terraform Helm ownership in {listed}; update before merging",
                    )
                )
            elif disabled_tf:
                listed = ", ".join(f"`{p}`" for p in disabled_tf[:MAX_EVIDENCE_ITEMS])
                tasks.append(
                    TaskCheck(
                        task_id="terraform-ownership",
                        checked=True,
                        auto_verified=True,
                        text=tf_text,
                        evidence=f"auto-verified `install_helm_releases = false` in {listed}",
                    )
                )
            elif "terraform-ownership" in prev:
                tasks.append(
                    TaskCheck(
                        task_id="terraform-ownership",
                        checked=True,
                        auto_verified=False,
                        text=tf_text,
                        evidence="marked complete by reviewer",
                    )
                )
            else:
                repo_label = f"`{repo_name}`" if repo_name else "this repository"
                tasks.append(
                    TaskCheck(
                        task_id="terraform-ownership",
                        checked=False,
                        auto_verified=False,
                        text=tf_text,
                        evidence=(
                            f"not found in {repo_label}; external `install.sh` Terraform state is not read "
                            "(holds credentials) - confirm and check off if installed via `install.sh`"
                        ),
                    )
                )

            parent = matching_parent_reconciler(snap, repo_name, rel_path) if synced_automatically else ""
            if synced_automatically:
                ev = f"auto-verified: watched by `{parent}`" if parent else "auto-verified: matched existing reconciler path"
                tasks.append(
                    TaskCheck(
                        task_id="reconciler-watches-path",
                        checked=True,
                        auto_verified=True,
                        text=f"Confirm `{reconciler}` reconciles `{rel_path}` automatically after merge",
                        evidence=ev,
                    )
                )
            elif "reconciler-watches-path" in prev:
                tasks.append(
                    TaskCheck(
                        task_id="reconciler-watches-path",
                        checked=True,
                        auto_verified=False,
                        text=f"Register or apply `{rel_path}` with `{reconciler}`",
                        evidence="marked complete by reviewer",
                    )
                )
            else:
                tasks.append(
                    TaskCheck(
                        task_id="reconciler-watches-path",
                        checked=False,
                        auto_verified=False,
                        text=f"Register or apply `{rel_path}` with `{reconciler}` (no existing reconciler matched this path)",
                        evidence="apply out of band or add to an app-of-apps, then check off",
                    )
                )

    target_obj = release_data.get("target") if isinstance(release_data.get("target"), Mapping) else {}
    target_known_issues = int(target_obj.get("known_issues_total") or 0)
    flagged_tags = sorted(
        str(r.get("tag") or "")
        for r in releases
        if int(r.get("breaking_total") or 0) > 0 or int(r.get("affected_security_total") or 0) > 0
    )
    if target_known_issues > 0 and target_version and f"ki:{target_version}" not in flagged_tags:
        flagged_tags.append(f"ki:{target_version}")
    is_clean_notes = range_complete and agg["breaking_total"] == 0 and agg["affected_total"] == 0 and target_known_issues == 0
    range_key = f"{current_version}..{target_version}"
    if is_clean_notes:
        scope = f"range:{range_key}"
        summary_text = (
            f"0 breaking changes, 0 affected OpenVEX CVEs, and 0 target known issues flagged in release notes "
            f"across `{current_version}` -> `{target_version}`; upgrade-table rows for existing installs are not "
            "read automatically"
        )
    else:
        scope = f"{range_key}:" + ",".join(t for t in flagged_tags if t) if range_complete else f"partial:{range_key}"
        reasons: list[str] = []
        if agg["breaking_total"]:
            reasons.append(f"{agg['breaking_total']} breaking change(s)")
        if agg["affected_total"]:
            reasons.append(f"{agg['affected_total']} affected OpenVEX CVE(s)")
        if target_known_issues:
            reasons.append(f"{target_known_issues} known issue(s) on `{target_version}`")
        if not range_complete:
            reasons.append("partial release history")
        summary_text = ", ".join(reasons) or "unverified range"
    guide_text = (
        "Review the pinned upgrade guide and release notes for breaking changes, non-`!` upgrade-table rows, "
        "affected CVEs, or known issues before merging"
    )
    if prev.get("upgrade-guide-reviewed") == scope and scope:
        tasks.append(
            TaskCheck(
                task_id="upgrade-guide-reviewed",
                checked=True,
                auto_verified=False,
                text=guide_text,
                evidence=(
                    f"marked complete by reviewer for `{current_version}` -> `{target_version}`"
                    if is_clean_notes
                    else f"marked complete by reviewer for {summary_text}"
                ),
                scope=scope,
            )
        )
    else:
        reopened = " (re-opened after target release or flagged entries changed)" if "upgrade-guide-reviewed" in prev else ""
        tasks.append(
            TaskCheck(
                task_id="upgrade-guide-reviewed",
                checked=False,
                auto_verified=False,
                text=guide_text,
                evidence=f"{summary_text}{reopened}; check off after reviewing",
                scope=scope,
            )
        )

    inst_t = release_broker.parse_semver(current_version)
    targ_t = release_broker.parse_semver(target_version)
    if inst_t is not None and targ_t is not None and inst_t < release_broker.NATS_HOP_MIN_VERSION <= targ_t:
        ack = "nats-bus-hop" in prev
        tasks.append(
            TaskCheck(
                task_id="nats-bus-hop",
                checked=ack,
                auto_verified=False,
                text=(
                    f"Acknowledge the A2A NATS server step-up in `{release_broker.NATS_HOP_VERSION_STR}` "
                    "(2.11.17 -> 2.12.15 -> 2.14.10); "
                    f"rollback floor is `{release_broker.NATS_HOP_ROLLBACK_FLOOR}` once completed"
                ),
                evidence=(
                    "marked complete by reviewer"
                    if ack
                    else (
                        f"crossing {release_broker.NATS_HOP_VERSION_STR}; installs on NATS 2.10.x need one step "
                        "to 2.11.17 before the operator hops 2.11.17 -> 2.12.15 -> 2.14.10"
                    )
                ),
            )
        )

    return tasks


def _revision_matches_or_newer(raw_rev: str, target_version: str) -> bool:
    rev = (raw_rev or "").strip()
    if not rev:
        return False
    targ_t = release_broker.parse_semver(target_version)
    rev_t = release_broker.parse_semver(rev)
    if rev_t is not None and targ_t is not None:
        return rev_t >= targ_t
    # Flux OCI artifact revisions look like `0.61.0@sha256:...` or `latest@sha256:...`.
    head_token = rev.split("@", 1)[0].strip()
    head_t = release_broker.parse_semver(head_token)
    if head_t is not None and targ_t is not None:
        return head_t >= targ_t
    return bool(re.search(rf"(?<![A-Za-z0-9._-]){re.escape(target_version)}(?![A-Za-z0-9._-])", rev))


def find_kube_agents_reconciler(snap: Any, reconciler: str) -> tuple[str, dict[str, Any] | None, int | None]:
    """Locate the host cluster's reconciler CR for ``kube-agents`` (including mirrors)."""
    if reconciler == RECONCILER_ARGOCD or (not reconciler and snap.has_argocd):
        for app in snap.argocd_apps:
            spec = app.get("spec") or {}
            dest = spec.get("destination") if isinstance(spec.get("destination"), Mapping) else {}
            if not destination_matches_host(str(dest.get("server") or ""), str(dest.get("name") or ""), snap.cluster_name):
                continue
            src = spec.get("source")
            if isinstance(src, Mapping) and str(src.get("chart") or "") == release_broker.CHART_NAME:
                meta = app.get("metadata") or {}
                return f"Application/{meta.get('name') or release_broker.CHART_NAME}", app, None
            sources = spec.get("sources")
            if isinstance(sources, list):
                for idx, entry in enumerate(sources):
                    if isinstance(entry, Mapping) and str(entry.get("chart") or "") == release_broker.CHART_NAME:
                        meta = app.get("metadata") or {}
                        return f"Application/{meta.get('name') or release_broker.CHART_NAME}", app, idx
    if reconciler == RECONCILER_FLUX or (not reconciler and snap.has_flux):
        for oci in snap.flux_oci_repos:
            spec = oci.get("spec") or {}
            url = str(spec.get("url") or "").strip().rstrip("/").lower()
            if url.endswith(f"/{release_broker.CHART_NAME}"):
                meta = oci.get("metadata") or {}
                return f"OCIRepository/{meta.get('name') or release_broker.CHART_NAME}", oci, None
        for hr in getattr(snap, "flux_helm_releases", ()):
            spec = hr.get("spec") or {}
            chart_spec = (spec.get("chart") or {}).get("spec") if isinstance(spec.get("chart"), Mapping) else None
            if isinstance(chart_spec, Mapping) and str(chart_spec.get("chart") or "") == release_broker.CHART_NAME:
                meta = hr.get("metadata") or {}
                return f"HelmRelease/{meta.get('name') or release_broker.CHART_NAME}", hr, None
    if reconciler == RECONCILER_CONFIGSYNC or (not reconciler and snap.has_configsync):
        for kind_label, items in (
            ("RootSync", getattr(snap, "configsync_rootsyncs", ())),
            ("RepoSync", getattr(snap, "configsync_reposyncs", ())),
        ):
            for rs in items:
                spec = rs.get("spec") or {}
                helm = spec.get("helm") if isinstance(spec.get("helm"), Mapping) else {}
                if spec.get("sourceType") == "helm" and helm.get("chart") == release_broker.CHART_NAME:
                    meta = rs.get("metadata") or {}
                    return f"{kind_label}/{meta.get('name') or release_broker.CHART_NAME}", rs, None
    return "", None, None


def evaluate_post_merge_tasks(
    *,
    snap: Any,
    target_version: str,
    reconciler: str,
    had_dev_override: bool = False,
    merged: bool = False,
) -> tuple[list[TaskCheck], bool]:
    """Evaluate post-merge rollout checks. Returns ``(tasks, unhealthy_signal)``."""
    tasks: list[TaskCheck] = []
    unhealthy = False
    targ_t = release_broker.parse_semver(target_version)

    if not merged:
        tasks.append(
            TaskCheck(
                task_id="post-reconciler-synced",
                checked=False,
                auto_verified=False,
                text=(
                    f"Flux `OCIRepository` fetched `{target_version}` (confirm `HelmRelease` reconciled)"
                    if reconciler == RECONCILER_FLUX
                    else f"GitOps reconciler (`{reconciler}`) synced and healthy at `{target_version}`"
                ),
                evidence="verified automatically after merge",
            )
        )
        tasks.append(
            TaskCheck(
                task_id="post-version-live",
                checked=False,
                auto_verified=False,
                text=f"Cluster operator and chart running `{target_version}` or newer",
                evidence="verified automatically after merge",
            )
        )
        tasks.append(
            TaskCheck(
                task_id="post-workloads-ready",
                checked=False,
                auto_verified=False,
                text="Core `kube-agents` pods Ready with no crash loops",
                evidence="verified automatically after merge",
            )
        )
        tasks.append(
            TaskCheck(
                task_id="post-conditions-healthy",
                checked=False,
                auto_verified=False,
                text="`PlatformAgent` conditions healthy (`Ready=True`, no `Degraded` or stuck A2A bus hop)",
                evidence="verified automatically after merge",
            )
        )
        if had_dev_override:
            tasks.append(
                TaskCheck(
                    task_id="post-dev-override-cleared",
                    checked=False,
                    auto_verified=False,
                    text=f"Dev `spec.deployment.tag` override cleared onto `{target_version}`",
                    evidence="verified automatically after merge",
                )
            )
        return tasks, False

    if reconciler == RECONCILER_TERRAFORM:
        tasks.append(
            TaskCheck(
                task_id="post-reconciler-synced",
                checked=True,
                auto_verified=False,
                text="Terraform apply recorded for update",
                evidence="Terraform apply runs externally; cluster checks below confirm rollout",
            )
        )
    else:
        rlabel, robj, src_idx = find_kube_agents_reconciler(snap, reconciler)
        if robj is None:
            tasks.append(
                TaskCheck(
                    task_id="post-reconciler-synced",
                    checked=False,
                    auto_verified=False,
                    text=f"GitOps reconciler (`{reconciler}`) synced and healthy at `{target_version}`",
                    evidence="reconciler object not found yet",
                )
            )
        elif rlabel.startswith("Application/"):
            status = robj.get("status") or {}
            sync_obj = status.get("sync") or {}
            sync_st = str(sync_obj.get("status") or "Unknown")
            health_st = str((status.get("health") or {}).get("status") or "Unknown")
            if src_idx is not None:
                sync_revs = [str(x) for x in (sync_obj.get("revisions") or [])]
                observed_rev = sync_revs[src_idx] if src_idx < len(sync_revs) else ""
            else:
                observed_rev = str(sync_obj.get("revision") or "")
            rev_ok = _revision_matches_or_newer(observed_rev, target_version)
            op_phase = str((status.get("operationState") or {}).get("phase") or "")
            manual_sync = not isinstance(((robj.get("spec") or {}).get("syncPolicy") or {}).get("automated"), Mapping)
            if health_st == "Degraded" or op_phase in ("Failed", "Error"):
                unhealthy = True
            ok = sync_st == "Synced" and health_st == "Healthy" and rev_ok
            ev = f"sync={sync_st}, health={health_st}, revision={observed_rev or 'unknown'}"
            if not ok and manual_sync:
                ev += "; manual syncPolicy (sync manually)"
            tasks.append(
                TaskCheck(
                    task_id="post-reconciler-synced",
                    checked=ok,
                    auto_verified=ok,
                    text=f"GitOps reconciler (`{rlabel}`) synced and healthy at `{target_version}`",
                    evidence=ev,
                )
            )
        elif rlabel.startswith("OCIRepository/"):
            status = robj.get("status") or {}
            art_rev = str((status.get("artifact") or {}).get("revision") or "")
            conds = status.get("conditions") or []
            ready_ok = any(isinstance(c, Mapping) and c.get("type") == "Ready" and c.get("status") == "True" for c in conds)
            ok = ready_ok and _revision_matches_or_newer(art_rev, target_version)
            tasks.append(
                TaskCheck(
                    task_id="post-reconciler-synced",
                    checked=ok,
                    auto_verified=ok,
                    text=f"Flux `{rlabel}` fetched `{target_version}` (confirm `HelmRelease` reconciled)",
                    evidence=f"Ready={ready_ok}, artifact={art_rev or 'none'}",
                )
            )
        elif rlabel.startswith("HelmRelease/"):
            status = robj.get("status") or {}
            conds = status.get("conditions") or []
            ready_ok = any(isinstance(c, Mapping) and c.get("type") == "Ready" and c.get("status") == "True" for c in conds)
            is_stalled = any(isinstance(c, Mapping) and c.get("type") == "Stalled" and c.get("status") == "True" for c in conds)
            history = status.get("history") or []
            latest = history[0] if history and isinstance(history[0], Mapping) else {}
            observed_rev = str(
                latest.get("chartVersion") or status.get("lastAppliedRevision") or status.get("lastAttemptedRevision") or ""
            )
            if is_stalled:
                unhealthy = True
            ok = ready_ok and not is_stalled and bool(observed_rev) and _revision_matches_or_newer(observed_rev, target_version)
            tasks.append(
                TaskCheck(
                    task_id="post-reconciler-synced",
                    checked=ok,
                    auto_verified=ok,
                    text=f"Flux `{rlabel}` reconciled `{target_version}`",
                    evidence=f"Ready={ready_ok}, Stalled={is_stalled}, revision={observed_rev or 'none'}",
                )
            )
        else:
            status = robj.get("status") or {}
            conds = status.get("conditions") or []
            cond_map = {str(c.get("type")): c for c in conds if isinstance(c, Mapping) and c.get("type")}
            syncing = cond_map.get("Syncing") or {}
            reconciling = cond_map.get("Reconciling") or {}
            stalled = cond_map.get("Stalled") or {}
            syncing_errors = syncing.get("errorSummary")
            sync_errors = (status.get("sync") or {}).get("errorSummary")
            has_errors = (isinstance(syncing_errors, Mapping) and any(type(v) is int and v > 0 for v in syncing_errors.values())) or (
                isinstance(sync_errors, Mapping) and any(type(v) is int and v > 0 for v in sync_errors.values())
            )
            is_stalled = stalled.get("status") == "True"
            if is_stalled or has_errors:
                unhealthy = True
            syncing_done = syncing.get("status") == "False" and not has_errors
            reconciling_done = reconciling.get("status") == "False"
            commit = str(((status.get("sync") or {}).get("commit")) or status.get("lastSyncedCommit") or syncing.get("commit") or "")
            ok = (
                syncing_done
                and reconciling_done
                and not is_stalled
                and bool(commit)
                and _revision_matches_or_newer(commit, target_version)
            )
            tasks.append(
                TaskCheck(
                    task_id="post-reconciler-synced",
                    checked=ok,
                    auto_verified=ok,
                    text=f"GitOps reconciler (`{rlabel}`) synced and healthy at `{target_version}`",
                    evidence=(
                        f"Syncing={syncing.get('status', 'Unknown')}, "
                        f"Reconciling={reconciling.get('status', 'Unknown')}, "
                        f"Stalled={stalled.get('status', 'False')}, "
                        f"errors={has_errors}, revision={commit or 'unknown'}"
                    ),
                )
            )

    inst_t = release_broker.parse_semver(snap.installed_version)
    op_t = release_broker.parse_semver(snap.operator_image_tag)
    if inst_t is not None and targ_t is not None:
        ver_ok = inst_t >= targ_t and (op_t is None or op_t >= targ_t)
    else:
        ver_ok = snap.installed_version == target_version
    tasks.append(
        TaskCheck(
            task_id="post-version-live",
            checked=ver_ok,
            auto_verified=ver_ok,
            text=f"Cluster operator and chart running `{target_version}` or newer",
            evidence=f"detected `{snap.installed_version or 'unknown'}`"
            + (f" (operator tag `{snap.operator_image_tag}`)" if snap.operator_image_tag else ""),
        )
    )

    agent = snap.agent_name or DEFAULT_AGENT_NAME
    release_prefix = snap.release_name or release_broker.CHART_NAME
    required_prefixes = [
        f"{release_prefix}-controller-manager-",
        f"{agent}-gateway-",
        f"{agent}-credential-proxy-",
        f"{agent}-shell-",
    ]
    bad_pods: list[str] = []
    seen_prefixes: set[str] = set()
    unready_prefixes: set[str] = set()
    for pod in snap.pods:
        pname = str((pod.get("metadata") or {}).get("name") or "")
        matched_prefix = next((p for p in required_prefixes if pname.startswith(p)), "")
        if not matched_prefix and not pname.startswith(f"{agent}-kube-proxy-"):
            continue
        phase = str((pod.get("status") or {}).get("phase") or "")
        if phase == "Succeeded":
            continue
        statuses = list((pod.get("status") or {}).get("initContainerStatuses") or []) + list(
            (pod.get("status") or {}).get("containerStatuses") or []
        )
        for cs in statuses:
            waiting = (cs.get("state") or {}).get("waiting") if isinstance(cs, Mapping) else None
            wreason = str(waiting.get("reason") or "") if isinstance(waiting, Mapping) else ""
            if wreason in BAD_WAITING_REASONS:
                bad_pods.append(f"{pname}:{wreason}")
                unhealthy = True
        if phase == "Failed":
            bad_pods.append(f"{pname}:Failed")
            unhealthy = True
        if matched_prefix:
            seen_prefixes.add(matched_prefix)
            if not pod_is_ready(pod):
                unready_prefixes.add(matched_prefix)
    missing_or_unready = [
        p.rstrip("-") for p in required_prefixes if p not in seen_prefixes or p in unready_prefixes
    ]
    pods_ok = not bad_pods and not missing_or_unready and bool(snap.pods)
    if pods_ok:
        pods_ev = f"all {len(required_prefixes)} core workloads Ready in `{snap.namespace}`"
    elif bad_pods:
        pods_ev = f"unhealthy: {', '.join(bad_pods[:MAX_EVIDENCE_ITEMS])}"
    elif missing_or_unready:
        pods_ev = f"waiting on Ready pods: {', '.join(missing_or_unready)}"
    else:
        pods_ev = f"no pods observed in `{snap.namespace}`"
    tasks.append(
        TaskCheck(
            task_id="post-workloads-ready",
            checked=pods_ok,
            auto_verified=pods_ok,
            text="Core `kube-agents` pods Ready with no crash loops",
            evidence=pods_ev,
        )
    )

    ready_cond = False
    degraded_reasons: list[str] = []
    bus_note = ""
    for cond in snap.platform_agent_conditions:
        ctype = str(cond.get("type") or "")
        cstatus = str(cond.get("status") or "")
        creason = str(cond.get("reason") or "")
        if ctype == "Ready" and cstatus == "True":
            ready_cond = True
        elif ctype == "Degraded" and cstatus == "True":
            degraded_reasons.append(creason or "Degraded")
            unhealthy = True
        elif ctype == "A2ABusImageHeld" and cstatus == "True":
            degraded_reasons.append(f"A2ABusImageHeld={creason or 'Held'}")
            unhealthy = True
        elif ctype == "A2ABusServerVersion":
            if creason == "Stepping":
                bus_note = "A2ABusServerVersion=Stepping"
            elif creason == "HopStuck" or cstatus == "False":
                degraded_reasons.append(f"A2ABusServerVersion={creason or 'False'}")
                unhealthy = True
    cond_ok = ready_cond and not degraded_reasons and not bus_note
    if cond_ok:
        cond_ev = "Ready=True, Degraded not set"
    elif degraded_reasons:
        cond_ev = ", ".join(degraded_reasons)
    elif bus_note:
        cond_ev = bus_note
    else:
        cond_ev = "waiting for Ready=True on PlatformAgent"
    tasks.append(
        TaskCheck(
            task_id="post-conditions-healthy",
            checked=cond_ok,
            auto_verified=cond_ok,
            text="`PlatformAgent` conditions healthy (`Ready=True`, no `Degraded` or stuck A2A bus hop)",
            evidence=cond_ev,
        )
    )

    if had_dev_override:
        shell_pinned = any(
            str(c.get("type") or "") == "ShellSandboxPinned" and str(c.get("status") or "") == "True"
            for c in snap.platform_agent_conditions
        )
        agent_t = release_broker.parse_semver(snap.agent_image_tag)
        tag_cleared = (
            not snap.agent_image_tag
            or snap.agent_image_tag == target_version
            or (agent_t is not None and targ_t is not None and agent_t >= targ_t)
        )
        cleared = tag_cleared and not shell_pinned
        if cleared:
            ov_ev = f"`spec.deployment.tag` is `{snap.agent_image_tag or '(unset)'}` and sandbox image is unpinned"
        elif not tag_cleared and shell_pinned:
            ov_ev = f"still pinned to `{snap.agent_image_tag}` and `ShellSandboxPinned=True`"
        elif not tag_cleared:
            ov_ev = f"still pinned to `{snap.agent_image_tag}`"
        else:
            ov_ev = "`ShellSandboxPinned=True` (clear `spec.harness.experimental.shellSandbox.image`)"
        tasks.append(
            TaskCheck(
                task_id="post-dev-override-cleared",
                checked=cleared,
                auto_verified=cleared,
                text=f"Dev `spec.deployment.tag` override cleared onto `{target_version}`",
                evidence=ov_ev,
            )
        )

    return tasks, unhealthy


def format_post_merge_comment(
    *,
    slug: str,
    version: str,
    state: str,
    tasks: Sequence[TaskCheck],
    cluster_label: str,
    links: Mapping[str, str],
) -> str:
    marker = POST_MERGE_COMMENT_MARKER_TEMPLATE.format(slug=slug, version=version, state=state)
    safe_cluster = _strip_html_markers(cluster_label) or DEFAULT_HOST_LABEL
    heading = (
        f"Post-merge verification passed for `kube-agents` `{version}` on `{safe_cluster}`."
        if state == "verified"
        else f"Post-merge verification for `kube-agents` `{version}` on `{safe_cluster}` has not completed yet."
    )
    lines = [marker, "", heading, ""]
    for t in tasks:
        box = "x" if t.checked else " "
        detail = f" ({t.evidence})" if t.evidence else ""
        lines.append(f"- [{box}] {t.text}{detail}")
    if state != "verified" and links.get("rollback_guide"):
        lines.extend(["", f"Rollback guide: {links['rollback_guide']}"])
    return "\n".join(lines).strip() + "\n"


def format_pr_title(action: str, current_version: str, target_version: str, cluster_name: str) -> str:
    label = _strip_html_markers(cluster_name) or DEFAULT_HOST_LABEL
    if action == ACTION_BOOTSTRAP:
        return f"chore(kube-agents): adopt kube-agents {target_version} declaratively ({label})"
    return f"chore(kube-agents): update kube-agents {current_version} -> {target_version} ({label})"


def format_pr_body(
    *,
    action: str,
    snap: Any,
    current_version: str,
    target_version: str,
    rel_path: str,
    reconciler: str,
    release_data: Mapping[str, Any],
    synced_automatically: bool = True,
    pre_merge_tasks: Sequence[TaskCheck] = (),
    post_merge_tasks: Sequence[TaskCheck] = (),
) -> str:
    """Build deterministic, link-rich Markdown notes for the single self-update PR.

    Task marker blocks are emitted intact before variable-length sections; when
    the body exceeds ``PR_BODY_MAX_CHARS``, only features, fixes, and the
    releases table are trimmed so pre-merge/post-merge markers are never cut.
    """
    releases = list(release_data.get("releases") or [])
    range_complete = bool(release_data.get("range_complete", True))
    links = release_data.get("links") or release_broker.build_links(current_version, target_version)
    agg = _aggregate_releases(releases)
    cluster_label = _strip_html_markers(snap.cluster_name or snap.agent_name) or DEFAULT_HOST_LABEL
    marker = pr_marker_for(cluster_label)
    count_label = f"{len(releases)} release" if len(releases) == 1 else f"{len(releases)} releases"
    if not range_complete:
        count_label += " (partial history; see full compare)"

    head_lines: list[str] = [marker, ""]
    if action == ACTION_BOOTSTRAP:
        head_lines.append(
            f"Bootstraps a declarative `{reconciler}` definition at `{rel_path}` for "
            f"`kube-agents` on `{cluster_label}` pinned to `{target_version}` "
            f"(currently installed: `{current_version}`, delta: {count_label})."
        )
        head_lines.append("")
        head_lines.append(
            "This pull request creates a new reconciler declaration, so it is intentionally "
            "graded for human review rather than auto-merge. Subsequent runs update this same "
            "pull request until it is merged or closed."
        )
    else:
        head_lines.append(
            f"Updates `kube-agents` on `{cluster_label}` in `{rel_path}` from "
            f"`{current_version}` to `{target_version}` ({count_label})."
        )
        head_lines.append("")
        head_lines.append(
            "Only the pinned chart version changes. Subsequent runs update this same "
            "pull request in place instead of opening duplicates. Standard repository risk checks "
            "and human review apply."
        )

    if snap.agent_image_tag and release_broker.parse_semver(snap.agent_image_tag) is None:
        head_lines.append("")
        head_lines.append(
            f"Note: the live `PlatformAgent` currently overrides `spec.deployment.tag` to "
            f"`{_strip_html_markers(snap.agent_image_tag)}`. Adopting or upgrading to `{target_version}` aligns "
            "the deployment with the published release tag."
        )

    head_lines.extend(["", "## Summary", ""])
    head_lines.append(f"- Installed chart version: `{current_version}`")
    head_lines.append(f"- Target release: `{target_version}` ({links.get('release', '')})")
    head_lines.append(
        f"- Delta: {agg['features_total']} features, {agg['fixes_total']} fixes, "
        f"{agg['breaking_total']} breaking changes, {agg['other_total']} other changes "
        f"({agg['total_changes']} total across {count_label})"
    )

    if pre_merge_tasks:
        head_lines.extend(["", "## Pre-merge tasks", "", render_task_block(PRE_MERGE_START, PRE_MERGE_END, pre_merge_tasks)])
    if post_merge_tasks:
        head_lines.extend(["", "## Post-merge verification", "", render_task_block(POST_MERGE_START, POST_MERGE_END, post_merge_tasks)])

    head_lines.extend(["", "## Breaking changes and security", ""])
    if not range_complete:
        head_lines.append(
            f"- Warning: release history exceeded the broker scan window between `{current_version}` "
            f"and `{target_version}`. Review the full diff and upgrade guide before merging."
        )
    if agg["breaking"]:
        for item in agg["breaking"]:
            head_lines.append(f"- Breaking: {item}")
        if agg["breaking_total"] > len(agg["breaking"]):
            head_lines.append(f"- ...and {agg['breaking_total'] - len(agg['breaking'])} more breaking entries.")
    else:
        head_lines.append("- Breaking changes: none flagged in release notes for this range.")
    if agg["affected"]:
        for item in agg["affected"]:
            head_lines.append(f"- Security (affected): {item}")
    else:
        head_lines.append("- Security (OpenVEX): no `affected` CVE statements reported in this range.")
    if agg["known_issues"]:
        for item in agg["known_issues"]:
            head_lines.append(f"- Known issue: {item}")
    else:
        head_lines.append("- Known issues: none listed in this range.")

    tail_lines: list[str] = ["", "## Extra details and links", ""]
    if links.get("compare"):
        tail_lines.append(f"- Full diff (`{current_version}` -> `{target_version}`): {links['compare']}")
    tail_lines.append(f"- Target release notes: {links['release']}")
    tail_lines.append(f"- Upgrade guide (pinned to `{target_version}`): {links['upgrade_guide']}")
    tail_lines.append(f"- Rollback guide (pinned to `{target_version}`): {links['rollback_guide']}")
    if action == ACTION_BOOTSTRAP:
        tail_lines.append(f"- Enterprise GitOps guide: {links['gitops_guide']}")
    if links.get("openvex"):
        tail_lines.append(f"- OpenVEX document: {links['openvex']}")
    if links.get("checksums"):
        tail_lines.append(f"- Release checksums: {links['checksums']}")
    tail_lines.append(f"- All releases: {links['releases']}")

    def _render_middle(feat_limit: int, fix_limit: int, row_limit: int) -> list[str]:
        mid: list[str] = ["", "## Major features", ""]
        if agg["features"] and feat_limit > 0:
            for item in agg["features"][:feat_limit]:
                mid.append(f"- {item}")
            if agg["features_total"] > min(len(agg["features"]), feat_limit):
                mid.append(
                    f"- ...and {agg['features_total'] - min(len(agg['features']), feat_limit)} more features (see release links below)."
                )
        elif agg["features_total"] > 0:
            mid.append(f"- {agg['features_total']} feature(s) omitted for length; see {links['release']}.")
        else:
            mid.append("- No `feat:` entries listed in this range.")

        mid.extend(["", "## Key fixes", ""])
        if agg["fixes"] and fix_limit > 0:
            for item in agg["fixes"][:fix_limit]:
                mid.append(f"- {item}")
            if agg["fixes_total"] > min(len(agg["fixes"]), fix_limit):
                mid.append(
                    f"- ...and {agg['fixes_total'] - min(len(agg['fixes']), fix_limit)} more fixes (see release links below)."
                )
        elif agg["fixes_total"] > 0:
            mid.append(f"- {agg['fixes_total']} fix(es) omitted for length; see {links['release']}.")
        else:
            mid.append("- No `fix:` entries listed in this range.")

        if releases and row_limit > 0:
            mid.extend(
                [
                    "",
                    "## Releases included",
                    "",
                    "| Release | Published | Features | Fixes | Breaking | Notes |",
                    "| --- | --- | ---: | ---: | ---: | --- |",
                ]
            )
            shown = list(reversed(releases))[:row_limit]
            for rel in shown:
                tag = _strip_html_markers(str(rel.get("tag") or ""))
                pub = _strip_html_markers(str(rel.get("published_at") or ""))[:PUBLISHED_DATE_LEN]
                url = release_broker.build_links("", tag)["release"]
                mid.append(
                    f"| `{tag}` | {pub} | {int(rel.get('features_total') or 0)} | "
                    f"{int(rel.get('fixes_total') or 0)} | {int(rel.get('breaking_total') or 0)} | "
                    f"[Release {tag}]({url}) |"
                )
            if len(releases) > len(shown):
                mid.append(f"\nShowing the newest {len(shown)} of {len(releases)} releases.")
        return mid

    feat_cap = MAX_FEATURES_IN_BODY
    fix_cap = MAX_FIXES_IN_BODY
    row_cap = MAX_RELEASES_TABLE_ROWS
    while True:
        body = "\n".join(head_lines + _render_middle(feat_cap, fix_cap, row_cap) + tail_lines).strip() + "\n"
        if len(body) <= PR_BODY_MAX_CHARS or (feat_cap == 0 and fix_cap == 0 and row_cap == 0):
            return body
        row_cap = row_cap // 2
        fix_cap = fix_cap // 2
        feat_cap = feat_cap // 2
