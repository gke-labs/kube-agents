"""operator.agentSchedules.enabled is the off-switch for the AgentSchedule reconciler.

The operator runs AgentSchedules (and holds the schedule source's trigger grants on the bus)
unless its controller manager runs with A2A_AGENT_SCHEDULES=false. The chart value is the
supported way to set that; on (the default) renders no entry at all, and operator.extraEnv
still works and wins. The render tests need a helm binary.

Run: python3 -m unittest discover -s tests -p 'test_chart_agent_schedules.py' -v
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
_FLAG = "A2A_AGENT_SCHEDULES"


class AgentSchedulesValueTest(unittest.TestCase):
    """Readable without helm."""

    def test_on_by_default(self):
        values = yaml.safe_load((_CHART / "values.yaml").read_text())
        self.assertIs(values["operator"]["agentSchedules"]["enabled"], True)

    def test_the_schema_takes_a_boolean_and_nothing_else(self):
        schema = json.loads((_CHART / "values.schema.json").read_text())
        d = schema["properties"]["operator"]["properties"]["agentSchedules"]
        self.assertEqual(d["properties"], {"enabled": {"type": "boolean"}})
        self.assertIs(d["additionalProperties"], False)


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
class AgentSchedulesRenderTest(unittest.TestCase):
    def test_default_sets_no_flag(self):
        """On is the operator's own default, so the chart says nothing."""
        self.assertEqual([], _flag_entries(_manager_env()))

    def test_disabled_sets_the_flag_to_the_string_false(self):
        self.assertEqual([{"name": _FLAG, "value": "false"}],
                         _flag_entries(_manager_env("--set", "operator.agentSchedules.enabled=false")))

    def test_an_extra_env_false_keeps_an_install_off(self):
        """An install that turned schedules off through extraEnv before the value existed stays off."""
        env = _manager_env("--set", f"operator.extraEnv[0].name={_FLAG}",
                           "--set-string", "operator.extraEnv[0].value=false")
        self.assertEqual([{"name": _FLAG, "value": "false"}], _flag_entries(env))

    def test_an_extra_env_entry_replaces_the_value_rather_than_duplicating_it(self):
        env = _manager_env("--set", "operator.agentSchedules.enabled=false",
                           "--set", f"operator.extraEnv[0].name={_FLAG}",
                           "--set-string", "operator.extraEnv[0].value=true")
        self.assertEqual([{"name": _FLAG, "value": "true"}], _flag_entries(env))


if __name__ == "__main__":
    unittest.main()
