"""Leftover shell sandbox claims are deleted by name, in teardown and before deploy (#1730).

The shell sandbox StatefulSet the operator renders keeps its two claims on
deletion (WhenDeleted: Retain): ``data-<sts>-0``, the sandbox's /opt/data, and
``sshd-<sts>-0``, its host keys. Nothing reaps them, not even the operator's
handleDeletion, and their templates carry no instance label. Left, they hand the
next lease's sandbox the last lease's files, so that lease's runs are not
independent of the earlier ones.

What these tests pin:

* ``hack/ci-teardown.sh`` Step 7 deletes ``data-platform-agent-shell-<n>`` and
  ``sshd-platform-agent-shell-<n>`` after Step 6, and no other claim; a failing
  kubectl is counted, never fatal.
* ``hack/ci-deploy.sh``'s ``delete_orphaned_shell_sandbox_claims`` deletes them
  only when no ``platform-agent-shell`` StatefulSet exists, never stops the
  deploy, and runs before the chart install.
* Both scripts' patterns name the claims the operator's templates produce.

They reuse tests/test_ci_nats_claims.py's kubectl stub and script extraction.
"""

import pathlib
import re
import unittest

from tests.test_ci_nats_claims import _CI_DEPLOY, _CI_TEARDOWN, _NAMESPACE, _claim_deletes, _run, _teardown_script

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SHELL_MANIFESTS = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "shell_sandbox_manifests.go"

_SHELL_CLAIMS = (
    "persistentvolumeclaim/data-platform-agent-shell-0",
    "persistentvolumeclaim/sshd-platform-agent-shell-0",
)
# Claims a prefix-only or broader match would wrongly take.
_OTHER_CLAIMS = (
    "persistentvolumeclaim/platform-agent-data",
    "persistentvolumeclaim/data-platform-agent-shell-backup",
    "persistentvolumeclaim/data-platform-agent-shellx-0",
    "persistentvolumeclaim/keys-platform-agent-shell-0",
    "persistentvolumeclaim/hindsight-data-0",
)
_STATEFULSET = "statefulset.apps/platform-agent-shell"

_DEPLOY_FUNCTION_RE = re.compile(r"^delete_orphaned_shell_sandbox_claims\(\) \{\n.*?^\}\n", re.MULTILINE | re.DOTALL)
_DEPLOY_CONSTANTS = (
    "PLATFORM_AGENT_CR_NAME",
    "SHELL_SANDBOX_STATEFULSET_NAME",
    "SHELL_SANDBOX_CLAIM_NAME_RE",
)


def _deploy_script():
    text = _CI_DEPLOY.read_text(encoding="utf-8")
    lines = []
    for name in _DEPLOY_CONSTANTS:
        match = re.search(rf"^readonly {name}=.*$", text, re.MULTILINE)
        assert match, f"hack/ci-deploy.sh no longer declares readonly {name}"
        lines.append(match.group(0))
    function = _DEPLOY_FUNCTION_RE.search(text)
    assert function, "hack/ci-deploy.sh no longer defines delete_orphaned_shell_sandbox_claims"
    return (
        "set -euo pipefail\n"
        + "\n".join(lines)
        + "\n"
        + function.group(0)
        + "delete_orphaned_shell_sandbox_claims\necho REACHED_END\n"
    )


def _deleted(calls):
    return sorted(a for c in _claim_deletes(calls) for a in c.split() if a.startswith("persistentvolumeclaim/"))


class TeardownShellSandboxClaimsTest(unittest.TestCase):
    def test_deletes_both_shell_claims_by_name_and_nothing_else(self):
        proc, calls = _run(_teardown_script(), _SHELL_CLAIMS + _OTHER_CLAIMS)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(_deleted(calls), sorted(_SHELL_CLAIMS))
        for call in _claim_deletes(calls):
            argv = call.split()
            self.assertIn("--ignore-not-found", argv)
            self.assertIn(_NAMESPACE, argv)
            self.assertIn("--wait=false", argv)
        self.assertIn("✓ Shell sandbox claim delete (0 failed of 2 found)", proc.stdout)

    def test_shell_claims_are_deleted_after_the_nats_claims(self):
        proc, calls = _run(_teardown_script(), ("persistentvolumeclaim/data-platform-agent-a2a-nats-0",) + _SHELL_CLAIMS)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        deletes = _claim_deletes(calls)
        nats = next(i for i, c in enumerate(deletes) if "a2a-nats" in c)
        shell = next(i for i, c in enumerate(deletes) if "-shell-" in c)
        self.assertLess(nats, shell, deletes)

    def test_failure_is_counted_and_never_fatal(self):
        for label, kwargs in (("delete", {"kubectl_exit": 1}), ("list", {"get_exit": 1})):
            with self.subTest(failing=label):
                proc, _ = _run(_teardown_script(), _SHELL_CLAIMS, **kwargs)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("✗ Shell sandbox claim delete", proc.stdout)

    def test_strict_mode_reds_on_a_failed_delete(self):
        proc, _ = _run(_teardown_script(), _SHELL_CLAIMS, kubectl_exit=1, extra_env={"CI_TEARDOWN_STRICT": "1"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Shell sandbox claim delete", proc.stdout)

    def test_the_nats_step_leaves_the_shell_claims_to_step_7(self):
        proc, _ = _run(_teardown_script(), _SHELL_CLAIMS)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("✓ NATS claim delete (0 failed of 0 found)", proc.stdout)
        self.assertIn("✓ Shell sandbox claim delete (0 failed of 2 found)", proc.stdout)

    def test_no_claims_is_a_clean_step(self):
        proc, calls = _run(_teardown_script(), _OTHER_CLAIMS)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("✓ Shell sandbox claim delete (0 failed of 0 found)", proc.stdout)
        self.assertEqual(_deleted(calls), [])


class DeployOrphanedShellSandboxClaimsTest(unittest.TestCase):
    def test_deletes_leftover_claims_when_no_statefulset_exists(self):
        proc, calls = _run(_deploy_script(), _SHELL_CLAIMS + _OTHER_CLAIMS)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED_END", proc.stdout)
        self.assertEqual(_deleted(calls), sorted(_SHELL_CLAIMS))
        for call in _claim_deletes(calls):
            self.assertIn("--ignore-not-found", call.split())
            self.assertIn(_NAMESPACE, call.split())
            # A pod left from an interrupted recreate may still hold the claim.
            self.assertIn("--wait=false", call.split())

    def test_leaves_claims_a_live_statefulset_owns(self):
        proc, calls = _run(_deploy_script(), _SHELL_CLAIMS, sts=_STATEFULSET + "\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED_END", proc.stdout)
        self.assertEqual(_claim_deletes(calls), [])
        self.assertFalse([c for c in calls if c.startswith("kubectl get persistentvolumeclaims")], calls)

    def test_an_unreadable_statefulset_leaves_claims_and_continues(self):
        proc, calls = _run(_deploy_script(), _SHELL_CLAIMS, get_exit=1)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED_END", proc.stdout)
        self.assertEqual(_claim_deletes(calls), [])

    def test_a_failed_delete_never_stops_the_deploy(self):
        proc, _ = _run(_deploy_script(), _SHELL_CLAIMS, kubectl_exit=1)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("REACHED_END", proc.stdout)
        self.assertIn("could not delete", proc.stdout)

    def test_the_call_precedes_the_chart_install(self):
        text = _CI_DEPLOY.read_text(encoding="utf-8")
        call = re.search(r"^delete_orphaned_shell_sandbox_claims$", text, re.MULTILINE)
        install = text.find('helm upgrade --install "${HELM_RELEASE_NAME}"')
        self.assertIsNotNone(call, "delete_orphaned_shell_sandbox_claims is never called")
        self.assertNotEqual(install, -1)
        self.assertLess(call.start(), install)


class ClaimNamesMatchTheOperatorTest(unittest.TestCase):
    def test_the_patterns_name_the_operators_claim_templates(self):
        """The template names and the StatefulSet suffix are read from the operator,
        so a rename there fails here instead of leaving the claims behind."""
        go = _SHELL_MANIFESTS.read_text(encoding="utf-8")
        data = re.search(r'shellSandboxDataVolume\s*=\s*"([^"]+)"', go)
        sshd = re.search(r'shellSandboxSshdVolume\s*=\s*"([^"]+)"', go)
        suffix = re.search(r'return agent\.Name \+ "(-[^"]+)"\n\}', go[go.index("func shellSandboxName(") :])
        self.assertTrue(data and sshd and suffix, "shell_sandbox_manifests.go no longer declares the names this test reads")
        deploy = _CI_DEPLOY.read_text(encoding="utf-8")
        cr_name = re.search(r'^readonly PLATFORM_AGENT_CR_NAME="([^"]+)"$', deploy, re.MULTILINE)
        self.assertIsNotNone(cr_name, "hack/ci-deploy.sh no longer declares PLATFORM_AGENT_CR_NAME")
        # Teardown spells the CR name out; it must be the one deploy installs.
        sts = cr_name.group(1) + suffix.group(1)
        teardown = re.search(r"^readonly SHELL_CLAIM_NAME_RE='(.*)'$", _CI_TEARDOWN.read_text(encoding="utf-8"), re.MULTILINE)
        self.assertIsNotNone(teardown)
        for template in (data.group(1), sshd.group(1)):
            with self.subTest(template=template):
                self.assertRegex(f"persistentvolumeclaim/{template}-{sts}-0", teardown.group(1))
        self.assertIn(f'SHELL_SANDBOX_STATEFULSET_NAME="${{PLATFORM_AGENT_CR_NAME}}{suffix.group(1)}"', deploy)


if __name__ == "__main__":
    unittest.main()
