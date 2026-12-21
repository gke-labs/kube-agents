"""operator.findingsReadPairs sets the operator's A2A_FINDINGS_READ_PAIRS.

The operator reads the read allowlist of the findings queue from its own environment only
(docs/designs/platform-as-profile-state-homes.md, "How the broker holds a read"). The chart
value is the first-class way to set it, empty by default; an operator.extraEnv entry of the
same name wins. The render tests need a helm binary.

Run: python3 -m unittest discover -s tests -p 'test_chart_findings_read_pairs.py' -v
"""

import json
import pathlib
import shutil
import subprocess
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
]
_OPERATOR_TEMPLATE = "templates/operator-deployment.yaml"
_FLAG = "A2A_FINDINGS_READ_PAIRS"
_OPERATOR_GO = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "findings_listener.go"


class FindingsReadPairsValueTest(unittest.TestCase):
    """Readable without helm."""

    def test_empty_by_default(self):
        values = yaml.safe_load((_CHART / "values.yaml").read_text())
        self.assertEqual(values["operator"]["findingsReadPairs"], [])

    def test_the_schema_takes_pairs_of_dns_labels(self):
        schema = json.loads((_CHART / "values.schema.json").read_text())
        prop = schema["properties"]["operator"]["properties"]["findingsReadPairs"]
        self.assertEqual("array", prop["type"])
        self.assertEqual("string", prop["items"]["type"])
        self.assertEqual(
            "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?:[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", prop["items"]["pattern"],
        )

    def test_the_name_is_the_operators(self):
        self.assertIn(f'findingsReadPairsOperatorEnv = "{_FLAG}"', _OPERATOR_GO.read_text())


def _manager_env(*extra):
    cmd = ["helm", "template", "rel", str(_CHART), "-s", _OPERATOR_TEMPLATE, *_REQUIRED, *extra]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    for doc in yaml.safe_load_all(out):
        if doc and doc.get("kind") == "Deployment":
            for c in doc["spec"]["template"]["spec"]["containers"]:
                if c.get("name") == "manager":
                    return c.get("env", [])
    raise AssertionError("no manager container rendered")


def _flag_entries(env):
    return [e for e in env if e.get("name") == _FLAG]


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class FindingsReadPairsRenderTest(unittest.TestCase):
    def test_unset_renders_nothing(self):
        self.assertEqual([], _flag_entries(_manager_env()))
        self.assertEqual([], _flag_entries(_manager_env("--set-json", "operator.findingsReadPairs=[]")))

    def test_a_list_renders_one_comma_joined_entry(self):
        env = _manager_env("--set-json", 'operator.findingsReadPairs=["fleet-audit:weekly-brief","platform:weekly-brief"]')
        self.assertEqual([{"name": _FLAG, "value": "fleet-audit:weekly-brief,platform:weekly-brief"}], _flag_entries(env))

    def test_an_extra_env_entry_wins(self):
        env = _manager_env(
            "--set-json", 'operator.findingsReadPairs=["fleet-audit:weekly-brief"]',
            "--set-json", f'operator.extraEnv=[{{"name":"{_FLAG}","value":"platform:weekly-brief"}}]',
        )
        self.assertEqual([{"name": _FLAG, "value": "platform:weekly-brief"}], _flag_entries(env))

    def test_the_schema_refuses_an_entry_that_is_no_pair_of_dns_labels(self):
        for bad in (
            "fleet-audit", "fleet-audit:", ":weekly-brief", "fleet-audit:weekly-brief:more", "Fleet-Audit:weekly-brief",
            "fleet_audit:weekly-brief", "-x:weekly-brief", "fleet-audit:Weekly", "a" * 64 + ":weekly-brief", "fleet-audit:" + "b" * 64,
        ):
            with self.subTest(entry=bad), self.assertRaises(subprocess.CalledProcessError):
                _manager_env("--set-json", f'operator.findingsReadPairs=["{bad}"]')


if __name__ == "__main__":
    unittest.main()
