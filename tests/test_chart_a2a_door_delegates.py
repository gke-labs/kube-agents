"""platformAgent.integration.a2aDoor.delegateAllowedUsers reaches the PlatformAgent.

The chart renders the list under spec.integration.a2aDoor, where the operator reads it
and renders each door class's entries for the A2A gateway. An empty list renders no
a2aDoor block at all: no list for a door class means none of its callers may delegate,
which is every install's behaviour without the value. The schema takes only the three
door classes. The render tests need a helm binary.

Run: python3 -m unittest discover -s tests -p 'test_chart_a2a_door_delegates.py' -v
"""

import shutil
import subprocess
import unittest

from _rendered_manifests import CHART, CHART_RELEASE, CHART_SETS, REPO_ROOT, rendered_chart

_HELM = shutil.which("helm")
_KEY = "platformAgent.integration.a2aDoor.delegateAllowedUsers"


def _platform_agent(docs):
    for doc in docs:
        if doc.get("kind") == "PlatformAgent":
            return doc
    raise AssertionError("the chart rendered no PlatformAgent")


@unittest.skipUnless(_HELM, "helm is not installed")
class A2ADoorDelegatesRenderTest(unittest.TestCase):
    def test_the_list_renders_under_integration(self):
        agent = _platform_agent(rendered_chart((
            f"{_KEY}[0].backend=a2a",
            f"{_KEY}[0].user=external-agent",
            f"{_KEY}[1].backend=a2a-google",
            f"{_KEY}[1].user=Dev@Example.com",
        )))
        self.assertEqual(
            agent["spec"]["integration"]["a2aDoor"],
            {"delegateAllowedUsers": [
                {"backend": "a2a", "user": "external-agent"},
                {"backend": "a2a-google", "user": "Dev@Example.com"},
            ]},
        )

    def test_no_list_renders_no_block(self):
        agent = _platform_agent(rendered_chart())
        self.assertNotIn("a2aDoor", agent["spec"].get("integration", {}))

    def test_the_schema_refuses_another_backend(self):
        args = [_HELM, "template", CHART_RELEASE, str(REPO_ROOT / CHART)]
        for value in (*CHART_SETS, f"{_KEY}[0].backend=slack", f"{_KEY}[0].user=U1"):
            args += ["--set", value]
        out = subprocess.run(args, capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0, "a non-door backend rendered")
        self.assertIn("a2aDoor", out.stderr)


if __name__ == "__main__":
    unittest.main()
