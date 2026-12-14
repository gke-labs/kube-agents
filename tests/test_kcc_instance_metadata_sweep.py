"""Tests for hack/kcc-instance-metadata-sweep.py, the re-run of the Config Connector CRD review
behind kube-proxy's instance metadata kinds table, and for the record it checks against."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

REPO = Path(__file__).resolve().parents[1]
SWEEP = REPO / "hack" / "kcc-instance-metadata-sweep.py"
RECORD = REPO / "k8s-api-proxy" / "pkg" / "k8sapiproxy" / "testdata" / "kcc-instance-metadata.json"


def crd(kind: str, group: str, spec: dict, served: bool = True) -> str:
    """A minimal CRD document whose one version's spec schema is spec."""
    return json.dumps({
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "spec": {
            "group": group,
            "names": {"kind": kind},
            "versions": [{
                "name": "v1beta1",
                "served": served,
                "schema": {"openAPIV3Schema": {"type": "object", "properties": {
                    "metadata": {"type": "object"},
                    "spec": {"type": "object", "properties": spec},
                }}},
            }],
        },
    })


STRING_MAP = {"type": "object", "additionalProperties": {"type": "string"}}


class SweepTest(unittest.TestCase):
    def run_sweep(self, files: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        with TemporaryDirectory() as tmp:
            for name, text in files.items():
                (Path(tmp) / name).write_text(text, encoding="utf-8")
            return subprocess.run(
                [sys.executable, "-I", str(SWEEP), tmp, *args], capture_output=True, text=True, check=False,
            )

    def test_it_lists_every_candidate_of_the_served_versions(self) -> None:
        out = self.run_sweep({
            "a.yaml": crd("ComputeInstance", "compute.cnrm.cloud.google.com", {
                "metadata": {"type": "array", "items": {"type": "object", "properties": {
                    "key": {"type": "string"}, "value": {"type": "string"}}}},
                "metadataStartupScript": {"type": "string"},
                "nodes": {"type": "array", "items": {"type": "object", "properties": {"metadata": STRING_MAP}}},
                "zone": {"type": "string"},
            }),
            "b.yaml": crd("Unserved", "x.cnrm.cloud.google.com", {"metadata": STRING_MAP}, served=False),
        })
        self.assertEqual(0, out.returncode, out.stderr)
        rows = sorted(line.split("\t")[3] for line in out.stdout.splitlines())
        self.assertEqual(["spec.metadata", "spec.metadataStartupScript", "spec.nodes[].metadata"], rows)
        self.assertNotIn("Unserved", out.stdout)

    def test_check_reports_what_the_record_doesnt_account_for(self) -> None:
        files = {"a.yaml": crd("ComputeProjectMetadata", "compute.cnrm.cloud.google.com", {
            "metadata": STRING_MAP, "logMetadata": {"type": "string"}})}
        with TemporaryDirectory() as tmp:
            record = Path(tmp) / "record.json"
            record.write_text(json.dumps({
                "kcc_commit": "0" * 40,
                "kinds": [{"group": "compute.cnrm.cloud.google.com", "kind": "ComputeProjectMetadata",
                           "resource": "computeprojectmetadatas", "paths": [{"path": "spec.metadata", "shape": "map"}]}],
                "reviewed_not_instance_metadata": [],
            }), encoding="utf-8")
            out = self.run_sweep(files, "--check", str(record))
            self.assertEqual(1, out.returncode, out.stdout)
            self.assertIn("spec.logMetadata", out.stdout)
            self.assertNotIn("spec.metadata\t", out.stdout)
            data = json.loads(record.read_text(encoding="utf-8"))
            data["reviewed_not_instance_metadata"] = ["ComputeProjectMetadata compute spec.logMetadata"]
            record.write_text(json.dumps(data), encoding="utf-8")
            out = self.run_sweep(files, "--check", str(record))
            self.assertEqual((0, ""), (out.returncode, out.stdout))

    def test_a_directory_with_no_crds_is_an_error(self) -> None:
        self.assertEqual(2, self.run_sweep({"x.yaml": "kind: ConfigMap\n"}).returncode)


class RecordTest(unittest.TestCase):
    def test_the_record_names_a_commit_and_each_path_once(self) -> None:
        record = json.loads(RECORD.read_text(encoding="utf-8"))
        self.assertRegex(record["kcc_commit"], r"^[0-9a-f]{40}$")
        paths = [(k["group"], k["kind"], p["path"]) for k in record["kinds"] for p in k["paths"]]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertTrue(all(p["shape"] in {"map", "pairs", "string"} for k in record["kinds"] for p in k["paths"]))
        reviewed = record["reviewed_not_instance_metadata"]
        self.assertEqual(sorted(set(reviewed)), reviewed)


if __name__ == "__main__":
    unittest.main()
