#!/usr/bin/env python3
"""List the Config Connector CRD fields that may hold Compute Engine instance metadata.

kube-proxy redacts instance metadata (the key/value metadata set on VMs,
startup scripts included) in reads of the Config Connector kinds that hold it
(docs/designs/config-connector-node-metadata.md). Its kinds table was taken from a review of every CRD in one Config Connector commit,
recorded in k8s-api-proxy/pkg/k8sapiproxy/testdata/kcc-instance-metadata.json:
the kinds and paths that hold it, and every other candidate field the review
judged not to.

To review a newer Config Connector, check out its repository
(GoogleCloudPlatform/k8s-config-connector) and run:

    python3 hack/kcc-instance-metadata-sweep.py <checkout>/config/crds/resources \\
        --check k8s-api-proxy/pkg/k8sapiproxy/testdata/kcc-instance-metadata.json

It prints each candidate field the record doesn't account for, each
difference in the record's "uncovered_kinds" (below), each path of the record's
kinds whose CRD schema isn't the shape the record gives it (map, pairs, string,
or strings: a list of scripts), and each of those kinds whose CRD names it by a
word the broker doesn't derive; it exits 1 if there are any. Judge each one: a field that holds VM metadata goes into the
kinds table (kccMetadataKinds in nodemetadata.go) and the record's "kinds";
any other goes into "reviewed_not_instance_metadata", with a line in
"notes" saying why. Then set "kcc_commit" to
the commit read, and "uncovered_kinds" to what --uncovered prints. Without
--check or --uncovered it prints every candidate, one per line: kind, group,
version, path, shape.

"uncovered_kinds" lists every other kind in the groups the table covers, each
with its plural and short names. The broker's kubectl reads a word in one of
those groups as one of the table's kinds unless it names one of these, so a
kind Config Connector adds to such a group is treated as covered until it's
reviewed.

A candidate is a schema property, at any depth of any served version, whose
name is `metadata` (other than the object's own), ends in `metadata`
(`instanceMetadata`), starts with `metadataFrom`, contains `startup`, has `script` as a word of its camelCase name, or is
`instanceTemplate` or `gceClusterConfig`. CRD files are read as data and nothing in them runs.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any, Iterator

import yaml

CANDIDATE = re.compile(
    r"(?i)^(metadata|.*metadata|metadataStartupScript|.*startup.*|instanceTemplate|gceClusterConfig|metadataFrom.*)$"
)
# `script` as a word of a camelCase name (`script`, `scriptPath`, `prologBashScripts`), so not
# `description` or `transcript`.
SCRIPT_WORD = re.compile(r"^(script|.*Script)")
GROUP_SUFFIX = ".cnrm.cloud.google.com"
LIST_STEP = "[]"


def shape(schema: dict[str, Any]) -> str:
    """A short description of a property's schema type."""
    kind = schema.get("type")
    if kind == "array":
        items = schema.get("items") or {}
        if items.get("type") == "object" and "properties" in items:
            return "list[{%s}]" % ",".join(items["properties"])
        return "list[%s]" % items.get("type")
    if kind == "object":
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict):
            return "map[string]%s" % extra.get("type")
        if "properties" in schema:
            return "object{%s}" % ",".join(schema["properties"])
        return "object"
    return str(kind)


def candidates(schema: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """(path, shape) of each candidate property under schema, depth first."""
    if not isinstance(schema, dict):
        return
    for name, child in (schema.get("properties") or {}).items():
        at = f"{path}.{name}" if path else name
        if (CANDIDATE.match(name) or SCRIPT_WORD.match(name)) and at != "metadata":
            yield at, shape(child)
        yield from candidates(child, at)
    if isinstance(schema.get("items"), dict):
        yield from candidates(schema["items"], path + LIST_STEP)
    if isinstance(schema.get("additionalProperties"), dict):
        yield from candidates(schema["additionalProperties"], path + "{}")


def sweep(crd_dir: Path) -> list[tuple[str, str, str, str, str]]:
    """(kind, group, version, path, shape) of every candidate in the served versions of crd_dir's CRDs."""
    found = []
    for crd_file in sorted(crd_dir.glob("*.yaml")):
        for doc in yaml.safe_load_all(crd_file.read_text(encoding="utf-8")):
            if not isinstance(doc, dict) or doc.get("kind") != "CustomResourceDefinition":
                continue
            spec = doc["spec"]
            for version in spec.get("versions") or []:
                if not version.get("served"):
                    continue
                schema = (version.get("schema") or {}).get("openAPIV3Schema") or {}
                for path, kind_shape in candidates(schema):
                    found.append((spec["names"]["kind"], spec["group"], version["name"], path, kind_shape))
    return found


def uncovered_kinds(crd_dir: Path, record: dict[str, Any]) -> list[dict[str, Any]]:
    """Each kind of crd_dir in a group the record's kinds use, other than those kinds, with its names."""
    groups = {kind["group"] for kind in record["kinds"]}
    covered = {(kind["group"], kind["kind"]) for kind in record["kinds"]}
    found = []
    for crd_file in sorted(crd_dir.glob("*.yaml")):
        for doc in yaml.safe_load_all(crd_file.read_text(encoding="utf-8")):
            if not isinstance(doc, dict) or doc.get("kind") != "CustomResourceDefinition":
                continue
            spec = doc["spec"]
            names = spec["names"]
            if spec["group"] not in groups or (spec["group"], names["kind"]) in covered:
                continue
            if not any(version.get("served") for version in spec.get("versions") or []):
                continue
            found.append({
                "group": spec["group"],
                "kind": names["kind"],
                "resource": names["plural"],
                "short_names": sorted(names.get("shortNames") or []),
            })
    return sorted(found, key=lambda kind: (kind["group"], kind["kind"]))


# The category every Config Connector CRD carries, which the broker's word
# list holds as `gcp`, and the prefix of each short name.
KCC_CATEGORY = "gcp"


def covered_names_drift(crd_dir: Path, record: dict[str, Any]) -> list[str]:
    """A line for each of the record's kinds whose CRD names it by a word the
    broker's word list doesn't derive (config_connector_metadata.RESOURCE_TYPES:
    the kind in lower case, the plural, `gcp` before either, and `gcp`)."""
    covered = {(kind["group"], kind["kind"]): kind["resource"] for kind in record["kinds"]}
    lines = []
    for crd_file in sorted(crd_dir.glob("*.yaml")):
        for doc in yaml.safe_load_all(crd_file.read_text(encoding="utf-8")):
            if not isinstance(doc, dict) or doc.get("kind") != "CustomResourceDefinition":
                continue
            spec = doc["spec"]
            names = spec["names"]
            key = (spec["group"], names["kind"])
            if key not in covered:
                continue
            singular = names["kind"].lower()
            words = {singular, names["plural"], KCC_CATEGORY + singular, KCC_CATEGORY + names["plural"]}
            odd = sorted(
                ({names.get("singular") or singular, *(names.get("shortNames") or [])} - words)
                | (set(names.get("categories") or []) - {KCC_CATEGORY})
                | ({names["plural"]} - {covered[key]})
            )
            if odd:
                lines.append(f"names: {names['kind']}\t{spec['group']}\t{' '.join(odd)}")
    return lines


def _at_path(schema: dict[str, Any], path: str) -> dict[str, Any] | None:
    """The schema of the property at a table path (dotted, `[]` for each list item), or None."""
    node: Any = schema
    for step in path.split("."):
        field, each = (step[: -len(LIST_STEP)], True) if step.endswith(LIST_STEP) else (step, False)
        node = ((node or {}).get("properties") or {}).get(field)
        if not isinstance(node, dict):
            return None
        if each:
            node = node.get("items")
            if not isinstance(node, dict):
                return None
    return node


def _table_shape(schema: dict[str, Any]) -> str:
    """The table shape a property's schema has: map, pairs, string, strings, or what it is instead."""
    kind = schema.get("type")
    items = schema.get("items") if isinstance(schema.get("items"), dict) else {}
    extra = schema.get("additionalProperties")
    if kind == "string":
        return "string"
    if kind == "object" and isinstance(extra, dict) and extra.get("type") == "string" and not schema.get("properties"):
        return "map"
    if kind == "array" and items.get("type") == "string":
        return "strings"
    if kind == "array" and items.get("type") == "object" and set(items.get("properties") or {}) == {"key", "value"}:
        return "pairs"
    return shape(schema)


def covered_shape_drift(crd_dir: Path, record: dict[str, Any]) -> list[str]:
    """A line for each path of the record's kinds whose schema, in a served version of its CRD,
    isn't the shape the record gives it, or isn't there."""
    covered = {(kind["group"], kind["kind"]): kind["paths"] for kind in record["kinds"]}
    seen = set()
    lines = []
    for crd_file in sorted(crd_dir.glob("*.yaml")):
        for doc in yaml.safe_load_all(crd_file.read_text(encoding="utf-8")):
            if not isinstance(doc, dict) or doc.get("kind") != "CustomResourceDefinition":
                continue
            spec = doc["spec"]
            paths = covered.get((spec["group"], spec["names"]["kind"]))
            if paths is None:
                continue
            seen.add((spec["group"], spec["names"]["kind"]))
            for version in spec.get("versions") or []:
                if not version.get("served"):
                    continue
                schema = (version.get("schema") or {}).get("openAPIV3Schema") or {}
                for entry in paths:
                    found = _at_path(schema, entry["path"])
                    have = "absent" if found is None else _table_shape(found)
                    if have != entry["shape"]:
                        lines.append(
                            f"shape: {spec['names']['kind']}\t{spec['group']}\t{version['name']}\t"
                            f"{entry['path']}\trecord {entry['shape']}, CRD {have}"
                        )
    for group, kind in sorted(set(covered) - seen):
        lines.append(f"shape: {kind}\t{group}\t-\t-\trecord has the kind, no CRD defines it")
    return lines


def unaccounted(found: list[tuple[str, str, str, str, str]], record: dict[str, Any]) -> list[str]:
    """The candidates the record neither covers nor reviewed, one line each."""
    covered = {
        (kind["kind"], kind["group"].removesuffix(GROUP_SUFFIX), step)
        for kind in record["kinds"]
        for path in kind["paths"]
        for step in _prefixes(path["path"])
    }
    reviewed = {tuple(line.split(" ", 2)) for line in record["reviewed_not_instance_metadata"]}
    lines = []
    for kind, group, version, path, kind_shape in found:
        key = (kind, group.removesuffix(GROUP_SUFFIX), path)
        if key not in covered and key not in reviewed:
            lines.append(f"{kind}\t{group}\t{version}\t{path}\t{kind_shape}")
    return sorted(set(lines))


def _prefixes(path: str) -> Iterator[str]:
    """path and each of its parents, so a covered path's parent object counts as covered."""
    steps = path.split(".")
    for end in range(1, len(steps) + 1):
        yield ".".join(steps[:end])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("crd_dir", type=Path, help="config/crds/resources of a Config Connector checkout")
    parser.add_argument("--check", type=Path, help="the reviewed record to compare against")
    parser.add_argument("--uncovered", type=Path, help="print the record's uncovered_kinds for this record's kinds")
    args = parser.parse_args(argv)
    if args.uncovered is not None:
        record = json.loads(args.uncovered.read_text(encoding="utf-8"))
        print(json.dumps(uncovered_kinds(args.crd_dir, record), indent=2))
        return 0
    found = sweep(args.crd_dir)
    if not found:
        print(f"no CRDs with candidate fields under {args.crd_dir}", file=sys.stderr)
        return 2
    if args.check is None:
        for row in found:
            print("\t".join(row))
        return 0
    record = json.loads(args.check.read_text(encoding="utf-8"))
    lines = (
        unaccounted(found, record)
        + covered_names_drift(args.crd_dir, record)
        + covered_shape_drift(args.crd_dir, record)
    )
    want = uncovered_kinds(args.crd_dir, record)
    have = record.get("uncovered_kinds", [])
    lines += sorted(
        {f"uncovered_kinds: missing {json.dumps(kind, sort_keys=True)}" for kind in want if kind not in have}
        | {f"uncovered_kinds: not in the CRDs {json.dumps(kind, sort_keys=True)}" for kind in have if kind not in want}
    )
    for line in lines:
        print(line)
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
