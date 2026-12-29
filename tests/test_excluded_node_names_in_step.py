"""The broker and the GCE compute audit read an excluded cluster's node names alike.

The credential broker leaves an excluded cluster's node entries out of every
log read, and refuses its node's serial port, by the node's instance name
(`scope_exclude.Exclusions.node_name_pattern`). The GCE compute audit
(`compute_fleet_audit.excluded_node_name`) skips those serial reads and notes
the in-scope node pools whose names the broker reads that way. The audit
ships as one script and keeps its own copy of the rule, so this test holds
the two copies equal.
"""

import importlib
import json
import pathlib
import re
import sys
import tempfile
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _path in (
    _REPO_ROOT / "agents" / "platform" / "scripts",
    _REPO_ROOT / "agents" / "platform" / "skills" / "gce-compute-fleet-audit" / "scripts",
):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

scope_exclude = importlib.import_module("scope_exclude")
compute_fleet_audit = importlib.import_module("compute_fleet_audit")

CLUSTERS = ("a", "prod", "scratch", "agent-harness", "sixteen-chars-xx", "seventeen-chars-x", "agent-harness-dev-cluster")
NAMES = (
    "gke-a-default-pool-87211b12-yw3r",
    "gke-ab-default-pool-87211b12-yw3r",
    "gke-prod-eu-default-pool-87211b12-yw3r",
    "gk3-prod-pool-1-362a4fd7-6qhq",
    "gke-production-pool-1-362a4fd7-6qhq",
    "gke-scratch-default-pool-87211b12-yw3r",
    "gke-scratchpad-default-pool-87211b12-yw3r",
    "gke-agent-harness-pool-1-28db1083-iczk",
    "gke-agent-harness-de-batch-processing-9d3b8e42-6sfr",
    "gke-sixteen-chars-xx-pool-1-0a1b2c3d-abcd",
    "gke-seventeen-chars-pool-1-0a1b2c3d-abcd",
    "gke-seventeen-chars-x-p-0a1b2c3d-abcd",
    "vm-1",
    "gke",
)


class ExcludedNodeNamesInStepTest(unittest.TestCase):
    def tearDown(self):
        compute_fleet_audit.declared_scope.set(None, None)

    def test_the_audit_reads_each_name_as_the_broker_does(self):
        for cluster in CLUSTERS:
            with self.subTest(cluster=cluster):
                with tempfile.TemporaryDirectory() as directory:
                    scope_file = pathlib.Path(directory) / "scope.json"
                    scope_file.write_text(
                        json.dumps(
                            {
                                "present": True,
                                "projects": ["proj-1"],
                                "exclude": {
                                    "projects": [],
                                    "clusters": [{"projectId": "proj-1", "location": "us-central1", "clusterName": cluster}],
                                },
                            }
                        ),
                        encoding="utf-8",
                    )
                    exclusions = scope_exclude.Exclusions(
                        path=lambda: str(scope_file), holds=scope_exclude.Holds(path=lambda: "")
                    )
                    pattern = exclusions.node_name_pattern()
                compute_fleet_audit.declared_scope.set("proj-1", None, f"proj-1/us-central1/{cluster}")
                for name in NAMES:
                    with self.subTest(name=name):
                        self.assertEqual(
                            bool(re.match(pattern, name)), compute_fleet_audit.excluded_node_name(name), (cluster, name)
                        )


if __name__ == "__main__":
    unittest.main()
