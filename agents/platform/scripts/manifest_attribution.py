"""Stamp kube-agents attribution keys on the Kubernetes objects a pull request writes.

`submit_suggestion.py submit` calls `stamp` on each changed file before it
records the change, so the keys come from this code and never from model text. The scheme
is in docs/designs/audit-logging-user-attribution.md, "Object attribution keys":

- a new object gets the label `app.kubernetes.io/created-by: kube-agents`;
- a new object that already has an `app.kubernetes.io/created-by` label, or
  a Config Connector object (whose labels can reach a Google Cloud resource,
  where a key cannot hold `.` or `/`), gets the annotation
  `attribution.kubeagents.x-k8s.io/assisted-by: kube-agents` instead;
- an existing object the change edits gets the annotation, unless its
  created-by label already says `kube-agents`.

Only top-level `metadata` is written, never a selector, a pod template or a
`volumeClaimTemplates` entry. The edits go through `fix_recipes/yaml_edit`, so
every other byte of the file stays as it was, and a file that module refuses
(Helm template markers, anchors, aliases, tags, flow-style metadata) is left
alone. So are documents that are not Kubernetes objects (no `apiVersion`,
`kind` and `metadata.name`), List objects, kustomization files, and the patch
files a kustomization file lists. A file whose identity fields (`apiVersion`,
`kind`, `metadata.name`, `metadata.namespace`) do not read as strings is
refused too. Nothing here removes or rewrites a key that is already there.

`KUBEAGENTS_GITOPS_ATTRIBUTION=false`, set in the PlatformAgent's
spec.deployment.env and forwarded to the shell sandbox, turns it off.
"""

from __future__ import annotations

import os
import re
from pathlib import PurePosixPath

import yaml

from fix_recipes import yaml_edit

ATTRIBUTION_VALUE = "kube-agents"
CREATED_BY_LABEL = "app.kubernetes.io/created-by"
# Outside the risk classifier's protected prefixes (`kubeagents.`,
# `kube-agents/`), and on its low-risk allowlist with this value
# (risk_classifier/k8s_rules.py, ATTRIBUTION_ANNOTATION).
ASSISTED_BY_ANNOTATION = "attribution.kubeagents.x-k8s.io/assisted-by"
# Config Connector copies metadata.labels to the Google Cloud resource.
CONFIG_CONNECTOR_GROUP_SUFFIX = ".cnrm.cloud.google.com"
KUSTOMIZE_GROUP = "kustomize.config.k8s.io"
KUSTOMIZATION_FILENAMES = frozenset({"kustomization.yaml", "kustomization.yml", "Kustomization"})
MANIFEST_SUFFIXES = (".yaml", ".yml")
LIST_KIND_SUFFIX = "List"
SWITCH_ENV = "KUBEAGENTS_GITOPS_ATTRIBUTION"
SWITCH_OFF = "false"
# yaml_edit's refusal for a key that is not there, which this module answers
# by adding the mapping that should hold it.
PATH_MISSING = "path-missing"
# A mapping nested one level under `metadata` is indented by the same step as
# `metadata`'s own keys.
NESTED_INDENT_FACTOR = 2
# The kustomization fields that list patch files: a patch carries its target's
# identity, and a key in it lands on the target object, new or not. Entries are
# a path string (`patchesStrategicMerge`) or a mapping holding `path`.
KUSTOMIZE_PATCH_FIELDS = ("patches", "patchesStrategicMerge", "patchesJson6902")
KUSTOMIZE_PATCH_PATH_KEY = "path"
# A plain scalar go-yaml v2 reads as a float (`08`, `1.`), beyond the YAML 1.1
# forms yaml_edit._NONSTRING_PLAIN names; go-yaml also drops `_` from numbers.
GO_YAML_FLOAT_PLAIN = re.compile(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?")
NUMBER_SEPARATOR = "_"
# An identity field that is not there, and one that is there but does not read
# as a string: the first makes a document something other than an object, the
# second makes its identity unknown.
MISSING = object()
UNREADABLE = object()
IDENTITY_FIELDS = (["apiVersion"], ["kind"], ["metadata", "name"])
NAMESPACE_FIELD = ["metadata", "namespace"]


def enabled() -> bool:
    """Whether this install stamps attribution keys: anything but "false" is on."""
    return os.environ.get(SWITCH_ENV, "").strip().lower() != SWITCH_OFF


def is_manifest_path(path: str) -> bool:
    """Whether `path` may hold plain Kubernetes manifests this module edits."""
    name = PurePosixPath(path).name
    return name.endswith(MANIFEST_SUFFIXES) and name not in KUSTOMIZATION_FILENAMES


def _scalar(text: str, index: int, path: list[str]) -> object:
    try:
        return yaml_edit.read_scalar(text, index, path)
    except yaml_edit.RefusedEdit:
        return None


def _string_at(root: yaml_edit.Node, lines: list[str], path: list[str]) -> object:
    """The string at `path`, MISSING when it is not there, or UNREADABLE when it is
    there and does not read as one string in every YAML reader."""
    try:
        node, _ = yaml_edit._walk(root, path)
    except yaml_edit.RefusedEdit as refused:
        return MISSING if refused.reason == PATH_MISSING else UNREADABLE
    if node is None:
        return MISSING
    if not isinstance(node, yaml_edit.Scalar):
        return UNREADABLE
    raw = lines[node.line][node.start : node.end]
    if node.style == "single":
        return raw[1:-1].replace("''", "'")
    if node.style == "double":
        body = raw[1:-1]
        return re.sub(r"\\(.)", r"\1", body) if yaml_edit._DOUBLE_READABLE.fullmatch(body) else UNREADABLE
    plain_numbers = (raw, raw.replace(NUMBER_SEPARATOR, ""))
    if any(yaml_edit._NONSTRING_PLAIN.match(v) for v in plain_numbers) or GO_YAML_FLOAT_PLAIN.fullmatch(raw):
        return UNREADABLE
    return raw


def _identity(root: yaml_edit.Node, lines: list[str]) -> object:
    """`(group, kind, namespace, name)` of the document `root`, None for a document
    this module leaves alone, or UNREADABLE when its identity cannot be read."""
    api_version, kind, name = (_string_at(root, lines, p) for p in IDENTITY_FIELDS)
    if MISSING in (api_version, kind, name):
        return None
    if UNREADABLE in (api_version, kind, name):
        return UNREADABLE
    if not (api_version and kind and name):
        return None
    group = api_version.rpartition("/")[0]
    if kind.endswith(LIST_KIND_SUFFIX) or group == KUSTOMIZE_GROUP:
        return None
    namespace = _string_at(root, lines, NAMESPACE_FIELD)
    if namespace is UNREADABLE:
        return UNREADABLE
    return group, kind, "" if namespace is MISSING else namespace, name


def _documents(text: str) -> list[tuple[tuple[str, str, str, str] | None, str]] | None:
    """`(identity, document text)` for each document, or None for a file yaml_edit
    refuses or one holding a document whose identity cannot be read."""
    lines = text.split("\n")
    try:
        spans = yaml_edit.document_spans(text)
        # Parses every document, not only the first: a file is edited only
        # when yaml_edit understands all of it.
        roots = [yaml_edit._Parser(lines, start, end).parse_document() for start, end in spans]
    except yaml_edit.RefusedEdit:
        return None
    identities = [_identity(root, lines) for root in roots]
    if UNREADABLE in identities:
        return None
    # Trailing blank lines are the file's, not the object's: an object moved to
    # the end of another file is the same object.
    return [(identity, "\n".join(lines[start:end]).rstrip()) for identity, (start, end) in zip(identities, spans)]


def kustomize_patch_paths(text: str) -> set[str] | None:
    """The file paths, as written, that the kustomization file `text` lists as
    patches; None for one that does not read as a kustomization."""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if document is None:
        return set()
    if not isinstance(document, dict):
        return None
    paths = set()
    for field in KUSTOMIZE_PATCH_FIELDS:
        entries = document.get(field) or []
        if not isinstance(entries, list):
            return None
        for entry in entries:
            if isinstance(entry, dict):
                entry = entry.get(KUSTOMIZE_PATCH_PATH_KEY)
            # A string holding a line break is an inline patch, not a path.
            if isinstance(entry, str) and "\n" not in entry:
                paths.add(entry)
    return paths


def _has_key(text: str, index: int, field: str, key: str) -> bool:
    """Whether `metadata.<field>` of document `index` holds `key`, whatever its value."""
    try:
        node, _ = yaml_edit._walk(yaml_edit._parse_target(text.split("\n"), index), ["metadata", field, key])
    except yaml_edit.RefusedEdit:
        return False
    return node is not None


def _set_metadata_key(text: str, index: int, field: str, key: str) -> str:
    """`text` with `metadata.<field>.<key>: kube-agents` added to document `index`.

    Adds the `<field>` mapping at the end of `metadata` when it is missing.
    Raises RefusedEdit when the key cannot be added exactly.
    """
    try:
        return yaml_edit.set_scalar(text, index, ["metadata", field, key], ATTRIBUTION_VALUE, create_missing_leaf=True)
    except yaml_edit.RefusedEdit as refused:
        if refused.reason != PATH_MISSING:
            raise
    lines = text.split("\n")
    metadata, _ = yaml_edit._walk(yaml_edit._parse_target(lines, index), ["metadata"])
    if not isinstance(metadata, yaml_edit.Mapping) or field in metadata.entries or metadata.ends_with_block_scalar:
        raise yaml_edit.RefusedEdit("not-block-metadata", f"metadata.{field} cannot be added")
    indent = " " * metadata.indent
    added = [f"{indent}{field}:", f"{indent * NESTED_INDENT_FACTOR}{key}: {ATTRIBUTION_VALUE}"]
    stamped = "\n".join(lines[: metadata.last_line + 1] + added + lines[metadata.last_line + 1 :])
    if yaml_edit.read_scalar(stamped, index, ["metadata", field, key]) != ATTRIBUTION_VALUE:
        raise yaml_edit.RefusedEdit("internal", f"metadata.{field}.{key} does not read back")
    return stamped


def stamp(text: str, existing: dict[tuple[str, str, str, str], str]) -> str:
    """`text` with each new or edited object attributed.

    `existing` maps the identity of each object the base revision declares in
    this file, and of each object the change moved here from another file, to
    its document text there. An object found
    there with the same text is unchanged and left alone; with other text it
    is edited; absent, it is new. A document whose key cannot be added exactly
    is left as it was.
    """
    for index, (identity, document) in enumerate(_documents(text) or []):
        if identity is None or existing.get(identity) == document:
            continue
        new = identity not in existing
        if _has_key(text, index, "annotations", ASSISTED_BY_ANNOTATION):
            continue
        has_created_by = _has_key(text, index, "labels", CREATED_BY_LABEL)
        # An object kube-agents created is attributed already, edited or not.
        if has_created_by and _scalar(text, index, ["metadata", "labels", CREATED_BY_LABEL]) == ATTRIBUTION_VALUE:
            continue
        if new and not has_created_by and not identity[0].endswith(CONFIG_CONNECTOR_GROUP_SUFFIX):
            field, key = "labels", CREATED_BY_LABEL
        else:
            field, key = "annotations", ASSISTED_BY_ANNOTATION
        try:
            text = _set_metadata_key(text, index, field, key)
        except yaml_edit.RefusedEdit:
            continue
    return text


def refuses(text: str) -> bool:
    """Whether yaml_edit refuses `text`, so its objects are unknown rather than absent."""
    return _documents(text) is None


def objects_in(text: str | None) -> dict[tuple[str, str, str, str], str]:
    """Identity to document text for every object `text` declares; {} for a file yaml_edit refuses."""
    if not text:
        return {}
    return {identity: document for identity, document in _documents(text) or [] if identity is not None}
