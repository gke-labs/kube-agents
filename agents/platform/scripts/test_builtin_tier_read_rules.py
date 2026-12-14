"""The chart's built-in Tiers' read rules are reads the broker allows today (#9517).

With platformAgent.security.tierIdentity Enabled, the chart's read and
unattended Tiers carry charts/kube-agents/files/builtin-tier-read-rules.yaml.
Each resource there must be one the credential broker's command policy already
lets a task read. The broker reads any resource but Secrets, so in practice this
pins that the list holds no Secret read the broker refuses; what a Tier may not
name at all (a proxy, exec, attach or portforward subresource, a node
subresource) is the Tier CRD's to refuse, and that the list names exactly the
served resources is TestTheBuiltinTierReadRulesMatchDiscovery, both in the
operator's envtests.
"""

import unittest
from pathlib import Path

import yaml

from command_policy import evaluate

RULES_FILE = Path(__file__).resolve().parents[3] / "charts" / "kube-agents" / "files" / "builtin-tier-read-rules.yaml"


def _reads(group: str, resource: str) -> list[list[str]]:
    """The kubectl reads of resource in group, as a task would spell them."""
    base, _, sub = resource.partition("/")
    kind = base if group == "" else f"{base}.{group}"
    if not sub:
        return [["kubectl", "get", kind], ["kubectl", "get", kind, "--watch"], ["kubectl", "describe", kind]]
    if resource == "pods/log":
        return [["kubectl", "logs", "some-pod"]]
    return [["kubectl", "get", kind, "some-name", f"--subresource={sub}"]]


class BuiltinTierReadRulesAreBrokerReads(unittest.TestCase):
    def setUp(self):
        self.rules = yaml.safe_load(RULES_FILE.read_text())["rules"]

    def test_builtin_tier_read_rules_are_broker_reads(self):
        refused = []
        for rule in self.rules:
            for group in rule["apiGroups"]:
                for resource in rule["resources"]:
                    for argv in _reads(group, resource):
                        if not evaluate(argv).allowed:
                            refused.append(" ".join(argv))
        self.assertEqual(refused, [], "the built-in tiers' read rules name reads the broker refuses today")

    def test_the_check_refuses_what_the_broker_refuses(self):
        # The same spelling for a Secret is refused, so the test above would
        # catch a Secret in the list.
        self.assertFalse(evaluate(_reads("", "secrets")[0]).allowed)


if __name__ == "__main__":
    unittest.main()
