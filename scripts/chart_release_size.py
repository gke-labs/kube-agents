#!/usr/bin/env python3
"""The size of the Secret Helm stores a kube-agents release in, computed offline.

Helm keeps each release revision in a Secret, `sh.helm.release.v1.<name>.v<N>`,
and Kubernetes refuses a Secret whose data is over 1 MiB (1,048,576 bytes). An
upgrade whose record crosses that fails outright and leaves the release on its
previous revision (#8800). The record is the whole release: the packaged
chart's files (templates, CRDs, everything else `.helmignore` lets through),
its values, the install's own values and the rendered manifest, as JSON with
every file's bytes base64-encoded, gzipped at best compression, then
base64-encoded again (Helm's storage driver, `encodeRelease`).

This builds that record from `helm package` and `helm template` alone, with no
cluster and nothing read from one, and fails (`--check`) when the worst case
passes THRESHOLD. Checked against Helm's own client-only install and storage
encoding, it comes out about 1 KB under; zlib and Go's flate compress a
little differently, and it leaves out the rendered notes, which helm template
doesn't print, and what Helm adds around each file and hook.

The worst case is the two default-off settings that add the most to the
render, request redaction and the LLM trace log (each mounts its Python
modules into the gateway's ConfigMap), beside the three values every install
sets. Every other default-off switch on together adds about 16 KB more, the
web console and hindsight about 7 KB each; those are counted against the
margin below rather than measured. Their templates are in the chart, and so
in every case, whether or not they render.

The margin, 92 KiB, covers what this doesn't measure:
- an install's own values, which add to the record twice, once as the
  release's config and once through everything they render. The dev install
  in #8800 bounds that between about 10 KB and 55 KB: on 15908ccc0, with this
  README still packaged, its upgrade crossed 1 MiB with redaction on, which
  this script put about 9 KB under, and fit with redaction off, which it put
  about 55 KB under;
- the other default-off switches, about 16 KB;
- this script's own shortfall and the capabilities an offline render lacks
  (the Tier CRD, managed Prometheus), about 3 KB.
That is about 74 KB, which leaves about 20 KB to spare. It was 96 KiB until
the chart grew past it on main before this check landed; 92 KiB keeps the
same budget with less to spare. The threshold stays there; revisit it if
content moves out of the chart (#8856).

Usage:
    scripts/chart_release_size.py            print the sizes
    scripts/chart_release_size.py --check    and fail above THRESHOLD
"""

from __future__ import annotations

import argparse
import base64
import gzip
import io
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHART = REPO / "charts" / "kube-agents"

RECORD_LIMIT = 1024 * 1024
MARGIN = 92 * 1024
THRESHOLD = RECORD_LIMIT - MARGIN

# The values every install sets (as validate.yml's helm job does).
REQUIRED = {
    "platformAgent.harness.clusterName": "ci-cluster",
    "platformAgent.harness.location": "us-central1",
    "platformAgent.harness.projectId": "ci-project",
}

# The largest default-off render.
WORST_CASE = {
    **REQUIRED,
    "litellm.redaction.enabled": "true",
    "litellm.traceLogEnabled": "true",
}

CASES = {"required values only": REQUIRED, "worst case": WORST_CASE}

# A template that prints the chart's values and metadata as Helm parses them,
# so this needs no YAML parser of its own and reads YAML exactly as Helm does.
PARSED_TEMPLATE = "templates/zz-chart-release-size.json"
PARSED_SOURCE = '{"values": {{ .Values | toJson }}, "metadata": {{ .Chart | toJson }}}\n'


def package(chart: Path, out: Path) -> Path:
    """The chart as `helm package` writes it, which is what `.helmignore` decides."""
    subprocess.run(["helm", "package", str(chart), "--destination", str(out)],
                   check=True, capture_output=True, text=True)
    (tgz,) = out.glob("*.tgz")
    return tgz


def chart_files(tgz: Path) -> dict[str, bytes]:
    """Each file in the package by its path inside the chart."""
    files = {}
    with tarfile.open(tgz) as tar:
        for member in tar.getmembers():
            if member.isfile():
                _, _, inside = member.name.partition("/")
                files[inside] = tar.extractfile(member).read()
    return files


def parsed(tgz: Path, work: Path) -> tuple[dict, dict]:
    """The chart's values and metadata as Helm parses them. The values are
    read with the required values set, which is all a render needs, and
    coalesced, so they lack the keys values.yaml sets to null (a few hundred
    bytes) and carry those three strings."""
    with tarfile.open(tgz) as tar:
        try:
            tar.extractall(work, filter="data")
        except TypeError:  # a Python older than 3.12 (or 3.9.17); the archive is our own package
            tar.extractall(work)
    (root,) = [p for p in work.iterdir() if p.is_dir()]
    (root / PARSED_TEMPLATE).write_text(PARSED_SOURCE)
    out = subprocess.run(["helm", "template", "kube-agents", str(root), "--namespace", "kubeagents-system",
                          "--show-only", PARSED_TEMPLATE, *set_flags(REQUIRED)],
                         check=True, capture_output=True, text=True).stdout
    body = json.loads(out[out.index("{"):])
    return body["values"], body["metadata"]


def set_flags(values: dict[str, str]) -> list[str]:
    flags = []
    for key, value in values.items():
        flags += ["--set", f"{key}={value}"]
    return flags


def render(tgz: Path, values: dict[str, str]) -> str:
    """The manifest, rendered offline. It holds hooks too, which Helm keeps
    beside the manifest in the same record, so the size is the same."""
    return subprocess.run(["helm", "template", "kube-agents", str(tgz), "--namespace", "kubeagents-system",
                           *set_flags(values)],
                          check=True, capture_output=True, text=True).stdout


def nested(values: dict[str, str]) -> dict:
    """--set values as the nested map Helm stores as the release's config."""
    out: dict = {}
    for key, value in values.items():
        node = out
        *parents, leaf = key.split(".")
        for p in parents:
            node = node.setdefault(p, {})
        node[leaf] = {"true": True, "false": False}.get(value, value)
    return out


def go_json(obj) -> bytes:
    """JSON as Go's encoding/json writes it: no spaces, and <, > and & escaped."""
    text = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    for raw, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"),
                         ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(raw, escaped)
    return text.encode()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def release_record(files: dict[str, bytes], values: dict, metadata: dict, manifest: str, config: dict) -> bytes:
    """The release as Helm's Secret driver stores it.

    The chart is split as Helm's loader splits it: Chart.yaml is the metadata,
    values.yaml the values, values.schema.json the schema, templates/ the
    templates, and every other file, crds/ included, the chart's files.
    """
    templates = [{"name": n, "data": b64(d)} for n, d in sorted(files.items()) if n.startswith("templates/")]
    other = [{"name": n, "data": b64(d)} for n, d in sorted(files.items())
             if not n.startswith("templates/") and n not in ("Chart.yaml", "values.yaml", "values.schema.json")]
    schema = files.get("values.schema.json")
    release = {
        "name": "kube-agents",
        "info": {"first_deployed": "2026-01-01T00:00:00Z", "last_deployed": "2026-01-01T00:00:00Z",
                 "deleted": "", "description": "Upgrade complete", "status": "deployed"},
        "chart": {
            "metadata": metadata,
            "lock": None,
            "templates": templates,
            "values": values,
            "schema": b64(schema) if schema is not None else None,
            "files": other,
        },
        "config": config,
        "manifest": manifest,
        "version": 1,
        "namespace": "kubeagents-system",
    }
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz:
        gz.write(go_json(release))
    return base64.b64encode(buf.getvalue())


def measure(chart: Path = CHART) -> tuple[dict[str, int], list[tuple[str, int]]]:
    """The stored size of each case, and the worst case's largest parts by
    raw size: the packaged chart's biggest files and directories, and the
    rendered manifest."""
    with tempfile.TemporaryDirectory() as tmp:
        tgz = package(chart, Path(tmp))
        files = chart_files(tgz)
        work = Path(tmp) / "unpacked"
        work.mkdir()
        chart_values, metadata = parsed(tgz, work)
        manifests = {name: render(tgz, values) for name, values in CASES.items()}
        stored = {name: len(release_record(files, chart_values, metadata, manifests[name], nested(values)))
                  for name, values in CASES.items()}
    parts: dict[str, int] = {"the rendered manifest (worst case)": len(manifests["worst case"].encode())}
    for name, data in files.items():
        parts[name] = len(data)
        top = name.split("/", 1)[0]
        if "/" in name:
            parts[top + "/"] = parts.get(top + "/", 0) + len(data)
    return stored, sorted(parts.items(), key=lambda kv: -kv[1])[:8]


def sizes(chart: Path = CHART) -> dict[str, int]:
    return measure(chart)[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help=f"fail when the worst case is over {THRESHOLD} bytes")
    parser.add_argument("--chart", type=Path, default=CHART)
    args = parser.parse_args(argv)
    measured, largest = measure(args.chart)
    for name, size in measured.items():
        print(f"{name}: {size:,} bytes stored, {RECORD_LIMIT - size:,} under the 1 MiB Secret limit")
    worst = measured["worst case"]
    if args.check and worst > THRESHOLD:
        print(f"FAIL: the worst case's release record is {worst:,} bytes stored, {worst - THRESHOLD:,} over "
              f"the {THRESHOLD:,}-byte threshold (1 MiB less {MARGIN // 1024} KiB for an install's own values). "
              "Helm refuses an upgrade whose record passes 1 MiB, and the release stays on its previous "
              "revision. Make room in the same pull request: the options and what each saves are on "
              "https://github.com/gke-labs/kube-agents/issues/8800. The largest parts, raw bytes before "
              "compression:", file=sys.stderr)
        for name, size in largest:
            print(f"  {size:>10,}  {name}", file=sys.stderr)
        return 1
    if args.check:
        print(f"ok: the worst case is {THRESHOLD - worst:,} bytes under the {THRESHOLD:,}-byte threshold")
    return 0


if __name__ == "__main__":
    sys.exit(main())
