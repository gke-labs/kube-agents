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

This measures that record exactly, offline: `helm package` the chart (so
`.helmignore` applies), `helm install --dry-run=client -o json` it for each
case, which prints the release as Helm marshals it and reads no cluster,
then encode those bytes as the storage driver does, with Go's gzip
(hack/chart-release-size). A dry-run install differs from a stored upgrade
only in its info strings and version, tens of bytes. The Helm that runs an
upgrade writes the record, so a different Helm major version can differ by
the fields it adds (v4's file times); this measures with the Helm on PATH,
v4.2.3 in CI. It fails (`--check`) when the worst case passes THRESHOLD.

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
  the earlier estimate (about 1 KB low) put about 9 KB under, and fit with
  redaction off, which it put about 55 KB under;
- the other default-off switches, about 16 KB;
- the capabilities an offline render lacks (the Tier CRD, managed
  Prometheus), under 1 KB.
That is about 72 KB, which leaves about 20 KB to spare. It was 96 KiB until
the chart grew past it on main before the check landed; 92 KiB keeps the
same budget with less to spare. The threshold stays there; revisit it if
content moves out of the chart (#8856).

Usage:
    scripts/chart_release_size.py            print the sizes
    scripts/chart_release_size.py --check    and fail above THRESHOLD
"""

from __future__ import annotations

import argparse
import json
import os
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

# The encoder: Helm's storage encoding, in Go, since its gzip is what sets
# the size.
ENCODER = REPO / "hack" / "chart-release-size"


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


def set_flags(values: dict[str, str]) -> list[str]:
    flags = []
    for key, value in values.items():
        flags += ["--set", f"{key}={value}"]
    return flags


def run(args: list[str], what: str, **kw) -> bytes:
    """args' stdout; on failure, exits with the tool's own stderr, so a CI log
    shows helm's template error or the compiler's message, not only a status."""
    try:
        return subprocess.run(args, check=True, capture_output=True, **kw).stdout
    except FileNotFoundError:
        sys.exit(f"{what}: {args[0]} is not on PATH (make chart-release-size needs helm and go)")
    except subprocess.CalledProcessError as e:
        sys.exit(f"{what} failed (exit {e.returncode}):\n{e.stderr.decode(errors='replace')}")


def release_json(tgz: Path, values: dict[str, str]) -> bytes:
    """The release as Helm marshals it, from a client-only dry-run install:
    no cluster is read (KUBECONFIG points nowhere)."""
    return run(["helm", "install", "kube-agents", str(tgz), "--dry-run=client", "-o", "json",
                "--namespace", "kubeagents-system", *set_flags(values)],
               "rendering the release", env={**os.environ, "KUBECONFIG": os.devnull})


def encoder(out: Path) -> Path:
    """The Go encoder, built once into out."""
    binary = out / "chart-release-size"
    run(["go", "build", "-o", str(binary), "."], "building the encoder", cwd=ENCODER)
    return binary


def stored_size(binary: Path, release: bytes) -> int:
    """The Secret data Helm stores for release."""
    return int(run([str(binary)], "encoding the release", input=release))


def measure(chart: Path = CHART) -> tuple[dict[str, int], list[tuple[str, int]]]:
    """The stored size of each case, and the worst case's largest parts by
    raw size: the packaged chart's biggest files and directories, and the
    rendered manifest."""
    with tempfile.TemporaryDirectory() as tmp:
        tgz = package(chart, Path(tmp))
        files = chart_files(tgz)
        binary = encoder(Path(tmp))
        releases = {name: release_json(tgz, values) for name, values in CASES.items()}
        stored = {name: stored_size(binary, release) for name, release in releases.items()}
        manifest = json.loads(releases["worst case"])["manifest"]
    parts: dict[str, int] = {"the rendered manifest (worst case)": len(manifest.encode())}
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
        print("Base64 alignment inside Helm's gzip can swing a delta by about 1 KB; it depends on how a "
              "change's hunks are laid out, so measure exactly rather than pad on assumption.", file=sys.stderr)
        return 1
    if args.check:
        print(f"ok: the worst case is {THRESHOLD - worst:,} bytes under the {THRESHOLD:,}-byte threshold")
    return 0


if __name__ == "__main__":
    sys.exit(main())
