#!/usr/bin/env python3
"""Deterministic Open Knowledge Format (OKF) guard evaluator for VCS publish."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import yaml

RECORD_DIRS = (
    "knowledge/decision",
    "knowledge/lesson",
    "knowledge/decisions",
    "knowledge/lessons",
)
RECORD_TYPES = (
    "decision",
    "lesson",
    "runbook",
    "cluster-blueprint",
    "tenancy-model",
    "metric-definition",
    "escalation",
    "observation",
)
STATUS_PROPOSED = "proposed"
STATUS_ACTIVE = "active"
STATUS_REJECTED = "rejected"
STATUS_SUPERSEDED = "superseded"
STATUS_RETIRED = "retired"
STATUSES = (STATUS_PROPOSED, STATUS_ACTIVE, STATUS_REJECTED, STATUS_SUPERSEDED, STATUS_RETIRED)
SEVERITY_BLOCK = "block"
SEVERITY_WARN = "warn"
SEVERITY_INFO = "info"
SEVERITIES = (SEVERITY_BLOCK, SEVERITY_WARN, SEVERITY_INFO)
SEVERITY_ORDER = {SEVERITY_BLOCK: 0, SEVERITY_WARN: 1, SEVERITY_INFO: 2}
DEFAULT_SEVERITY_RANK = 3
OP_ABSENT = "absent"
OP_PRESENT = "present"
OP_REGEX = "regex"
VALID_OPS = ("==", "!=", ">=", ">", "<=", "<", OP_ABSENT, OP_PRESENT, OP_REGEX)
VALUELESS_OPS = (OP_ABSENT, OP_PRESENT)
TEXT_GUARD_PATH = "$text"
TEXT_ACTUAL_SENTINEL = "<text>"
EXPECT_BASE_FIELDS = ("file", "path", "op")
EXPECT_VALUE_FIELDS = ("file", "path", "op", "value")
SKIP_FILENAMES = frozenset({"index.md", "log.md", "readme.md", "template.md", "state_of_being.md"})
CLUSTERS_DIR_PREFIX = "clusters/"
YAML_DOC_SEPARATOR = "\n---\n"
RECORD_ID_RE = re.compile(r"(DEC|LES)-\d{4}-\d{3,}")
FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.S)
QTY_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)$")
PATH_SEG_RE = re.compile(r"([^\[]+)(?:\[([^=\]]+)=([^\]]+)\])?")
POD_SPEC_WORKLOAD_KINDS = frozenset({
    "Deployment",
    "StatefulSet",
    "DaemonSet",
    "Job",
    "ReplicaSet",
    "ReplicationController",
})
REPLICA_WORKLOAD_KINDS = frozenset({"Deployment", "StatefulSet", "ReplicaSet"})
OVERSIZE_WILDCARD_ALL_GLOBS = frozenset({
    "*",
    "**",
    "**/*",
    "*.yaml",
    "*.yml",
    "**/*.yaml",
    "**/*.yml",
})
LOCKFILE_NAMES = frozenset({
    "pnpm-lock.yaml",
    "pnpm-lock.yml",
    "yarn.lock.yaml",
    "package-lock.yaml",
    "Chart.lock",
    "flake.lock",
})
UNITS = {
    "": 1.0,
    "m": 1e-3,
    "k": 1e3,
    "M": 1e6,
    "G": 1e9,
    "T": 1e12,
    "Ki": 1024.0,
    "Mi": float(1024**2),
    "Gi": float(1024**3),
    "Ti": float(1024**4),
}
FINDING_HEADING = "### Prior decisions and lessons this change touches"
NO_FINDINGS_MESSAGE = "No recorded decision or lesson governs the files this change touches."
VERDICT_ICONS = {"violates": "⛔", "consistent": "✅", "related": "ℹ️"}
_UNSET = object()


def match_glob(pattern: str, target: str) -> bool:
    """Match repository-relative slash paths with `**` multi-segment wildcards."""
    pat = pattern.strip("/")
    tgt = target.strip("/")
    if pat in ("**", "**/*"):
        return bool(tgt)
    if pat == tgt:
        return True
    pat_segs = pat.split("/") if pat else []
    tgt_segs = tgt.split("/") if tgt else []

    def _rec(pi: int, ti: int) -> bool:
        while pi < len(pat_segs):
            if pat_segs[pi] == "**":
                while pi + 1 < len(pat_segs) and pat_segs[pi + 1] == "**":
                    pi += 1
                if pi == len(pat_segs) - 1:
                    return True
                for k in range(ti, len(tgt_segs) + 1):
                    if _rec(pi + 1, k):
                        return True
                return False
            if ti >= len(tgt_segs) or not fnmatch.fnmatchcase(tgt_segs[ti], pat_segs[pi]):
                return False
            pi += 1
            ti += 1
        return ti == len(tgt_segs)

    return _rec(0, 0)


def quantity(val: Any) -> Optional[float]:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    matched = QTY_RE.match(str(val).strip())
    if not matched or matched.group(2) not in UNITS:
        return None
    return float(matched.group(1)) * UNITS[matched.group(2)]


def path_tokens(path_expr: str) -> List[Tuple[str, Optional[Tuple[str, str]]]]:
    tokens: List[Tuple[str, Optional[Tuple[str, str]]]] = []
    for part in re.split(r"(?<!\\)\.", path_expr):
        unescaped = part.replace("\\.", ".")
        matched = PATH_SEG_RE.fullmatch(unescaped)
        if not matched:
            raise ValueError(f"bad guard path segment {unescaped!r}")
        sel = (matched.group(2), matched.group(3)) if matched.group(2) else None
        tokens.append((matched.group(1), sel))
    return tokens


def yaml_get(doc: Any, path_expr: str) -> Any:
    cur = doc
    for key, sel in path_tokens(path_expr):
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
        if sel:
            sk, sv = sel
            if not isinstance(cur, list):
                return None
            cur = next((x for x in cur if isinstance(x, dict) and str(x.get(sk)) == sv), None)
            if cur is None:
                return None
    return cur


def compare_values(actual: Any, op: str, expected: Any) -> bool:
    if op == "absent":
        return actual is None
    if op == "present":
        return actual is not None
    if actual is None or expected is None:
        return False
    if op == "regex":
        return bool(re.search(str(expected), str(actual), re.M | re.S))
    aq, eq = quantity(actual), quantity(expected)
    if op in ("==", "!="):
        same = (aq == eq) if (aq is not None and eq is not None) else (str(actual) == str(expected))
        return same if op == "==" else not same
    if aq is None or eq is None:
        return False
    return {">=": aq >= eq, ">": aq > eq, "<=": aq <= eq, "<": aq < eq}.get(op, False)


def validate_guard_expect(exp: Any) -> List[str]:
    """Validate a `guard.expect` mapping; return a list of human-readable errors."""
    if exp is None:
        return []
    if not isinstance(exp, dict):
        return ["guard.expect must be a mapping"]
    if not exp:
        return []
    errs: List[str] = []
    op = exp.get("op")
    req_fields = EXPECT_BASE_FIELDS if op in VALUELESS_OPS else EXPECT_VALUE_FIELDS
    missing_value = op not in VALUELESS_OPS and exp.get("value") is None
    if not all(k in exp for k in req_fields) or missing_value:
        errs.append(f"guard.expect needs {', '.join(req_fields)}")
        return errs
    raw_file = exp.get("file")
    raw_path = exp.get("path")
    if not isinstance(raw_file, str) or not raw_file.strip():
        errs.append("guard.expect.file must be a non-empty string")
    if not isinstance(raw_path, str) or not raw_path.strip():
        errs.append("guard.expect.path must be a non-empty string")
    if op not in VALID_OPS:
        errs.append(f"guard.expect.op must be one of {VALID_OPS}")
    if isinstance(raw_path, str) and raw_path.strip() and raw_path != TEXT_GUARD_PATH:
        try:
            path_tokens(raw_path)
        except ValueError as exc:
            errs.append(f"guard.expect.path is invalid: {exc}")
    return errs


def parse_yaml_docs(content: str) -> Optional[List[Any]]:
    """Parse all non-None YAML documents from `content`; return None on YAMLError."""
    try:
        return [d for d in yaml.safe_load_all(content) if d is not None]
    except yaml.YAMLError:
        return None


def _doc_resource_ids(doc: Any) -> List[str]:
    if not isinstance(doc, dict):
        return []
    kind = str(doc.get("kind") or "").strip()
    md = doc.get("metadata")
    if not kind or not isinstance(md, dict):
        return []
    name = str(md.get("name") or "").strip()
    if not name:
        return []
    ns = str(md.get("namespace") or "").strip()
    with_ns = f"{kind}/{ns}/{name}"
    if not ns:
        return [with_ns, f"{kind}/{name}"]
    return [with_ns]


def _doc_resource_id(doc: Any) -> Optional[str]:
    ids = _doc_resource_ids(doc)
    return ids[0] if ids else None


def resources_in_docs(docs: Optional[List[Any]]) -> List[str]:
    if not docs:
        return []
    out: List[str] = []
    for doc in docs:
        out.extend(_doc_resource_ids(doc))
    return out


def resources_in_yaml(content: str) -> List[str]:
    return resources_in_docs(parse_yaml_docs(content))


def _doc_applicable_to_path(doc: Any, path_expr: str) -> bool:
    if not isinstance(doc, dict):
        return False
    kind = str(doc.get("kind") or "").strip()
    if not kind:
        return True
    if path_expr.startswith("spec.template.spec."):
        return kind in POD_SPEC_WORKLOAD_KINDS
    if path_expr.startswith("spec.jobTemplate.spec."):
        return kind == "CronJob"
    if path_expr == "spec.replicas" or path_expr.startswith((
        "spec.replicas.",
        "spec.strategy.",
        "spec.minReadySeconds",
        "spec.revisionHistoryLimit",
        "spec.progressDeadlineSeconds",
    )):
        return kind in REPLICA_WORKLOAD_KINDS
    if path_expr.startswith(("spec.serviceName", "spec.volumeClaimTemplates", "spec.podManagementPolicy")):
        return kind == "StatefulSet"
    if path_expr.startswith(("spec.schedule", "spec.concurrencyPolicy", "spec.startingDeadlineSeconds")):
        return kind == "CronJob"
    return True


def evaluate_guard(
    expect: Dict[str, Any],
    files: Dict[str, str],
    scope_resources: Optional[List[str]] = None,
    *,
    parsed_docs: Optional[Dict[str, Optional[List[Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Evaluate a guard over `{path: content}`. One result per matching document."""
    results: List[Dict[str, Any]] = []
    op = str(expect["op"])
    path_expr = str(expect["path"])
    file_glob = str(expect["file"])
    expected = expect.get("value")
    for fpath, content in sorted(files.items()):
        if not match_glob(file_glob, fpath):
            continue
        if path_expr == TEXT_GUARD_PATH:
            results.append({
                "file": fpath,
                "actual": TEXT_ACTUAL_SENTINEL,
                "ok": compare_values(content, op, expected),
            })
            continue
        if parsed_docs is not None and fpath in parsed_docs:
            docs = parsed_docs[fpath]
        else:
            docs = parse_yaml_docs(content)
        if docs is None:
            results.append({"file": fpath, "actual": None, "ok": False})
            continue
        if not docs:
            results.append({"file": fpath, "actual": None, "ok": op == OP_ABSENT})
            continue
        if len(docs) > 1 and scope_resources:
            scoped = [
                d
                for d in docs
                if any(
                    match_glob(g, rid)
                    for rid in _doc_resource_ids(d)
                    for g in scope_resources
                )
            ]
            if scoped:
                docs = scoped
        if len(docs) > 1:
            applicable = [d for d in docs if _doc_applicable_to_path(d, path_expr)]
            if applicable:
                docs = applicable
        for doc in docs:
            actual = yaml_get(doc, path_expr)
            if actual is None and op not in VALUELESS_OPS:
                results.append({"file": fpath, "actual": None, "ok": False})
                continue
            results.append({
                "file": fpath,
                "actual": actual,
                "ok": compare_values(actual, op, expected),
            })
    return results


def normalize_declares(meta: Dict[str, Any]) -> None:
    declares = meta.get("declares")
    if not isinstance(declares, list) or not declares:
        return
    raw_scope = meta.get("scope")
    scope = dict(raw_scope) if isinstance(raw_scope, dict) else {}
    paths = [str(x) for x in (scope.get("paths") if isinstance(scope.get("paths"), list) else [])]
    resources = [str(x) for x in (scope.get("resources") if isinstance(scope.get("resources"), list) else [])]
    clusters = [str(x) for x in (scope.get("clusters") if isinstance(scope.get("clusters"), list) else [])]
    checks = [str(x) for x in (scope.get("checks") if isinstance(scope.get("checks"), list) else [])]
    for item in declares:
        if not isinstance(item, dict):
            continue
        for key, bucket in (("check", checks), ("cluster", clusters), ("file", paths)):
            val = str(item.get(key) or "").strip()
            if val and val not in bucket:
                bucket.append(val)
        obj = str(item.get("object") or "").strip()
        if obj:
            ns = str(item.get("namespace") or "").strip()
            if obj.count("/") == 1 and ns:
                kind, name = obj.split("/", 1)
                obj = f"{kind}/{ns}/{name}"
            if obj not in resources:
                resources.append(obj)
        fl = str(item.get("file") or "").strip()
        if fl and item.get("path") and item.get("op") and not meta.get("guard"):
            meta["guard"] = {
                "rule": str(item.get("rule") or "").strip(),
                "severity": str(item.get("severity") or "block").strip() or "block",
                "expect": {
                    "file": fl,
                    "path": str(item["path"]).strip(),
                    "op": str(item["op"]).strip(),
                    "value": item.get("value"),
                },
            }
    scope.update({"paths": paths, "resources": resources, "clusters": clusters, "checks": checks})
    meta["scope"] = scope


_normalize_declares = normalize_declares


def intent_record_dirs(repo: Path) -> List[str]:
    dirs: List[str] = []
    intent_file = repo / ".kube-agents" / "intent.yaml"
    if intent_file.is_file():
        try:
            loaded = yaml.safe_load(intent_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict) and isinstance(loaded.get("paths"), list):
                for raw_p in loaded["paths"]:
                    clean = str(raw_p or "").strip().strip("/")
                    if clean and ".." not in clean.split("/"):
                        if clean not in dirs:
                            dirs.append(clean)
                        for leaf in ("decision", "lesson", "decisions", "lessons"):
                            cand = f"{clean}/{leaf}"
                            if cand not in dirs:
                                dirs.append(cand)
        except Exception:  # noqa: BLE001
            pass
    for d in RECORD_DIRS:
        if d not in dirs:
            dirs.append(d)
    return dirs


def load_okf_records(repo: Path) -> Tuple[List[Dict[str, Any]], List[str]]:
    records: List[Dict[str, Any]] = []
    active_errors: List[str] = []
    seen = set()
    for sub in intent_record_dirs(repo):
        base = repo / sub
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.md")):
            if path.name.lower() in SKIP_FILENAMES:
                continue
            rel = path.relative_to(repo).as_posix()
            if rel in seen:
                continue
            seen.add(rel)
            text = path.read_text(encoding="utf-8", errors="replace")
            matched = FRONTMATTER_RE.match(text)
            if not matched:
                continue
            try:
                meta = yaml.safe_load(matched.group(1)) or {}
            except yaml.YAMLError as exc:
                active_errors.append(f"{rel}: {exc}")
                continue
            if not isinstance(meta, dict):
                continue
            rec_id = str(meta.get("id") or "").strip()
            rec_type = str(meta.get("type") or "").strip()
            if not rec_id and not rec_type:
                continue
            if rec_type not in ("decision", "lesson") and not RECORD_ID_RE.fullmatch(rec_id):
                continue
            _normalize_declares(meta)
            status = str(meta.get("status") or "active").strip()
            errs = _validate_meta(meta)
            if errs:
                if status == "active":
                    active_errors.append(f"{rec_id or rel} ({rel}): {'; '.join(errs)}")
                continue
            records.append({"path": rel, "meta": meta, "body": matched.group(2).strip()})
    return records, active_errors


def _validate_meta(meta: Dict[str, Any]) -> List[str]:
    errs: List[str] = []
    rtype = str(meta.get("type") or "")
    rid = str(meta.get("id") or "")
    status = str(meta.get("status") or "active")
    if rtype not in RECORD_TYPES:
        errs.append(f"invalid type {rtype!r}")
    if not RECORD_ID_RE.fullmatch(rid):
        errs.append(f"invalid id {rid!r}")
    if status not in STATUSES:
        errs.append(f"invalid status {status!r}")
    if not str(meta.get("title") or "").strip():
        errs.append("title is required")
    raw_sc = meta.get("scope")
    if raw_sc is not None and not isinstance(raw_sc, dict):
        errs.append("scope must be a mapping")
        sc: Dict[str, Any] = {}
    else:
        sc = raw_sc or {}
    if not any(isinstance(sc.get(k), list) and sc.get(k) for k in ("paths", "resources", "checks")):
        errs.append("scope is empty")
    raw_guard = meta.get("guard")
    if raw_guard is not None and not isinstance(raw_guard, dict):
        errs.append("guard must be a mapping")
        guard: Dict[str, Any] = {}
    else:
        guard = raw_guard or {}
    if guard:
        if guard.get("severity") and guard["severity"] not in SEVERITIES:
            errs.append(f"invalid guard.severity {guard['severity']!r}")
        errs.extend(validate_guard_expect(guard.get("expect")))
    raw_ev = meta.get("evidence")
    if raw_ev is not None and not isinstance(raw_ev, dict):
        errs.append("evidence must be a mapping")
        ev_dict: Dict[str, Any] = {}
    else:
        ev_dict = raw_ev or {}
    if rtype == "lesson" and status == "active" and not ev_dict.get("pull_request"):
        errs.append("active lesson requires evidence.pull_request")
    raw_sup = meta.get("supersedes")
    if raw_sup is not None and not isinstance(raw_sup, list):
        errs.append("supersedes must be a list")
    if status == "superseded" and not meta.get("superseded_by"):
        errs.append("superseded record requires superseded_by")
    return errs


def is_fleet_wide_clusters(clusters: List[str]) -> bool:
    return not clusters or clusters == ["*"]


_is_fleet_wide = is_fleet_wide_clusters


def target_file_matches_narrow_cluster(target_file: str, clusters: List[str]) -> bool:
    if _is_fleet_wide(clusters):
        return True
    segs = [s for s in target_file.strip("/").split("/") if s]
    for raw_c in clusters:
        c = str(raw_c or "").strip()
        if not c or c == "*":
            continue
        for seg in segs:
            if seg == c or c.endswith("-" + seg):
                return True
    return False


_target_file_matches_narrow_cluster = target_file_matches_narrow_cluster


def _record_meta(rec: Any) -> Dict[str, Any]:
    return rec["meta"] if isinstance(rec, dict) else rec.meta


def _record_scope_list(meta: Dict[str, Any], key: str) -> List[str]:
    raw_scope = meta.get("scope")
    if not isinstance(raw_scope, dict):
        return []
    raw_vals = raw_scope.get(key)
    return [str(x) for x in raw_vals] if isinstance(raw_vals, list) else []


def precedence_suppression(
    records: Iterable[Any], target_files: Iterable[str]
) -> Tuple[Dict[str, set], Dict[str, Dict[str, List[str]]]]:
    """Apply narrow-cluster precedence over fleet-wide guards for dicts or Record objects."""
    grouped: Dict[Tuple[str, str], List[Any]] = {}
    tfiles = list(target_files)
    for rec in records:
        meta = _record_meta(rec)
        raw_guard = meta.get("guard")
        exp = raw_guard.get("expect") if isinstance(raw_guard, dict) else None
        if not isinstance(exp, dict) or not exp.get("path") or not exp.get("file"):
            continue
        rec_clusters = _record_scope_list(meta, "clusters")
        for mf in tfiles:
            if not match_glob(str(exp["file"]), mf):
                continue
            if not is_fleet_wide_clusters(rec_clusters) and not target_file_matches_narrow_cluster(mf, rec_clusters):
                continue
            grouped.setdefault((mf, str(exp["path"])), []).append(rec)
    whole_file: Dict[str, set] = {}
    excluded_resources: Dict[str, Dict[str, List[str]]] = {}
    for (mf, _yp), group in grouped.items():
        if len(group) <= 1:
            continue
        has_unscoped_active_narrow = False
        scoped_narrow_resources: List[str] = []
        has_broad = False
        for r in group:
            meta = _record_meta(r)
            r_clusters = _record_scope_list(meta, "clusters")
            r_status = (
                r.status
                if not isinstance(r, dict) and hasattr(r, "status")
                else str(meta.get("status") or STATUS_ACTIVE)
            )
            if is_fleet_wide_clusters(r_clusters):
                has_broad = True
            elif r_status == STATUS_ACTIVE:
                r_res = _record_scope_list(meta, "resources")
                if not r_res:
                    has_unscoped_active_narrow = True
                else:
                    scoped_narrow_resources.extend(r_res)
        if not has_broad or (not has_unscoped_active_narrow and not scoped_narrow_resources):
            continue
        for r in group:
            meta = _record_meta(r)
            if not is_fleet_wide_clusters(_record_scope_list(meta, "clusters")):
                continue
            rid = (
                r.id
                if not isinstance(r, dict) and hasattr(r, "id")
                else str(meta.get("id") or "")
            )
            if has_unscoped_active_narrow:
                whole_file.setdefault(rid, set()).add(mf)
            else:
                excluded_resources.setdefault(rid, {}).setdefault(mf, []).extend(scoped_narrow_resources)
    return whole_file, excluded_resources


_precedence_suppression = precedence_suppression


def filter_docs_excluding_resources(
    docs: Optional[List[Any]], excluded_globs: List[str]
) -> Tuple[Optional[List[Any]], bool]:
    """Filter pre-parsed YAML documents, dropping those matched by `excluded_globs`."""
    if not excluded_globs or not docs:
        return docs, True
    kept = [
        d
        for d in docs
        if not any(
            match_glob(g, rid)
            for rid in _doc_resource_ids(d)
            for g in excluded_globs
        )
    ]
    if not kept:
        return [], False
    if len(kept) == len(docs):
        return docs, True
    return kept, True


def render_yaml_docs(docs: List[Any]) -> str:
    return YAML_DOC_SEPARATOR.join(
        yaml.safe_dump(d, sort_keys=False, allow_unicode=True).strip() for d in docs
    ) + "\n"


def _filter_yaml_content_excluding_resources(
    content: str, excluded_globs: List[str], *, parsed_docs: Any = _UNSET
) -> Tuple[str, bool]:
    if not excluded_globs:
        return content, True
    docs = parse_yaml_docs(content) if parsed_docs is _UNSET else parsed_docs
    if not docs:
        return content, True
    kept, has_remaining = filter_docs_excluding_resources(docs, excluded_globs)
    if not has_remaining:
        return "", False
    if kept is docs or kept is None:
        return content, True
    return render_yaml_docs(kept), True


def format_finding_markdown_lines(finding: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    ev_parts: List[str] = []
    if finding.get("breaking_pr"):
        ev_parts.append(f"breaking PR: {finding['breaking_pr']}")
    if finding.get("incident"):
        ev_parts.append(f"incident: {finding['incident']}")
    if finding.get("pull_request"):
        ev_parts.append(f"learned in: {finding['pull_request']}")
    if finding.get("rejected_proposals"):
        ev_parts.append(
            "rejected proposals: " + ", ".join(str(x) for x in finding["rejected_proposals"])
        )
    ev_str = f" ({', '.join(ev_parts)})" if ev_parts else ""
    lines.append(
        f"- {VERDICT_ICONS[finding['verdict']]} **{finding['id']}** "
        f"({finding['type']}, status={finding['status']}): {finding['title']}{ev_str}"
    )
    guard = finding.get("guard") or {}
    if guard.get("rule"):
        lines.append(f"  - Guard ({guard.get('severity', SEVERITY_WARN)}): {guard['rule']}")
    for g in finding.get("guard_results") or []:
        if not g["ok"]:
            what = "deleted" if g.get("deleted") else f"is now `{g['actual']}`"
            lines.append(f"  - `{g['file']}` {what}")
    for sr in finding.get("superseded_records") or []:
        lines.append(
            f"  - Supersedes **{sr['id']}** ({sr['title']}, "
            f"{sr.get('pull_request') or ''}, incident {sr.get('incident') or ''})"
        )
    if finding.get("body"):
        for bline in str(finding["body"]).splitlines():
            lines.append(f"  > {bline}")
    return lines


def render_markdown(findings: List[Dict[str, Any]]) -> str:
    if not findings:
        return NO_FINDINGS_MESSAGE
    lines = [FINDING_HEADING, ""]
    for finding in findings:
        lines.extend(format_finding_markdown_lines(finding))
    return "\n".join(lines)


def prepare_guard_eval_inputs(
    expect: Dict[str, Any],
    changed: Dict[str, Optional[str]],
    hits: Iterable[str],
    parsed_by_file: Dict[str, Optional[List[Any]]],
    filtered_docs_by_file: Dict[str, Optional[List[Any]]],
    oversize_set: Optional[set] = None,
) -> Tuple[Dict[str, str], Dict[str, Optional[List[Any]]]]:
    """Build `(present_files, eval_parsed_docs)` for `evaluate_guard` without re-parsing YAML."""
    hit_set = set(hits)
    skip_set = oversize_set or set()
    is_text_guard = str(expect["path"]) == TEXT_GUARD_PATH
    present_files: Dict[str, str] = {}
    eval_parsed_docs: Dict[str, Optional[List[Any]]] = {}
    for p, c in changed.items():
        if c is None or p not in hit_set or p in skip_set:
            continue
        if p in filtered_docs_by_file:
            fdocs = filtered_docs_by_file[p]
            eval_parsed_docs[p] = fdocs
            if is_text_guard and fdocs is not parsed_by_file.get(p) and fdocs is not None:
                present_files[p] = render_yaml_docs(fdocs)
            else:
                present_files[p] = str(c)
        else:
            if p in parsed_by_file:
                eval_parsed_docs[p] = parsed_by_file[p]
            present_files[p] = str(c)
    return present_files, eval_parsed_docs


def check_changed_files(
    knowledge_root: Path,
    changed: Dict[str, Optional[str]],
    oversize_files: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    records, active_errors = load_okf_records(knowledge_root)
    if active_errors:
        raise ValueError("; ".join(active_errors))
    oversize_set = set(oversize_files or ())
    candidates = [r for r in records if str(r["meta"].get("status") or "active") in ("active", "proposed")]
    whole_suppressed, excluded_resources = _precedence_suppression(
        candidates, [p for p in sorted(changed) if p not in oversize_set]
    )
    parsed_by_file: Dict[str, Optional[List[Any]]] = {
        fpath: parse_yaml_docs(content)
        for fpath, content in changed.items()
        if content is not None
    }
    new_resources: Dict[str, List[str]] = {
        fpath: resources_in_docs(docs)
        for fpath, docs in parsed_by_file.items()
        if changed.get(fpath)
    }

    findings: List[Dict[str, Any]] = []
    for rec in candidates:
        meta = rec["meta"]
        rid = str(meta["id"])
        status = str(meta.get("status") or "active")
        sc = meta.get("scope") or {}
        s_paths = [str(x) for x in (sc.get("paths") or [])]
        s_res = [str(x) for x in (sc.get("resources") or [])]
        s_clusters = [str(x) for x in (sc.get("clusters") or [])]
        guard = meta.get("guard") or {}
        exp = guard.get("expect") if isinstance(guard, dict) else None
        sup_for_rec = whole_suppressed.get(rid, set())
        excl_for_rec = excluded_resources.get(rid, {})
        filtered_docs_by_file: Dict[str, Optional[List[Any]]] = {}
        hits = set()
        for fpath in changed:
            if fpath in oversize_set:
                if (
                    not _is_fleet_wide(s_clusters)
                    and fpath.strip("/").startswith("clusters/")
                    and not _target_file_matches_narrow_cluster(fpath, s_clusters)
                ):
                    continue
                exp_file = str(exp.get("file") or "").strip() if isinstance(exp, dict) else ""
                if exp_file and not match_glob(exp_file, fpath):
                    continue
                bname = Path(fpath).name
                path_matched = any(match_glob(g, fpath) for g in s_paths)
                exp_file_specific_matched = bool(
                    exp_file and exp_file not in OVERSIZE_WILDCARD_ALL_GLOBS and match_glob(exp_file, fpath)
                )
                is_lockfile = (
                    bname in LOCKFILE_NAMES
                    and not fpath.strip("/").startswith("clusters/")
                    and not path_matched
                    and not exp_file_specific_matched
                )
                res_yaml_matched = bool(
                    s_res
                    and fpath.lower().endswith((".yaml", ".yml"))
                    and not is_lockfile
                    and (_is_fleet_wide(s_clusters) or _target_file_matches_narrow_cluster(fpath, s_clusters))
                )
                if path_matched or exp_file_specific_matched or res_yaml_matched:
                    hits.add(fpath)
                continue
            if fpath in sup_for_rec:
                continue
            excl_globs = excl_for_rec.get(fpath, [])
            file_rids = new_resources.get(fpath, [])
            if excl_globs and changed.get(fpath) is not None:
                kept_docs, rem = filter_docs_excluding_resources(parsed_by_file.get(fpath), excl_globs)
                if not rem:
                    continue
                filtered_docs_by_file[fpath] = kept_docs
                file_rids = resources_in_docs(kept_docs)
            if (
                not _is_fleet_wide(s_clusters)
                and s_paths
                and fpath.strip("/").startswith("clusters/")
                and not _target_file_matches_narrow_cluster(fpath, s_clusters)
            ):
                pass
            elif any(match_glob(g, fpath) for g in s_paths):
                hits.add(fpath)
            for res_id in file_rids:
                if any(match_glob(g, res_id) for g in s_res):
                    hits.add(fpath)
        if not hits:
            continue
        verdict = "related"
        detail: List[Dict[str, Any]] = []
        oversize_hits = [p for p in sorted(hits) if p in oversize_set]
        if exp:
            present_files, eval_parsed_docs = prepare_guard_eval_inputs(
                exp, changed, hits, parsed_by_file, filtered_docs_by_file, oversize_set
            )
            detail = evaluate_guard(exp, present_files, s_res, parsed_docs=eval_parsed_docs)
            deleted = [
                p
                for p in sorted(hits)
                if p not in oversize_set and changed.get(p) is None and match_glob(str(exp["file"]), p)
            ]
            if any(not d["ok"] for d in detail) or deleted or oversize_hits:
                verdict = "violates"
                detail += [{"file": p, "actual": None, "ok": False, "deleted": True} for p in deleted]
                detail += [{"file": p, "actual": "<oversize>", "ok": False, "oversize": True} for p in oversize_hits]
            elif detail:
                verdict = "consistent"
        elif oversize_hits and guard:
            verdict = "violates"
            detail += [{"file": p, "actual": "<oversize>", "ok": False, "oversize": True} for p in oversize_hits]
        if verdict == "violates":
            raw_sev = str(guard.get("severity") or "warn")
            severity = "warn" if (raw_sev == "block" and status == "proposed") else raw_sev
        else:
            severity = "info"
        ev = meta.get("evidence") or {}
        findings.append({
            "id": rid,
            "type": str(meta.get("type") or ""),
            "status": status,
            "title": str(meta.get("title") or ""),
            "path": rec["path"],
            "verdict": verdict,
            "severity": severity,
            "files": sorted(hits),
            "guard": guard or None,
            "guard_results": detail,
            "pull_request": ev.get("pull_request"),
            "breaking_pr": ev.get("breaking_pr"),
            "incident": ev.get("incident"),
            "rejected_proposals": ev.get("rejected_proposals"),
            "supersedes": meta.get("supersedes"),
            "superseded_by": meta.get("superseded_by"),
            "body": rec["body"],
        })
    order = {"block": 0, "warn": 1, "info": 2}
    findings.sort(key=lambda f: (order.get(f["severity"], 3), f["id"]))
    verdict = (
        "block"
        if any(f["severity"] == "block" for f in findings)
        else "warn"
        if any(f["severity"] == "warn" for f in findings)
        else "ok"
    )
    return {
        "status": "found" if findings else "no_match",
        "verdict": verdict,
        "changed": sorted(changed),
        "findings": findings,
        "markdown": render_markdown(findings),
    }
