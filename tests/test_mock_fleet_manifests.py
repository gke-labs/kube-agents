"""The mock fleet manifests keep their unauthenticated ports inside two namespaces.

The admin API of the mock fleet and the mock LLM have no authentication, so
deploy/mock-fleet/networkpolicy.yaml is what limits who reaches them.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

MANIFEST_DIR = Path(__file__).resolve().parent.parent / "deploy" / "mock-fleet"
POLICY_FILE = "networkpolicy.yaml"
MOCK_NAMESPACE = "mock-fleet"
ALLOWED_NAMESPACES = {MOCK_NAMESPACE, "kubeagents-system"}
NAMESPACE_NAME_LABEL = "kubernetes.io/metadata.name"


def _documents() -> list[dict]:
    kustomization = yaml.safe_load((MANIFEST_DIR / "kustomization.yaml").read_text(encoding="utf-8"))
    docs: list[dict] = []
    for name in kustomization["resources"]:
        docs.extend(d for d in yaml.safe_load_all((MANIFEST_DIR / name).read_text(encoding="utf-8")) if d)
    return docs


class MockFleetManifestsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.docs = _documents()
        policies = [d for d in self.docs if d["kind"] == "NetworkPolicy"]
        self.assertEqual(len(policies), 1, "the kustomization must apply one NetworkPolicy")
        self.policy = policies[0]

    def test_the_policy_selects_every_pod_of_the_namespace(self) -> None:
        self.assertEqual(self.policy["metadata"]["namespace"], MOCK_NAMESPACE)
        self.assertEqual(self.policy["spec"]["podSelector"], {})
        self.assertEqual(self.policy["spec"]["policyTypes"], ["Ingress"])

    def test_ingress_comes_from_the_two_namespaces_only(self) -> None:
        rules = self.policy["spec"]["ingress"]
        self.assertEqual(len(rules), 1)
        peers = rules[0]["from"]
        self.assertEqual(len(peers), 1)
        self.assertEqual(set(peers[0]), {"namespaceSelector"})
        expressions = peers[0]["namespaceSelector"]["matchExpressions"]
        self.assertEqual(len(expressions), 1)
        self.assertEqual(expressions[0]["key"], NAMESPACE_NAME_LABEL)
        self.assertEqual(expressions[0]["operator"], "In")
        self.assertEqual(set(expressions[0]["values"]), ALLOWED_NAMESPACES)

    def test_the_policy_opens_each_container_port_and_no_other(self) -> None:
        container_ports = {
            port["containerPort"]
            for doc in self.docs
            if doc["kind"] == "Deployment"
            for container in doc["spec"]["template"]["spec"]["containers"]
            for port in container["ports"]
        }
        self.assertTrue(container_ports)
        entries = self.policy["spec"]["ingress"][0]["ports"]
        for entry in entries:
            # An endPort opens a range, and another protocol leaves the TCP port closed.
            self.assertEqual(set(entry), {"port", "protocol"}, entry)
            self.assertEqual(entry["protocol"], "TCP", entry)
            self.assertIsInstance(entry["port"], int, entry)
        self.assertEqual({entry["port"] for entry in entries}, container_ports)
        self.assertEqual(len(entries), len(container_ports))

    def test_every_container_port_is_tcp(self) -> None:
        for doc in self.docs:
            if doc["kind"] == "Deployment":
                for container in doc["spec"]["template"]["spec"]["containers"]:
                    for port in container["ports"]:
                        self.assertEqual(port.get("protocol", "TCP"), "TCP", port)

    def test_every_workload_is_in_the_namespace_the_policy_covers(self) -> None:
        for doc in self.docs:
            if doc["kind"] in ("Deployment", "Service"):
                self.assertEqual(doc["metadata"]["namespace"], MOCK_NAMESPACE, doc["metadata"]["name"])


if __name__ == "__main__":
    unittest.main()
