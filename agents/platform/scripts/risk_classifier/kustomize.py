"""Pure-Python, offline, fail-closed static Kustomize overlay renderer.

Resolves a strict static subset of Kustomize overlays directly from git tree
blobs in RAM (no disk checkout, no `kustomize`/`helm` binary execution, no
network, no plugins). Any unsupported directive, generator, transformer, remote
reference, symlink, path traversal, cycle, or ambiguity fails closed so the
caller preserves the raw unrendered files (`unsupported` + anti-masking).
"""

from __future__ import annotations

import copy
import json
import posixpath
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .k8s_rules import is_cluster_scoped_kind
from .parser import (
    MAX_FILE_BYTES,
    ManifestParseError,
    _StrictYAMLLoader,
    _check_json_limits,
    _decode_raw_utf8,
    _find_string_safety_violation,
    _inspect_decoded_value,
    _parse_json_float,
    _parse_json_int,
    _reject_duplicate_json_keys,
    _reject_json_constant,
    _scan_yaml_events,
    _split_api_version,
    has_template_syntax,
    parse_manifest_bytes,
)
from .types import CHANGE_ADDED, CHANGE_DELETED, CHANGE_MODIFIED, FileChange

KUSTOMIZATION_FILENAMES: tuple[str, ...] = ("kustomization.yaml", "kustomization.yml", "Kustomization")
_KUSTOMIZATION_FILENAMES_LOWER: frozenset[str] = frozenset(n.lower() for n in KUSTOMIZATION_FILENAMES)
_ALLOWED_API_VERSIONS: frozenset[str] = frozenset(
    {"kustomize.config.k8s.io/v1beta1", "kustomize.config.k8s.io/v1alpha1"}
)
_ALLOWED_TOP_KEYS: frozenset[str] = frozenset(
    {
        "apiVersion",
        "kind",
        "metadata",
        "resources",
        "bases",
        "namespace",
        "commonAnnotations",
        "images",
        "replicas",
        "patches",
        "patchesStrategicMerge",
        "patchesJson6902",
    }
)
_ALLOWED_IMAGE_KEYS: frozenset[str] = frozenset({"name", "newName", "newTag", "digest"})
_ALLOWED_REPLICA_KEYS: frozenset[str] = frozenset({"name", "count"})
_ALLOWED_PATCH_KEYS: frozenset[str] = frozenset({"path", "patch", "target", "options"})
_ALLOWED_TARGET_KEYS: frozenset[str] = frozenset({"group", "version", "kind", "name", "namespace"})
_REGULAR_FILE_MODES: frozenset[str] = frozenset({"100644", "100664"})
_MANIFEST_SUFFIXES: tuple[str, ...] = (".yaml", ".yml", ".json")

_WORKLOAD_POD_SPEC_KINDS: frozenset[str] = frozenset(
    {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob", "Pod", "ReplicationController"}
)
_SCALABLE_KINDS: frozenset[str] = frozenset(
    {"Deployment", "StatefulSet", "ReplicaSet", "ReplicationController"}
)
_SMP_MERGE_KEYS: dict[str, str] = {
    "containers": "name",
    "initContainers": "name",
    "ephemeralContainers": "name",
    "env": "name",
    "volumes": "name",
    "volumeMounts": "mountPath",
}

MAX_KUSTOMIZE_DEPTH = 8
MAX_KUSTOMIZE_FILES = 200
MAX_KUSTOMIZE_RESOURCES = 200
MAX_KUSTOMIZE_OVERLAYS = 50
MAX_EXTERNAL_KUSTOMIZATIONS = 200

_PURE_AGGREGATOR_KEYS: frozenset[str] = frozenset({"apiVersion", "kind", "metadata", "resources", "bases"})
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
_SYMLINK_OR_GITLINK_MODES: frozenset[str] = frozenset({"120000", "160000"})

_LITERAL_TARGET_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")
_INT_INDEX_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_REMOTE_REF_MARKERS: tuple[str, ...] = ("://", "::", "?ref=", "?timeout=", "?submodules=")


class _KustomizeUnsupported(Exception):
    """Raised internally when an overlay uses any feature outside the safe static subset."""


@dataclass(frozen=True)
class KustomizeRenderResult:
    """Result of rendering one Kustomize overlay directory at a single git revision."""

    kustomization_path: str
    rendered_bytes: bytes
    referenced_paths: frozenset[str]
    resource_count: int


def _is_kustomization_basename(path: str) -> bool:
    return posixpath.basename(path).lower() in _KUSTOMIZATION_FILENAMES_LOWER


def _validate_local_rel_path(base_dir: str, raw_ref: Any) -> str:
    """Resolve `raw_ref` relative to `base_dir` within the repo root; reject remote/traversal paths."""
    if not isinstance(raw_ref, str) or not raw_ref or raw_ref.strip() != raw_ref:
        raise _KustomizeUnsupported(f"invalid path reference {raw_ref!r}")
    if raw_ref.startswith("/") or "\\" in raw_ref or "\x00" in raw_ref:
        raise _KustomizeUnsupported(f"disallowed path syntax {raw_ref!r}")
    if _find_string_safety_violation(raw_ref, context="kustomize path") is not None:
        raise _KustomizeUnsupported(f"unsafe characters in path {raw_ref!r}")
    low = raw_ref.lower()
    if any(m in low for m in _REMOTE_REF_MARKERS) or low.startswith(("git@", "github.com/", "gitlab.com/")):
        raise _KustomizeUnsupported(f"remote kustomize reference {raw_ref!r} is not supported")
    joined = posixpath.join(base_dir, raw_ref) if base_dir else raw_ref
    norm = posixpath.normpath(joined)
    if norm in ("", "."):
        return ""
    if norm == ".." or norm.startswith("../") or norm.startswith("/"):
        raise _KustomizeUnsupported(f"path {raw_ref!r} escapes repository root")
    return norm


def _parse_strict_doc(raw: bytes, *, is_json: bool = False) -> Any:
    """Parse a single YAML 1.2 or JSON document with the hardened parser rules."""
    try:
        text = _decode_raw_utf8(raw)
    except ManifestParseError as exc:
        raise _KustomizeUnsupported(str(exc)) from exc
    if _find_string_safety_violation(text, context="kustomize") is not None:
        raise _KustomizeUnsupported("disallowed control or BiDi character")
    if has_template_syntax(text):
        raise _KustomizeUnsupported("unrendered template syntax")
    try:
        if is_json:
            doc = json.loads(
                text,
                object_pairs_hook=_reject_duplicate_json_keys,
                parse_constant=_reject_json_constant,
                parse_float=_parse_json_float,
                parse_int=_parse_json_int,
            )
            _check_json_limits(doc)
        else:
            _scan_yaml_events(text, max_docs=1)
            docs = list(yaml.load_all(text, Loader=_StrictYAMLLoader))
            non_null = [d for d in docs if d is not None]
            if len(non_null) != 1:
                raise _KustomizeUnsupported("expected exactly one YAML document")
            doc = non_null[0]
        dec_tmpl, str_err, _ = _inspect_decoded_value(doc)
        if dec_tmpl or str_err:
            raise _KustomizeUnsupported("template or unsafe string in decoded document")
    except (ManifestParseError, yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
        raise _KustomizeUnsupported(str(exc)) from exc
    return doc


def _resource_identity(obj: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    api_ver = obj.get("apiVersion")
    kind = obj.get("kind")
    meta = obj.get("metadata")
    if not isinstance(api_ver, str) or not isinstance(kind, str) or not isinstance(meta, Mapping):
        raise _KustomizeUnsupported("resource missing apiVersion/kind/metadata")
    name = meta.get("name")
    if not isinstance(name, str) or not name:
        raise _KustomizeUnsupported("resource missing metadata.name")
    ns = meta.get("namespace", "")
    if ns is None:
        ns = ""
    if not isinstance(ns, str):
        raise _KustomizeUnsupported("resource metadata.namespace must be a string")
    try:
        group, version = _split_api_version(api_ver)
    except ManifestParseError as exc:
        raise _KustomizeUnsupported(str(exc)) from exc
    return (group, version, kind, ns, name)


def _has_image_key_recursive(val: Any) -> bool:
    if isinstance(val, dict):
        if "image" in val and isinstance(val["image"], str):
            return True
        return any(_has_image_key_recursive(v) for v in val.values())
    if isinstance(val, list):
        return any(_has_image_key_recursive(v) for v in val)
    return False


def _contains_nested_patch_directive(val: Any, *, is_root: bool = False) -> bool:
    if isinstance(val, dict):
        for k, v in val.items():
            if k == "$patch" and not is_root:
                return True
            if _contains_nested_patch_directive(v, is_root=False):
                return True
        return False
    if isinstance(val, list):
        return any(_contains_nested_patch_directive(item, is_root=False) for item in val)
    return False


def _split_image_ref(image: str) -> tuple[str, str, str]:
    """Split `image` into `(name, tag, digest)` preserving registry ports."""
    digest = ""
    rest = image
    if "@" in rest:
        rest, digest = rest.split("@", 1)
    last_slash = rest.rfind("/")
    colon = rest.rfind(":")
    if colon > last_slash:
        return rest[:colon], rest[colon + 1 :], digest
    return rest, "", digest


def _rewrite_pod_spec_images(pod_spec: Any, rules: list[dict[str, str]]) -> None:
    if not isinstance(pod_spec, dict):
        return
    for list_key in ("containers", "initContainers", "ephemeralContainers"):
        containers = pod_spec.get(list_key)
        if not isinstance(containers, list):
            continue
        for c in containers:
            if not isinstance(c, dict) or not isinstance(c.get("image"), str):
                continue
            for rule in rules:
                orig_name, orig_tag, orig_digest = _split_image_ref(c["image"])
                if orig_name != rule["name"]:
                    continue
                target_name = rule.get("newName") or orig_name
                new_tag = rule.get("newTag", "")
                new_digest = rule.get("digest", "")
                if new_tag and new_digest:
                    c["image"] = f"{target_name}:{new_tag}@{new_digest}"
                elif new_digest:
                    c["image"] = f"{target_name}@{new_digest}"
                elif new_tag:
                    c["image"] = f"{target_name}:{new_tag}"
                elif orig_tag and orig_digest:
                    c["image"] = f"{target_name}:{orig_tag}@{orig_digest}"
                elif orig_digest:
                    c["image"] = f"{target_name}@{orig_digest}"
                elif orig_tag:
                    c["image"] = f"{target_name}:{orig_tag}"
                else:
                    c["image"] = target_name


def _apply_images(resources: list[dict[str, Any]], raw_images: Any) -> None:
    if not isinstance(raw_images, list):
        raise _KustomizeUnsupported("images must be a list")
    rules: list[dict[str, str]] = []
    for item in raw_images:
        if not isinstance(item, dict) or not set(item.keys()).issubset(_ALLOWED_IMAGE_KEYS):
            raise _KustomizeUnsupported("unsupported images entry")
        name = item.get("name")
        if not isinstance(name, str) or not name or "*" in name:
            raise _KustomizeUnsupported("unsupported image name or wildcard")
        base_name, tag_part, digest_part = _split_image_ref(name)
        if tag_part or digest_part or base_name != name:
            raise _KustomizeUnsupported(f"tagged or digested images.name {name!r} is not supported")
        rule: dict[str, str] = {"name": name}
        for key in ("newName", "newTag", "digest"):
            if key in item and item[key] is not None:
                val = item[key]
                if not isinstance(val, str) or not val:
                    raise _KustomizeUnsupported(f"images.{key} must be a non-empty string")
                rule[key] = val
        rules.append(rule)
    if not rules:
        return
    for obj in resources:
        kind = obj.get("kind")
        if kind == "Pod":
            _rewrite_pod_spec_images(obj.get("spec"), rules)
        elif kind == "CronJob":
            spec = obj.get("spec")
            jt = spec.get("jobTemplate") if isinstance(spec, dict) else None
            jtspec = jt.get("spec") if isinstance(jt, dict) else None
            tmpl = jtspec.get("template") if isinstance(jtspec, dict) else None
            if isinstance(tmpl, dict):
                _rewrite_pod_spec_images(tmpl.get("spec"), rules)
        elif kind in _WORKLOAD_POD_SPEC_KINDS:
            spec = obj.get("spec")
            tmpl = spec.get("template") if isinstance(spec, dict) else None
            if isinstance(tmpl, dict):
                _rewrite_pod_spec_images(tmpl.get("spec"), rules)
        elif _has_image_key_recursive(obj):
            raise _KustomizeUnsupported(f"images transformer cannot safely rewrite non-workload kind {kind!r}")


def _apply_replicas(resources: list[dict[str, Any]], raw_replicas: Any) -> None:
    if not isinstance(raw_replicas, list):
        raise _KustomizeUnsupported("replicas must be a list")
    for item in raw_replicas:
        if not isinstance(item, dict) or set(item.keys()) != _ALLOWED_REPLICA_KEYS:
            raise _KustomizeUnsupported("unsupported replicas entry")
        name = item["name"]
        count = item["count"]
        if not isinstance(name, str) or not name or isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise _KustomizeUnsupported("invalid replicas name or count")
        matched = 0
        for obj in resources:
            meta = obj.get("metadata")
            if not isinstance(meta, dict) or meta.get("name") != name:
                continue
            if obj.get("kind") in _SCALABLE_KINDS:
                spec = obj.get("spec")
                if not isinstance(spec, dict):
                    spec = {}
                    obj["spec"] = spec
                spec["replicas"] = count
                matched += 1
            else:
                spec = obj.get("spec")
                if isinstance(spec, dict) and "replicas" in spec:
                    raise _KustomizeUnsupported(
                        f"replicas target {name!r} has non-standard scalable kind {obj.get('kind')!r}"
                    )
        if matched == 0:
            raise _KustomizeUnsupported(f"replicas target {name!r} matched no scalable resources")


def _apply_namespace(resources: list[dict[str, Any]], ns: Any) -> None:
    if not isinstance(ns, str) or not _DNS_LABEL_RE.fullmatch(ns):
        raise _KustomizeUnsupported(f"invalid namespace {ns!r}")
    for obj in resources:
        group, _, kind, _, _ = _resource_identity(obj)
        if group == "" and kind == "Namespace":
            raise _KustomizeUnsupported("namespace transformer on Namespace resource is not supported")
        if not is_cluster_scoped_kind(group, kind):
            meta = obj.setdefault("metadata", {})
            if not isinstance(meta, dict):
                raise _KustomizeUnsupported("resource metadata is not a mapping")
            meta["namespace"] = ns
        if group == "rbac.authorization.k8s.io" and kind in ("RoleBinding", "ClusterRoleBinding"):
            subjects = obj.get("subjects")
            if isinstance(subjects, list):
                for subj in subjects:
                    if (
                        isinstance(subj, dict)
                        and subj.get("kind") == "ServiceAccount"
                        and subj.get("namespace") in (None, "", "default")
                    ):
                        subj["namespace"] = ns


def _apply_common_annotations(resources: list[dict[str, Any]], raw_annos: Any) -> None:
    if not isinstance(raw_annos, dict):
        raise _KustomizeUnsupported("commonAnnotations must be a mapping")
    annos: dict[str, str] = {}
    for k, v in raw_annos.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise _KustomizeUnsupported("commonAnnotations keys and values must be strings")
        annos[k] = v
    if not annos:
        return
    for obj in resources:
        meta = obj.setdefault("metadata", {})
        if not isinstance(meta, dict):
            raise _KustomizeUnsupported("resource metadata is not a mapping")
        existing = meta.setdefault("annotations", {})
        if not isinstance(existing, dict):
            raise _KustomizeUnsupported("resource metadata.annotations is not a mapping")
        existing.update(annos)
        kind = obj.get("kind")
        tmpl = None
        if kind == "CronJob":
            spec = obj.get("spec")
            jt = spec.get("jobTemplate") if isinstance(spec, dict) else None
            jtspec = jt.get("spec") if isinstance(jt, dict) else None
            tmpl = jtspec.get("template") if isinstance(jtspec, dict) else None
        elif kind in _WORKLOAD_POD_SPEC_KINDS and kind != "Pod":
            spec = obj.get("spec")
            tmpl = spec.get("template") if isinstance(spec, dict) else None
        if isinstance(tmpl, dict):
            tmeta = tmpl.setdefault("metadata", {})
            if isinstance(tmeta, dict):
                tannos = tmeta.setdefault("annotations", {})
                if isinstance(tannos, dict):
                    tannos.update(annos)


def _match_target(resources: list[dict[str, Any]], target: Any) -> list[int]:
    if not isinstance(target, dict) or not target or not set(target.keys()).issubset(_ALLOWED_TARGET_KEYS):
        raise _KustomizeUnsupported("unsupported patch target selector")
    for k, v in target.items():
        if not isinstance(v, str) or (k != "group" and not v):
            raise _KustomizeUnsupported(f"invalid patch target.{k}")
        if v and not _LITERAL_TARGET_RE.fullmatch(v):
            raise _KustomizeUnsupported(f"regex or non-literal patch target.{k}={v!r} is not supported")
    matched: list[int] = []
    for idx, obj in enumerate(resources):
        group, version, kind, ns, name = _resource_identity(obj)
        if "group" in target and group != target["group"]:
            continue
        if "version" in target and version != target["version"]:
            continue
        if "kind" in target and kind != target["kind"]:
            continue
        if "name" in target and name != target["name"]:
            continue
        if "namespace" in target and ns != target["namespace"]:
            continue
        matched.append(idx)
    if not matched:
        raise _KustomizeUnsupported("patch target matched no resources")
    return matched


def _merge_smp_list(key: str, base_list: list[Any], patch_list: list[Any]) -> list[Any]:
    merge_key = _SMP_MERGE_KEYS.get(key)
    if not patch_list:
        return copy.deepcopy(base_list) if merge_key else []
    if not base_list:
        return copy.deepcopy(patch_list)
    has_dicts = any(isinstance(x, dict) for x in base_list) or any(isinstance(x, dict) for x in patch_list)
    if not has_dicts:
        return copy.deepcopy(patch_list)
    if not merge_key:
        raise _KustomizeUnsupported(f"strategic merge of list-of-dicts under {key!r} is not supported")
    if not all(isinstance(x, dict) and isinstance(x.get(merge_key), str) for x in base_list):
        raise _KustomizeUnsupported(f"base list {key!r} missing string merge key {merge_key!r}")
    if not all(isinstance(x, dict) and isinstance(x.get(merge_key), str) for x in patch_list):
        raise _KustomizeUnsupported(f"patch list {key!r} missing string merge key {merge_key!r}")
    result = [copy.deepcopy(x) for x in base_list]
    index_by_key: dict[str, int] = {}
    for idx, item in enumerate(result):
        mk = item[merge_key]
        if mk in index_by_key:
            raise _KustomizeUnsupported(f"duplicate merge key {mk!r} in base list {key!r}")
        index_by_key[mk] = idx
    seen_patch_keys: set[str] = set()
    for p_item in patch_list:
        mk = p_item[merge_key]
        if mk in seen_patch_keys:
            raise _KustomizeUnsupported(f"duplicate merge key {mk!r} in patch list {key!r}")
        seen_patch_keys.add(mk)
        if mk in index_by_key:
            result[index_by_key[mk]] = _merge_smp_dict(result[index_by_key[mk]], p_item)
        else:
            result.append(copy.deepcopy(p_item))
    return result


def _merge_smp_dict(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, pv in patch.items():
        if pv is None:
            out.pop(k, None)
        elif isinstance(pv, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_smp_dict(out[k], pv)
        elif isinstance(pv, list) and isinstance(out.get(k), list):
            out[k] = _merge_smp_list(k, out[k], pv)
        else:
            out[k] = copy.deepcopy(pv)
    return out


def _apply_json6902_op(doc: dict[str, Any], op_obj: Any) -> None:
    if not isinstance(op_obj, dict):
        raise _KustomizeUnsupported("JSON 6902 operation must be a mapping")
    op = op_obj.get("op")
    path = op_obj.get("path")
    if op not in ("add", "replace", "remove") or not isinstance(path, str) or not path.startswith("/"):
        raise _KustomizeUnsupported(f"unsupported JSON 6902 op {op!r} or path {path!r}")
    expected_keys = {"op", "path"} if op == "remove" else {"op", "path", "value"}
    if set(op_obj.keys()) != expected_keys:
        raise _KustomizeUnsupported(f"unexpected keys in JSON 6902 {op!r} op")
    tokens = [tok.replace("~1", "/").replace("~0", "~") for tok in path[1:].split("/")]
    if not tokens:
        raise _KustomizeUnsupported("empty JSON Pointer path")
    cur: Any = doc
    for tok in tokens[:-1]:
        if isinstance(cur, dict):
            if tok not in cur:
                raise _KustomizeUnsupported(f"JSON Pointer parent {tok!r} not found")
            cur = cur[tok]
        elif isinstance(cur, list):
            if not _INT_INDEX_RE.fullmatch(tok):
                raise _KustomizeUnsupported(f"invalid list index {tok!r}")
            idx = int(tok)
            if idx >= len(cur):
                raise _KustomizeUnsupported(f"list index {idx} out of bounds")
            cur = cur[idx]
        else:
            raise _KustomizeUnsupported("cannot traverse scalar in JSON Pointer")
    leaf = tokens[-1]
    if isinstance(cur, dict):
        if op == "add":
            cur[leaf] = copy.deepcopy(op_obj["value"])
        elif op == "replace":
            if leaf not in cur:
                raise _KustomizeUnsupported(f"replace target {leaf!r} not found")
            cur[leaf] = copy.deepcopy(op_obj["value"])
        else:
            if leaf not in cur:
                raise _KustomizeUnsupported(f"remove target {leaf!r} not found")
            del cur[leaf]
    elif isinstance(cur, list):
        if op == "add" and leaf == "-":
            cur.append(copy.deepcopy(op_obj["value"]))
            return
        if not _INT_INDEX_RE.fullmatch(leaf):
            raise _KustomizeUnsupported(f"invalid list index {leaf!r}")
        idx = int(leaf)
        if op == "add":
            if idx > len(cur):
                raise _KustomizeUnsupported(f"add index {idx} out of bounds")
            cur.insert(idx, copy.deepcopy(op_obj["value"]))
        elif op == "replace":
            if idx >= len(cur):
                raise _KustomizeUnsupported(f"replace index {idx} out of bounds")
            cur[idx] = copy.deepcopy(op_obj["value"])
        else:
            if idx >= len(cur):
                raise _KustomizeUnsupported(f"remove index {idx} out of bounds")
            cur.pop(idx)
    else:
        raise _KustomizeUnsupported("cannot apply JSON Pointer to scalar")


def _apply_patch_doc(resources: list[dict[str, Any]], patch_doc: Any, target: Any) -> list[dict[str, Any]]:
    if isinstance(patch_doc, list):
        if target is None:
            raise _KustomizeUnsupported("JSON 6902 patch requires explicit target")
        indices = _match_target(resources, target)
        for idx in indices:
            orig_id = _resource_identity(resources[idx])
            updated = copy.deepcopy(resources[idx])
            for op_obj in patch_doc:
                _apply_json6902_op(updated, op_obj)
            if _resource_identity(updated) != orig_id:
                raise _KustomizeUnsupported("patch mutating resource identity or namespace is not supported")
            resources[idx] = updated
        return resources

    if not isinstance(patch_doc, dict):
        raise _KustomizeUnsupported("patch document must be a mapping or JSON 6902 list")

    is_root_delete = patch_doc.get("$patch") == "delete"
    if "$patch" in patch_doc and not is_root_delete:
        raise _KustomizeUnsupported(f"unsupported root $patch directive {patch_doc.get('$patch')!r}")
    if _contains_nested_patch_directive(patch_doc, is_root=True):
        raise _KustomizeUnsupported("nested $patch directive is not supported")

    if target is not None:
        indices = _match_target(resources, target)
    else:
        p_group, p_ver, p_kind, p_ns, p_name = _resource_identity(patch_doc)
        indices = [
            idx
            for idx, obj in enumerate(resources)
            if _resource_identity(obj)[:3] == (p_group, p_ver, p_kind)
            and _resource_identity(obj)[4] == p_name
            and (not p_ns or _resource_identity(obj)[3] == p_ns)
        ]
        if len(indices) != 1:
            raise _KustomizeUnsupported(f"strategic merge patch matched {len(indices)} resources (expected 1)")

    if is_root_delete:
        drop = set(indices)
        return [obj for idx, obj in enumerate(resources) if idx not in drop]

    for idx in indices:
        orig_id = _resource_identity(resources[idx])
        merged = _merge_smp_dict(resources[idx], patch_doc)
        if _resource_identity(merged) != orig_id:
            raise _KustomizeUnsupported("patch mutating resource identity or namespace is not supported")
        resources[idx] = merged
    return resources


class _GitTreeReader:
    """Bounded, symlink-safe git tree metadata + blob reader backed by `ls-tree` and `archive`."""

    def __init__(
        self,
        repo_dir: Path,
        rev: str,
        runner: Any,
        scratch_dir: Path,
        remaining_budget: list[int],
    ) -> None:
        self.repo_dir = repo_dir
        self.rev = rev
        self.runner = runner
        self.scratch_dir = scratch_dir
        self.remaining_budget = remaining_budget
        self._meta_cache: dict[str, tuple[str, str, int] | None] = {}
        self._blob_cache: dict[str, bytes] = {}
        self.files_read = 0

    def _run_ls_tree(self, paths: list[str]) -> dict[str, tuple[str, str, int]]:
        from .git_loader import _as_bytes, _run_git

        if not paths:
            return {}
        proc = _run_git(
            self.runner,
            self.repo_dir,
            "--literal-pathspecs",
            "ls-tree",
            "-l",
            "-z",
            self.rev,
            "--",
            *paths,
        )
        found: dict[str, tuple[str, str, int]] = {}
        raw = _as_bytes(proc.stdout)
        for rec in raw.split(b"\x00"):
            if not rec or b"\t" not in rec:
                continue
            meta_b, path_b = rec.split(b"\t", 1)
            parts = meta_b.decode("ascii", errors="replace").split()
            if len(parts) < 4:
                continue
            mode, obj_type, _, size_s = parts[0], parts[1], parts[2], parts[3]
            size = int(size_s) if size_s.isdigit() else 0
            try:
                p_str = path_b.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                continue
            found[p_str] = (mode, obj_type, size)
        return found

    def inspect(self, path: str) -> tuple[str, str, int] | None:
        if path in self._meta_cache:
            return self._meta_cache[path]
        found = self._run_ls_tree([path])
        entry = found.get(path)
        self._meta_cache[path] = entry
        return entry

    def find_kustomization_in_dir(self, directory: str) -> str | None:
        candidates = [
            posixpath.join(directory, name) if directory else name
            for name in KUSTOMIZATION_FILENAMES
        ]
        missing = [c for c in candidates if c not in self._meta_cache]
        if missing:
            found = self._run_ls_tree(missing)
            for cand in missing:
                self._meta_cache[cand] = found.get(cand)
        hits = [cand for cand in candidates if self._meta_cache.get(cand) is not None]
        if len(hits) > 1:
            raise _KustomizeUnsupported(f"multiple kustomization files in {directory or '.'!r}")
        if not hits:
            return None
        mode, obj_type, _ = self._meta_cache[hits[0]]  # type: ignore[misc]
        if obj_type != "blob" or mode not in _REGULAR_FILE_MODES:
            raise _KustomizeUnsupported(f"non-regular kustomization file {hits[0]!r} (mode {mode})")
        return hits[0]

    def read_regular_file(self, path: str, referenced_out: set[str]) -> bytes:
        from .git_loader import _read_blobs_via_archive

        if path in self._blob_cache:
            referenced_out.add(path)
            return self._blob_cache[path]
        if self.files_read >= MAX_KUSTOMIZE_FILES:
            raise _KustomizeUnsupported("exceeded maximum kustomize file read limit")
        meta = self.inspect(path)
        if meta is None:
            raise _KustomizeUnsupported(f"referenced file {path!r} not found")
        mode, obj_type, size = meta
        if obj_type != "blob" or mode not in _REGULAR_FILE_MODES:
            raise _KustomizeUnsupported(f"referenced path {path!r} is not a regular file (mode {mode})")
        if size > MAX_FILE_BYTES or size > self.remaining_budget[0]:
            raise _KustomizeUnsupported(f"referenced file {path!r} exceeds size budget")
        blobs, mismatch, oversized = _read_blobs_via_archive(
            self.runner,
            self.repo_dir,
            self.rev,
            [path],
            self.scratch_dir,
            expected_sizes={path: size},
            remaining_budget=self.remaining_budget,
        )
        if path in mismatch or path in oversized or path not in blobs or len(blobs[path]) != size:
            raise _KustomizeUnsupported(f"failed integrity check reading {path!r}")
        self.files_read += 1
        self._blob_cache[path] = blobs[path]
        referenced_out.add(path)
        return blobs[path]

    def list_kustomizations_and_specials(
        self,
    ) -> tuple[dict[str, tuple[str, str, int]], frozenset[str]]:
        """List all kustomization-named entries and symlink/gitlink paths in `self.rev`."""
        from .git_loader import _as_bytes, _run_git

        proc = _run_git(
            self.runner,
            self.repo_dir,
            "ls-tree",
            "-r",
            "-l",
            "-z",
            self.rev,
        )
        kustomizations: dict[str, tuple[str, str, int]] = {}
        specials: set[str] = set()
        raw = _as_bytes(proc.stdout)
        for rec in raw.split(b"\x00"):
            if not rec:
                continue
            if b"\t" not in rec:
                raise _KustomizeUnsupported("malformed ls-tree record while scanning kustomizations")
            meta_b, path_b = rec.split(b"\t", 1)
            parts = meta_b.decode("ascii", errors="replace").split()
            if len(parts) < 4:
                raise _KustomizeUnsupported("malformed ls-tree metadata while scanning kustomizations")
            mode, obj_type, _, size_s = parts[0], parts[1], parts[2], parts[3]
            size = int(size_s) if size_s.isdigit() else 0
            try:
                p_str = path_b.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise _KustomizeUnsupported("non-UTF-8 path in tree while scanning kustomizations") from exc
            if mode in _SYMLINK_OR_GITLINK_MODES or obj_type != "blob":
                specials.add(p_str)
            if _is_kustomization_basename(p_str):
                kustomizations[p_str] = (mode, obj_type, size)
                self._meta_cache[p_str] = (mode, obj_type, size)
        return kustomizations, frozenset(specials)

    def read_regular_files_batch(
        self,
        entries: dict[str, tuple[str, str, int]],
    ) -> dict[str, bytes]:
        """Batch-read regular blobs via one `git archive` call, honoring `MAX_FILE_BYTES` and budget."""
        from .git_loader import _read_blobs_via_archive

        result: dict[str, bytes] = {}
        to_fetch: list[str] = []
        expected_sizes: dict[str, int] = {}
        pending_bytes = 0
        for path, (mode, obj_type, size) in sorted(entries.items()):
            if obj_type != "blob" or mode not in _REGULAR_FILE_MODES:
                raise _KustomizeUnsupported(f"non-regular kustomization file {path!r} (mode {mode})")
            if path in self._blob_cache:
                result[path] = self._blob_cache[path]
                continue
            if size > MAX_FILE_BYTES or pending_bytes + size > self.remaining_budget[0]:
                raise _KustomizeUnsupported(f"kustomization file {path!r} exceeds size budget")
            pending_bytes += size
            to_fetch.append(path)
            expected_sizes[path] = size
        if to_fetch:
            blobs, mismatch, oversized = _read_blobs_via_archive(
                self.runner,
                self.repo_dir,
                self.rev,
                to_fetch,
                self.scratch_dir,
                expected_sizes=expected_sizes,
                remaining_budget=self.remaining_budget,
            )
            if mismatch or oversized:
                raise _KustomizeUnsupported("failed integrity check scanning external kustomizations")
            for path in to_fetch:
                raw = blobs.get(path)
                if raw is None or len(raw) != expected_sizes[path]:
                    raise _KustomizeUnsupported(f"missing or truncated kustomization blob {path!r}")
                self._blob_cache[path] = raw
                result[path] = raw
        return result


def _render_dir(
    reader: _GitTreeReader,
    overlay_dir: str,
    *,
    depth: int,
    visiting: set[str],
    referenced_out: set[str],
) -> tuple[str, list[dict[str, Any]]]:
    if depth > MAX_KUSTOMIZE_DEPTH:
        raise _KustomizeUnsupported("exceeded maximum kustomize recursion depth")
    if overlay_dir in visiting:
        raise _KustomizeUnsupported(f"kustomize cycle detected at {overlay_dir or '.'!r}")
    kust_path = reader.find_kustomization_in_dir(overlay_dir)
    if kust_path is None:
        raise _KustomizeUnsupported(f"no kustomization file in {overlay_dir or '.'!r}")

    visiting.add(overlay_dir)
    try:
        raw_kust = reader.read_regular_file(kust_path, referenced_out)
        doc = _parse_strict_doc(raw_kust, is_json=kust_path.lower().endswith(".json"))
        if not isinstance(doc, dict):
            raise _KustomizeUnsupported("kustomization document must be a mapping")
        unknown_keys = set(doc.keys()) - _ALLOWED_TOP_KEYS
        if unknown_keys:
            raise _KustomizeUnsupported(f"unsupported kustomize fields: {sorted(unknown_keys)}")
        api_ver = doc.get("apiVersion")
        if api_ver is not None and api_ver not in _ALLOWED_API_VERSIONS:
            raise _KustomizeUnsupported(f"unsupported kustomization apiVersion {api_ver!r}")
        kind = doc.get("kind")
        if kind is not None and kind != "Kustomization":
            raise _KustomizeUnsupported(f"unsupported kustomization kind {kind!r}")

        resources: list[dict[str, Any]] = []
        for list_field in ("bases", "resources"):
            if list_field not in doc or doc[list_field] is None:
                continue
            entries = doc[list_field]
            if not isinstance(entries, list):
                raise _KustomizeUnsupported(f"{list_field} must be a list")
            for entry in entries:
                target = _validate_local_rel_path(overlay_dir, entry)
                meta = reader.inspect(target) if target else ("040000", "tree", 0)
                if meta is None:
                    raise _KustomizeUnsupported(f"resource {entry!r} not found")
                mode, obj_type, _ = meta
                if obj_type == "tree":
                    _, child_res = _render_dir(
                        reader, target, depth=depth + 1, visiting=visiting, referenced_out=referenced_out
                    )
                    resources.extend(child_res)
                elif obj_type == "blob" and mode in _REGULAR_FILE_MODES:
                    if not target.lower().endswith(_MANIFEST_SUFFIXES):
                        raise _KustomizeUnsupported(f"non-manifest resource file {target!r}")
                    raw_res = reader.read_regular_file(target, referenced_out)
                    parsed = parse_manifest_bytes(
                        raw_res,
                        is_json=target.lower().endswith(".json"),
                        redact_secrets=False,
                    )
                    if parsed.error or parsed.is_template or parsed.is_kustomize or not parsed.is_k8s_manifest:
                        raise _KustomizeUnsupported(f"unrenderable resource file {target!r}")
                    for pr in parsed.resources:
                        resources.append(copy.deepcopy(pr.obj))
                else:
                    raise _KustomizeUnsupported(f"unsupported resource entry {target!r} (mode {mode})")
                if len(resources) > MAX_KUSTOMIZE_RESOURCES:
                    raise _KustomizeUnsupported("exceeded maximum rendered resource count")

        seen_ids: set[tuple[str, str, str, str, str]] = set()
        for obj in resources:
            rid = _resource_identity(obj)
            if rid in seen_ids:
                raise _KustomizeUnsupported(f"duplicate resource identity {rid}")
            seen_ids.add(rid)

        # Match upstream Kustomize builtin transformer order:
        # patchesStrategicMerge -> patches -> namespace -> commonAnnotations -> patchesJson6902 -> replicas -> images
        if doc.get("patchesStrategicMerge") is not None:
            psm = doc["patchesStrategicMerge"]
            if not isinstance(psm, list):
                raise _KustomizeUnsupported("patchesStrategicMerge must be a list")
            for item in psm:
                if not isinstance(item, str) or not item.strip():
                    raise _KustomizeUnsupported("patchesStrategicMerge entry must be a string")
                if "\n" in item:
                    pdoc = _parse_strict_doc(item.encode("utf-8"))
                else:
                    ppath = _validate_local_rel_path(overlay_dir, item)
                    pdoc = _parse_strict_doc(
                        reader.read_regular_file(ppath, referenced_out), is_json=ppath.lower().endswith(".json")
                    )
                resources = _apply_patch_doc(resources, pdoc, None)

        if doc.get("patches") is not None:
            patches = doc["patches"]
            if not isinstance(patches, list):
                raise _KustomizeUnsupported("patches must be a list")
            for item in patches:
                if isinstance(item, str):
                    ppath = _validate_local_rel_path(overlay_dir, item)
                    pdoc = _parse_strict_doc(
                        reader.read_regular_file(ppath, referenced_out), is_json=ppath.lower().endswith(".json")
                    )
                    resources = _apply_patch_doc(resources, pdoc, None)
                elif isinstance(item, dict):
                    if not set(item.keys()).issubset(_ALLOWED_PATCH_KEYS) or item.get("options"):
                        raise _KustomizeUnsupported("unsupported patches entry or options")
                    has_path, has_patch = "path" in item, "patch" in item
                    if has_path == has_patch:
                        raise _KustomizeUnsupported("patches entry requires exactly one of path or patch")
                    if has_path:
                        ppath = _validate_local_rel_path(overlay_dir, item["path"])
                        pdoc = _parse_strict_doc(
                            reader.read_regular_file(ppath, referenced_out), is_json=ppath.lower().endswith(".json")
                        )
                    else:
                        if not isinstance(item["patch"], str):
                            raise _KustomizeUnsupported("inline patch must be a string")
                        pdoc = _parse_strict_doc(item["patch"].encode("utf-8"))
                    resources = _apply_patch_doc(resources, pdoc, item.get("target"))
                else:
                    raise _KustomizeUnsupported("unsupported patches item type")

        if doc.get("namespace") is not None:
            _apply_namespace(resources, doc["namespace"])
        if doc.get("commonAnnotations") is not None:
            _apply_common_annotations(resources, doc["commonAnnotations"])

        if doc.get("patchesJson6902") is not None:
            pj = doc["patchesJson6902"]
            if not isinstance(pj, list):
                raise _KustomizeUnsupported("patchesJson6902 must be a list")
            for item in pj:
                if not isinstance(item, dict) or not set(item.keys()).issubset(_ALLOWED_PATCH_KEYS):
                    raise _KustomizeUnsupported("unsupported patchesJson6902 entry")
                if item.get("options"):
                    raise _KustomizeUnsupported("patch options are not supported")
                has_path, has_patch = "path" in item, "patch" in item
                if has_path == has_patch or "target" not in item:
                    raise _KustomizeUnsupported("patchesJson6902 requires target and exactly one of path/patch")
                if has_path:
                    ppath = _validate_local_rel_path(overlay_dir, item["path"])
                    pdoc = _parse_strict_doc(
                        reader.read_regular_file(ppath, referenced_out), is_json=ppath.lower().endswith(".json")
                    )
                else:
                    if not isinstance(item["patch"], str):
                        raise _KustomizeUnsupported("inline patch must be a string")
                    pdoc = _parse_strict_doc(item["patch"].encode("utf-8"))
                resources = _apply_patch_doc(resources, pdoc, item["target"])

        if doc.get("replicas") is not None:
            _apply_replicas(resources, doc["replicas"])
        if doc.get("images") is not None:
            _apply_images(resources, doc["images"])

        return kust_path, resources
    finally:
        visiting.discard(overlay_dir)


def _serialize_rendered_resources(resources: list[dict[str, Any]]) -> bytes:
    if not resources:
        return b""
    ordered = sorted(resources, key=lambda o: _resource_identity(o))
    chunks = [json.dumps(obj, sort_keys=True, ensure_ascii=False) for obj in ordered]
    payload = ("---\n" + "\n---\n".join(chunks) + "\n").encode("utf-8")
    if len(payload) > MAX_FILE_BYTES:
        raise _KustomizeUnsupported("rendered overlay exceeds MAX_FILE_BYTES")
    return payload


def _render_overlay_at_rev(reader: _GitTreeReader, overlay_dir: str) -> KustomizeRenderResult | None:
    """Render `overlay_dir` via `reader`; return `None` if no kustomization exists, raise on unsupported."""
    kust_path = reader.find_kustomization_in_dir(overlay_dir)
    if kust_path is None:
        return None
    referenced: set[str] = set()
    kust_path, resources = _render_dir(reader, overlay_dir, depth=0, visiting=set(), referenced_out=referenced)
    rendered_bytes = _serialize_rendered_resources(resources)
    return KustomizeRenderResult(
        kustomization_path=kust_path,
        rendered_bytes=rendered_bytes,
        referenced_paths=frozenset(referenced),
        resource_count=len(resources),
    )


def _is_under_dir(path: str, directory: str) -> bool:
    if not directory:
        return True
    return path == directory or path.startswith(directory + "/")


def _has_closer_candidate_dir(path: str, overlay_dir: str, candidate_dirs: list[str]) -> bool:
    return any(
        other != overlay_dir and _is_under_dir(other, overlay_dir) and _is_under_dir(path, other)
        for other in candidate_dirs
    )


def _path_boundary_sig(path: str) -> tuple[bool, str, str]:
    from .classifier import _cluster_from_path, _is_production_path, _sync_root

    return (_is_production_path(path), _cluster_from_path(path).lower(), _sync_root(path))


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
        if _is_critical_governance_path(norm) or _is_supply_chain_path(norm) or _is_terraform_path(norm):
            return False
    if fc.after and _scan_raw_blob_secrets(fc.after, fc.path, is_binary=fc.is_binary):
        return False
    return True


def _discover_candidate_overlay_dirs(
    base_reader: _GitTreeReader,
    head_reader: _GitTreeReader,
    raw_changes: list[FileChange],
) -> list[str]:
    """Find ancestor directories of changed files that contain a kustomization at base or head."""
    ancestor_dirs: set[str] = set()
    for fc in raw_changes:
        for p in (fc.path, fc.old_path):
            if not p or "\x00" in p:
                continue
            cur = posixpath.dirname(p)
            while True:
                ancestor_dirs.add(cur)
                if not cur:
                    break
                cur = posixpath.dirname(cur)
    if not ancestor_dirs:
        return []
    candidate_paths: list[str] = []
    for d in sorted(ancestor_dirs):
        for name in KUSTOMIZATION_FILENAMES:
            candidate_paths.append(posixpath.join(d, name) if d else name)
    candidate_set = frozenset(candidate_paths)

    found_dirs: set[str] = set()
    for reader in (base_reader, head_reader):
        for start in range(0, len(candidate_paths), 200):
            chunk = candidate_paths[start : start + 200]
            hits = reader._run_ls_tree(chunk)
            for cand in chunk:
                reader._meta_cache[cand] = hits.get(cand)
            for hit_path in hits:
                if hit_path in candidate_set:
                    found_dirs.add(posixpath.dirname(hit_path))
    ordered = sorted(found_dirs, key=lambda d: (0 if not d else d.count("/") + 1, d))
    return ordered[:MAX_KUSTOMIZE_OVERLAYS]


@dataclass(frozen=True)
class _ParsedKustomization:
    """Summary of a kustomization file scanned for external-consumer detection."""

    path: str
    directory: str
    local_refs: frozenset[str]
    is_pure_aggregator_shape: bool


@dataclass
class _PendingRender:
    """Candidate rendered overlay awaiting external-consumer verification before consumption."""

    overlay_dir: str
    kust_path: str
    base_res: KustomizeRenderResult | None
    head_res: KustomizeRenderResult | None
    referenced: set[str]
    matched_indices: list[int]


def _path_hits_special(path: str, special_paths: frozenset[str]) -> bool:
    """Whether `path` or any of its ancestor directories is a symlink or gitlink."""
    if not special_paths or not path:
        return False
    cur = path
    while cur:
        if cur in special_paths:
            return True
        cur = posixpath.dirname(cur)
    return False


def _has_pure_aggregator_shape(doc: Mapping[str, Any]) -> bool:
    """Whether `doc` is strictly a pass-through `resources`/`bases` aggregator with no mutations."""
    if not set(doc.keys()).issubset(_PURE_AGGREGATOR_KEYS):
        return False
    api_ver = doc.get("apiVersion")
    if api_ver is not None and api_ver not in _ALLOWED_API_VERSIONS:
        return False
    kind = doc.get("kind")
    if kind is not None and kind != "Kustomization":
        return False
    for field in ("resources", "bases"):
        entries = doc.get(field)
        if entries is None:
            continue
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            return False
    return True


def _collect_local_refs_from_value(base_dir: str, value: Any, out: set[str]) -> None:
    """Recursively resolve relative string scalars under `base_dir`; raise on unsafe syntax."""
    if isinstance(value, str):
        if "\x00" in value:
            raise _KustomizeUnsupported("NUL byte in external kustomization scalar")
        stripped = value.strip()
        if not stripped or "\n" in stripped or "\r" in stripped:
            return
        candidates = [stripped]
        if "=" in stripped:
            _, rhs_first = stripped.split("=", 1)
            _, rhs_last = stripped.rsplit("=", 1)
            for rhs in (rhs_first.strip(), rhs_last.strip()):
                if rhs and rhs not in candidates:
                    candidates.append(rhs)
        for raw_cand in candidates:
            cand = raw_cand.replace("\\", "/")
            low = cand.lower()
            if low.startswith("file://"):
                raise _KustomizeUnsupported("file:// reference in external kustomization")
            if "://" in cand or "::" in cand or low.startswith(("git@", "github.com/", "gitlab.com/")):
                continue
            if cand.startswith("/"):
                continue
            variants = [cand]
            if "?" in cand:
                head_part = cand.split("?", 1)[0].strip()
                if head_part:
                    variants.append(head_part)
            for variant in variants:
                joined = posixpath.join(base_dir, variant) if base_dir else variant
                norm = posixpath.normpath(joined)
                if norm == ".":
                    out.add("")
                elif norm != ".." and not norm.startswith("../") and not norm.startswith("/"):
                    out.add(norm)
    elif isinstance(value, list):
        for item in value:
            _collect_local_refs_from_value(base_dir, item, out)
    elif isinstance(value, Mapping):
        for v in value.values():
            _collect_local_refs_from_value(base_dir, v, out)


def _scan_tree_kustomizations(
    reader: _GitTreeReader,
    *,
    extra_allowed: int,
) -> list[_ParsedKustomization]:
    """Enumerate and strictly parse every kustomization file in `reader.rev` (fail closed)."""
    entries, specials = reader.list_kustomizations_and_specials()
    if len(entries) > MAX_EXTERNAL_KUSTOMIZATIONS + extra_allowed:
        raise _KustomizeUnsupported("too many kustomization files in tree to prove no external consumer")
    blobs = reader.read_regular_files_batch(entries)
    parsed: list[_ParsedKustomization] = []
    for path in sorted(entries):
        directory = posixpath.dirname(path)
        doc = _parse_strict_doc(blobs[path], is_json=path.lower().endswith(".json"))
        if not isinstance(doc, dict):
            raise _KustomizeUnsupported(f"external kustomization {path!r} must be a mapping")
        refs: set[str] = set()
        for key, val in doc.items():
            if key in _NON_PATH_TOP_KEYS:
                continue
            _collect_local_refs_from_value(directory, val, refs)
        for ref in refs:
            if _path_hits_special(ref, specials):
                raise _KustomizeUnsupported(
                    f"external kustomization {path!r} references symlink or gitlink {ref!r}"
                )
        parsed.append(
            _ParsedKustomization(
                path=path,
                directory=directory,
                local_refs=frozenset(refs),
                is_pure_aggregator_shape=_has_pure_aggregator_shape(doc),
            )
        )
    return parsed


def _is_exempt_parent_aggregator(
    other: _ParsedKustomization,
    ref: str,
    *,
    overlay_dir: str,
    kust_path: str,
    has_overlay_at_rev: bool,
) -> bool:
    """Allow an untouched, pure ancestor aggregator referencing only `overlay_dir` itself."""
    if not has_overlay_at_rev or not other.is_pure_aggregator_shape:
        return False
    if ref != overlay_dir or other.directory == overlay_dir or not _is_under_dir(overlay_dir, other.directory):
        return False
    other_prod, other_cluster, other_sync = _path_boundary_sig(other.path)
    ov_prod, ov_cluster, ov_sync = _path_boundary_sig(kust_path)
    if other_prod and not ov_prod:
        return False
    if other_cluster and other_cluster != ov_cluster:
        return False
    if other_sync and other_sync != ov_sync:
        return False
    return True


def _has_external_consumer(
    target_path: str,
    *,
    overlay_dir: str,
    kust_path: str,
    has_overlay_at_rev: bool,
    tree_kustomizations: list[_ParsedKustomization],
    active_dirs: frozenset[str],
) -> bool:
    """Whether any unrendered kustomization in `tree_kustomizations` references `target_path`."""
    for other in tree_kustomizations:
        if other.directory in active_dirs:
            continue
        for ref in other.local_refs:
            if ref == target_path or _is_under_dir(target_path, ref):
                if _is_exempt_parent_aggregator(
                    other,
                    ref,
                    overlay_dir=overlay_dir,
                    kust_path=kust_path,
                    has_overlay_at_rev=has_overlay_at_rev,
                ):
                    continue
                return True
    return False


def _filter_externally_consumed(
    pending: list[_PendingRender],
    raw_changes: list[FileChange],
    base_reader: _GitTreeReader,
    head_reader: _GitTreeReader,
) -> list[_PendingRender]:
    """Drop raw-file consumptions referenced by any unrendered kustomization (fail closed)."""
    if not pending:
        return []
    base_kustomizations = _scan_tree_kustomizations(base_reader, extra_allowed=len(pending))
    head_kustomizations = _scan_tree_kustomizations(head_reader, extra_allowed=len(pending))

    surviving = list(pending)
    while surviving:
        active_dirs = frozenset(item.overlay_dir for item in surviving)
        next_surviving: list[_PendingRender] = []
        dropped_any = False
        for item in surviving:
            kept: list[int] = []
            for idx in item.matched_indices:
                fc = raw_changes[idx]
                before_path = fc.old_path or fc.path
                check_before = not (fc.change_type == CHANGE_ADDED and not fc.old_path)
                check_after = fc.change_type != CHANGE_DELETED
                blocked_before = check_before and _has_external_consumer(
                    before_path,
                    overlay_dir=item.overlay_dir,
                    kust_path=item.kust_path,
                    has_overlay_at_rev=item.base_res is not None,
                    tree_kustomizations=base_kustomizations,
                    active_dirs=active_dirs,
                )
                blocked_after = check_after and _has_external_consumer(
                    fc.path,
                    overlay_dir=item.overlay_dir,
                    kust_path=item.kust_path,
                    has_overlay_at_rev=item.head_res is not None,
                    tree_kustomizations=head_kustomizations,
                    active_dirs=active_dirs,
                )
                if not blocked_before and not blocked_after:
                    kept.append(idx)
            if kept:
                item.matched_indices = kept
                next_surviving.append(item)
            else:
                dropped_any = True
        surviving = next_surviving
        if not dropped_any:
            break
    return surviving


def resolve_kustomize_changes(
    repo_dir: Path,
    base_rev: str,
    head_rev: str,
    raw_changes: list[FileChange],
    *,
    runner: Any,
    scratch_dir: Path,
    remaining_budget: list[int],
    out_referenced_paths: set[str] | None = None,
) -> list[FileChange]:
    """Replace safely rendered Kustomize overlay file changes with canonical rendered diffs.

    Fails closed per overlay: any unsupported Kustomize feature, remote base,
    symlink, traversal, governance/supply-chain/secret hit, cross-boundary
    aggregation, executable file, unreferenced file, or file referenced by a
    kustomization outside the rendered set leaves the raw `FileChange` intact
    for `classify_changes`.
    """
    from .classifier import _is_unrendered_package_path

    if not raw_changes:
        return raw_changes
    base_reader = _GitTreeReader(repo_dir, base_rev, runner, scratch_dir, remaining_budget)
    head_reader = _GitTreeReader(repo_dir, head_rev, runner, scratch_dir, remaining_budget)
    try:
        candidate_dirs = _discover_candidate_overlay_dirs(base_reader, head_reader, raw_changes)
    except (_KustomizeUnsupported, ValueError, TimeoutError, subprocess.CalledProcessError):
        return raw_changes
    if not candidate_dirs:
        return raw_changes

    claimed_indices: set[int] = set()
    pending_renders: list[_PendingRender] = []

    for overlay_dir in candidate_dirs:
        already_claimed_kust = any(
            idx in claimed_indices
            and _is_kustomization_basename(raw_changes[idx].path)
            and posixpath.dirname(raw_changes[idx].path) == overlay_dir
            for idx in range(len(raw_changes))
        )
        if already_claimed_kust:
            continue

        kust_touched = any(
            (_is_kustomization_basename(fc.path) and posixpath.dirname(fc.path) == overlay_dir)
            or (
                bool(fc.old_path)
                and _is_kustomization_basename(fc.old_path)
                and posixpath.dirname(fc.old_path) == overlay_dir
            )
            for fc in raw_changes
        )
        kust_unsafe = any(
            (not _is_clean_consumable_change(fc))
            and (
                (_is_kustomization_basename(fc.path) and posixpath.dirname(fc.path) == overlay_dir)
                or (
                    bool(fc.old_path)
                    and _is_kustomization_basename(fc.old_path)
                    and posixpath.dirname(fc.old_path) == overlay_dir
                )
            )
            for fc in raw_changes
        )
        if kust_unsafe:
            continue

        try:
            base_res = _render_overlay_at_rev(base_reader, overlay_dir)
            head_res = _render_overlay_at_rev(head_reader, overlay_dir)
        except (_KustomizeUnsupported, ValueError, TimeoutError, subprocess.CalledProcessError):
            continue

        if base_res is None and head_res is None:
            continue
        if (base_res is None or base_res.resource_count == 0) and (head_res is None or head_res.resource_count == 0):
            continue

        kust_path = head_res.kustomization_path if head_res is not None else base_res.kustomization_path  # type: ignore[union-attr]
        kust_sig = _path_boundary_sig(kust_path)
        base_referenced: set[str] = set(base_res.referenced_paths) if base_res is not None else set()
        head_referenced: set[str] = set(head_res.referenced_paths) if head_res is not None else set()
        referenced: set[str] = base_referenced | head_referenced

        # Refuse parent/root aggregation that would strip child prod/cluster/sync-root path context
        if any(
            _is_under_dir(ref_p, overlay_dir) and _path_boundary_sig(ref_p) != kust_sig
            for ref_p in referenced
        ):
            continue

        matched_indices: list[int] = []
        for idx, fc in enumerate(raw_changes):
            if idx in claimed_indices:
                continue
            if not _is_clean_consumable_change(fc):
                continue
            # Do not let an untouched kustomization.yaml swallow edits to a plain manifest outside overlays/patches,
            # nor steal a child overlay's kustomization/files from its own closer kustomization directory.
            if not kust_touched:
                if not _is_unrendered_package_path(fc.path):
                    continue
                if (
                    _has_closer_candidate_dir(fc.path, overlay_dir, candidate_dirs)
                    or (_is_kustomization_basename(fc.path) and posixpath.dirname(fc.path) != overlay_dir)
                    or (
                        bool(fc.old_path)
                        and (
                            _has_closer_candidate_dir(fc.old_path, overlay_dir, candidate_dirs)
                            or (_is_kustomization_basename(fc.old_path) and posixpath.dirname(fc.old_path) != overlay_dir)
                        )
                    )
                ):
                    continue
            before_path = fc.old_path or fc.path
            before_ok = (fc.change_type == CHANGE_ADDED and not fc.old_path) or (
                _is_under_dir(before_path, overlay_dir) and before_path in base_referenced
            )
            after_ok = fc.change_type == CHANGE_DELETED or (
                _is_under_dir(fc.path, overlay_dir) and fc.path in head_referenced
            )
            if before_ok and after_ok:
                matched_indices.append(idx)

        if not matched_indices:
            continue

        claimed_indices.update(matched_indices)
        pending_renders.append(
            _PendingRender(
                overlay_dir=overlay_dir,
                kust_path=kust_path,
                base_res=base_res,
                head_res=head_res,
                referenced=referenced,
                matched_indices=matched_indices,
            )
        )

    if not pending_renders:
        return raw_changes

    try:
        verified_renders = _filter_externally_consumed(pending_renders, raw_changes, base_reader, head_reader)
    except (_KustomizeUnsupported, ValueError, TimeoutError, subprocess.CalledProcessError):
        return raw_changes

    if not verified_renders:
        return raw_changes

    consumed_indices: set[int] = set()
    rendered_changes: list[FileChange] = []
    for item in verified_renders:
        consumed_indices.update(item.matched_indices)
        if out_referenced_paths is not None:
            out_referenced_paths.update(item.referenced)
        if item.base_res is None:
            ctype = CHANGE_ADDED
        elif item.head_res is None:
            ctype = CHANGE_DELETED
        else:
            ctype = CHANGE_MODIFIED
        rendered_changes.append(
            FileChange(
                path=item.kust_path,
                change_type=ctype,
                before=item.base_res.rendered_bytes if item.base_res is not None else None,
                after=item.head_res.rendered_bytes if item.head_res is not None else None,
                before_mode="100644" if item.base_res is not None else "",
                after_mode="100644" if item.head_res is not None else "",
                rendered=True,
            )
        )

    remaining = [fc for idx, fc in enumerate(raw_changes) if idx not in consumed_indices]
    return remaining + rendered_changes
