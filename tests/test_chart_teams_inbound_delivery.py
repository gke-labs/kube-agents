"""The chart renders `spec.integration.teams.inbound.delivery` from the values.

The chart default, an empty delivery, renders no key, so the PlatformAgent of
an install that never set it is the one it had and the CRD's default decides.
A named delivery renders quoted, inside the inbound block, which renders only
while inbound.enabled is true. `lookup` is empty under `helm template`, so the
CRD guard passes; the tests need a helm binary.

Run: python3 -m unittest discover -s tests -p 'test_chart_teams_inbound_delivery.py' -v
"""

import pathlib
import shutil
import subprocess
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_DELIVERY = "platformAgent.integration.teams.inbound.delivery"
_INBOUND_ON = ["--set", "platformAgent.integration.teams.inbound.enabled=true"]
_REQUIRED = [
    "--set", "platformAgent.harness.clusterName=ci-cluster",
    "--set", "platformAgent.harness.location=us-central1",
    "--set", "platformAgent.harness.projectId=ci-project",
    "--set", "platformAgent.integration.teams.enabled=true",
    "--set", "platformAgent.integration.teams.tenantId=00000000-0000-0000-0000-000000000000",
]


@unittest.skipUnless(shutil.which("helm"), "helm not installed")
class TeamsInboundDeliveryRenderTest(unittest.TestCase):
    def _render(self, *extra):
        return subprocess.run(
            ["helm", "template", "test-release", str(_CHART), *_REQUIRED, *extra,
             "--show-only", "templates/platform-agent-cr.yaml"],
            capture_output=True, text=True, check=False,
        )

    def _teams_of(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for document in yaml.safe_load_all(proc.stdout):
            if isinstance(document, dict) and document.get("kind") == "PlatformAgent":
                return document["spec"]["integration"]["teams"]
        self.fail("no PlatformAgent in the render")

    def test_the_default_renders_no_delivery(self):
        self.assertEqual(self._teams_of(self._render(*_INBOUND_ON))["inbound"], {"enabled": True})

    def test_an_empty_delivery_renders_what_the_default_does(self):
        default = self._render(*_INBOUND_ON)
        empty = self._render(*_INBOUND_ON, "--set", f"{_DELIVERY}=")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(empty.stdout, default.stdout)

    def test_socket_renders_the_delivery_quoted(self):
        proc = self._render(*_INBOUND_ON, "--set", f"{_DELIVERY}=socket")
        self.assertEqual(self._teams_of(proc)["inbound"], {"enabled": True, "delivery": "socket"})
        self.assertIn('\n        delivery: "socket"\n', proc.stdout)

    def test_https_renders_the_delivery_quoted(self):
        proc = self._render(*_INBOUND_ON, "--set", f"{_DELIVERY}=https")
        self.assertEqual(self._teams_of(proc)["inbound"], {"enabled": True, "delivery": "https"})
        self.assertIn('\n        delivery: "https"\n', proc.stdout)

    def test_a_delivery_without_the_receiver_renders_no_inbound_block(self):
        self.assertNotIn("inbound", self._teams_of(self._render("--set", f"{_DELIVERY}=socket")))

    def test_the_schema_refuses_a_delivery_outside_the_enum(self):
        proc = self._render(*_INBOUND_ON, "--set", f"{_DELIVERY}=websocket")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("delivery", proc.stderr)


if __name__ == "__main__":
    unittest.main()
