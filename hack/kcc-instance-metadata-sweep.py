#!/usr/bin/env python3
"""List the Config Connector CRD fields that may hold Compute Engine instance metadata.

kube-proxy and the credential broker redact instance metadata (the key/value
metadata set on VMs, startup scripts included) in reads of the Config Connector
kinds that hold it (docs/designs/config-connector-node-metadata.md). Their
kinds table was taken from a review of every CRD in one Config Connector commit,
recorded in k8s-api-proxy/pkg/k8sapiproxy/testdata/kcc-instance-metadata.json:
the kinds and paths that hold it, and every other candidate field the review
judged not to.

To review a newer Config Connector, check out its repository
(GoogleCloudPlatform/k8s-config-connector) and run:

    python3 hack/kcc-instance-metadata-sweep.py <checkout>/config/crds/resources \\
        --check k8s-api-proxy/pkg/k8sapiproxy/testdata/kcc-instance-metadata.json

It prints each candidate field the record doesn't account for and exits 1 if
there are any. Judge each one: a field that holds VM metadata goes into the
kinds table (nodemetadata.go, and the broker's table) and the record's "kinds";
any other goes into "reviewed_not_instance_metadata". Then set "kcc_commit" to
the commit read. Without --check it prints every candidate, one per line:
kind, group, version, path, shape.

A candidate is a schema property, at any depth of any served version, whose
name is `metadata` (other than the object's own), ends in `metadata`
(`metadataItems`, `instanceMetadata`), or names a startup script, a template
or a GCE cluster config. CRD files are read as data and nothing in them runs.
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
        if CANDIDATE.match(name) and at != "metadata":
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
    args = parser.parse_args(argv)
    found = sweep(args.crd_dir)
    if not found:
        print(f"no CRDs with candidate fields under {args.crd_dir}", file=sys.stderr)
        return 2
    if args.check is None:
        for row in found:
            print("\t".join(row))
        return 0
    lines = unaccounted(found, json.loads(args.check.read_text(encoding="utf-8")))
    for line in lines:
        print(line)
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
