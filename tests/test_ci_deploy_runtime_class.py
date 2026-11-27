"""The smoke pipeline's Helm release pins the standard runtime, not the sandbox.

`charts/kube-agents` defaults
`platformAgent.harness.experimental.shellSandbox.runtimeClassName` to `gvisor`,
so a release that passes no override sandboxes `<agent>-shell`, `AgentProfile`
workers, and A2A session pods under gVisor. On a CI pool cluster with no
`gvisor` RuntimeClass registered, the operator stops at its preflight check
with `RuntimeClassNotFound` and the rollout gate times out.

This failure is silent in the diff that causes it: nothing in `ci-deploy.sh`
mentions the sandbox, so the pipeline breaks the next time a chart default
moves. This pins the override, pins that the chart still needs it, and checks
with `helm template` that the default chart sets `shellSandbox.runtimeClassName`
to `gvisor` while leaving `deployment.availability` unset and that clearing the
key removes `runtimeClassName` from the rendered `PlatformAgent`.
"""

import pathlib
import re
import shutil
import subprocess
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_DEPLOY = _REPO_ROOT / "hack" / "ci-deploy.sh"
_CHART = _REPO_ROOT / "charts" / "kube-agents"

_RUNTIME_CLASS_KEY = "platformAgent.harness.experimental.shellSandbox.runtimeClassName"
_GVISOR_RUNTIME_CLASS = "gvisor"
_BASE_HELM_ARGS = (
    "--set-string",
    "platformAgent.harness.clusterName=c",
    "--set-string",
    "platformAgent.harness.location=us-central1",
    "--set-string",
    "platformAgent.harness.projectId=p",
)


class CiDeployRuntimeClassTest(unittest.TestCase):
    def test_helm_release_pins_the_runtime_class_empty(self) -> None:
        text = _CI_DEPLOY.read_text()
        self.assertRegex(
            text,
            re.escape(f"--set \"{_RUNTIME_CLASS_KEY}=\""),
            f"hack/ci-deploy.sh must pass --set {_RUNTIME_CLASS_KEY}= to the "
            "chart: the chart's default is gvisor, and CI pool clusters may "
            "have no gvisor RuntimeClass.",
        )

    def test_the_chart_default_is_still_the_sandbox(self) -> None:
        values = yaml.safe_load((_CHART / "values.yaml").read_text())
        pa = values["platformAgent"]
        sandbox_rc = pa["harness"]["experimental"]["shellSandbox"]["runtimeClassName"]
        availability_rc = pa["deployment"]["availability"]["runtimeClassName"]
        self.assertEqual(
            sandbox_rc,
            _GVISOR_RUNTIME_CLASS,
            "charts/kube-agents/values.yaml no longer defaults "
            "shellSandbox.runtimeClassName to gvisor; the --set in "
            "hack/ci-deploy.sh is now redundant and should go.",
        )
        self.assertEqual(
            availability_rc,
            "",
            "charts/kube-agents/values.yaml must leave "
            "deployment.availability.runtimeClassName empty by default so "
            "<agent>-gateway stays off gVisor.",
        )


class HelmRendersWithoutRuntimeClassTest(unittest.TestCase):
    """The override actually removes the field from the PlatformAgent, rather than setting it to "".

    `compactFields` drops an all-unset `experimental` block, so the empty value
    has to reach the template as empty rather than as the string "gvisor" that
    a mistyped key would leave in place. Only a real `helm` can show that, so
    this skips where the binary is absent (a contributor's laptop) and runs in
    CI, which installs one.
    """

    def _render_platform_agent(self, *extra_args: str) -> dict:
        if shutil.which("helm") is None:
            self.skipTest("helm not installed")
        rendered = subprocess.run(
            ["helm", "template", "t", str(_CHART), *_BASE_HELM_ARGS, *extra_args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        crs = [
            doc
            for doc in yaml.safe_load_all(rendered)
            if isinstance(doc, dict) and doc.get("kind") == "PlatformAgent"
        ]
        self.assertEqual(len(crs), 1, "the release renders one PlatformAgent")
        return crs[0]

    def test_default_rendered_cr_sandboxes_shell_sandbox_not_gateway(self) -> None:
        cr = self._render_platform_agent()
        spec = cr["spec"]
        sandbox = spec.get("harness", {}).get("experimental", {}).get("shellSandbox", {})
        self.assertEqual(sandbox.get("runtimeClassName"), _GVISOR_RUNTIME_CLASS)
        availability = spec.get("deployment", {}).get("availability")
        self.assertIsNone(availability, "default chart must not set deployment.availability.runtimeClassName")

    def test_rendered_cr_carries_no_runtime_class(self) -> None:
        cr = self._render_platform_agent("--set", f"{_RUNTIME_CLASS_KEY}=")
        self.assertNotIn("runtimeClassName", yaml.safe_dump(cr))


if __name__ == "__main__":
    unittest.main()
