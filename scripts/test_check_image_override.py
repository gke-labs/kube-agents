"""Tests for scripts/dev/check_image_override.py."""

import importlib.util
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path

_PATH = Path(__file__).resolve().parent / "dev" / "check_image_override.py"
_spec = importlib.util.spec_from_file_location("check_image_override", _PATH)
check = importlib.util.module_from_spec(_spec)
sys.modules["check_image_override"] = check
_spec.loader.exec_module(check)

AR = "us-east4-docker.pkg.dev/proj/kube-agents"


class FakeRunner:
    """Answers `gcloud artifacts docker images describe` from a set of existing refs, and `helm history`."""

    def __init__(self, existing=(), revisions=None, helm_rc=0, deployed=None, operator_env=None, gcloud_error=None, deployments=None):
        self.existing = set(existing)
        self.revisions = revisions
        self.helm_rc = helm_rc
        self.deployed = deployed
        self.operator_env = operator_env or {}
        self.gcloud_error = gcloud_error
        self.deployments = deployments
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        if cmd[:4] == ["gcloud", "artifacts", "docker", "images"]:
            ref = cmd[5]
            if self.gcloud_error:
                return subprocess.CompletedProcess(cmd, 1, "", self.gcloud_error)
            if ref in self.existing:
                return subprocess.CompletedProcess(cmd, 0, "sha256:abc\n", "")
            return subprocess.CompletedProcess(cmd, 1, "", f"ERROR: (gcloud.artifacts.docker.images.describe) NOT_FOUND: {ref}")
        if cmd[:2] == ["helm", "history"]:
            rows = [{"revision": r, "status": "deployed" if r == self.deployed else "superseded"} for r in (self.revisions or [])]
            return subprocess.CompletedProcess(cmd, self.helm_rc, json.dumps(rows), "")
        if cmd[:3] == ["kubectl", "get", "deployment"]:
            if self.deployments is not None:
                body = {"items": self.deployments}
            else:
                env = [{"name": k, "value": v} for k, v in self.operator_env.items()]
                body = {"items": [{"spec": {"template": {"spec": {"containers": [{"name": "manager", "env": env}]}}}}]}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(body), "")
        raise AssertionError(f"unexpected command {cmd}")


def _main(argv, runner):
    out, err = io.StringIO(), io.StringIO()
    rc = check.main(argv, run=runner, out=out, err=err)
    return rc, out.getvalue(), err.getvalue()


class DeriveTest(unittest.TestCase):
    def test_the_broker_and_bridge_follow_the_agent_images_path_and_tag(self):
        got = check.derived_images(f"{AR}/platform-agent:t1", None, None)
        self.assertEqual([d.ref for d in got], [f"{AR}/credential-proxy:t1", f"{AR}/hermes-bridge:t1"])

    def test_a_digest_pinned_agent_image_derives_the_broker_from_the_cr_tag_else_latest(self):
        got = check.derived_images(f"{AR}/platform-agent@sha256:abc", None, None)
        self.assertEqual(got[0].ref, f"{AR}/credential-proxy:latest")
        self.assertIsNone(got[1].ref)
        got = check.derived_images(f"{AR}/platform-agent@sha256:abc", None, None, cr_tag="0.45.0")
        self.assertEqual(got[0].ref, f"{AR}/credential-proxy:0.45.0")

    def test_a_custom_agent_name_gains_a_suffixed_broker_and_takes_the_bridge_from_the_release_set(self):
        """resolveCredentialProxyImage renames only platform-agent; any other name gains -credential-proxy."""
        got = check.derived_images(f"{AR}/my-agent:t1", None, None)
        self.assertEqual(got[0].ref, f"{AR}/my-agent-credential-proxy:t1")
        self.assertIsNone(got[1].ref)

    def test_a_tag_and_digest_ref_derives_the_bridge_at_the_tag(self):
        """imageRefHasTag counts a tag before the digest, and deriveImageFromOperator keeps it."""
        got = check.derived_images(f"{AR}/platform-agent:v1@sha256:abc", None, None)
        self.assertEqual(got[1].ref, f"{AR}/hermes-bridge:v1")

    def test_pins_replace_the_derivation(self):
        got = check.derived_images(f"{AR}/platform-agent:t1", "ghcr.io/x/credential-proxy:0.45.0", "ghcr.io/x/hermes-bridge:0.45.0")
        self.assertEqual([d.ref for d in got], ["ghcr.io/x/credential-proxy:0.45.0", "ghcr.io/x/hermes-bridge:0.45.0"])


class MainTest(unittest.TestCase):
    def test_an_agent_only_build_is_refused_with_the_pin_flags(self):
        """#6155's kubeagents-demo outage, 2026-12-09: only platform-agent was built under the dev tag."""
        runner = FakeRunner(existing={f"{AR}/platform-agent:t1"})
        rc, _, err = _main(["--agent-image", f"{AR}/platform-agent:t1"], runner)
        self.assertEqual(rc, 1)
        self.assertIn(f"MISSING credential broker: {AR}/credential-proxy:t1", err)
        self.assertIn(f"MISSING hermes-bridge: {AR}/hermes-bridge:t1", err)
        self.assertIn("--set-string credentialProxy.image.repository=<repository> --set-string credentialProxy.image.tag=<tag>", err)
        self.assertIn("--set-string hermesBridge.image.repository=<repository>", err)

    def test_all_three_built_passes(self):
        runner = FakeRunner(existing={f"{AR}/credential-proxy:t1", f"{AR}/hermes-bridge:t1"})
        rc, out, err = _main(["--agent-image", f"{AR}/platform-agent:t1"], runner)
        self.assertEqual(rc, 0, err)
        self.assertIn("credential broker: " + f"{AR}/credential-proxy:t1: exists", out)

    def test_a_pin_outside_artifact_registry_is_reported_unchecked_not_missing(self):
        runner = FakeRunner(existing={f"{AR}/hermes-bridge:t1"})
        rc, out, _ = _main(
            ["--agent-image", f"{AR}/platform-agent:t1", "--proxy-image", "ghcr.io/x/credential-proxy:0.45.0"], runner
        )
        self.assertEqual(rc, 0)
        self.assertIn("(pinned): not checked (not an Artifact Registry image", out)

    def test_a_sandbox_pin_to_a_missing_image_is_refused_naming_the_cr_field(self):
        runner = FakeRunner(existing={f"{AR}/credential-proxy:t1", f"{AR}/hermes-bridge:t1"})
        rc, _, err = _main(["--agent-image", f"{AR}/platform-agent:t1", "--sandbox-image", f"{AR}/agent-sandbox:t1"], runner)
        self.assertEqual(rc, 1)
        self.assertIn(f"MISSING shell sandbox: {AR}/agent-sandbox:t1", err)
        self.assertIn("spec.harness.experimental.shellSandbox.image: <repository>:<tag>", err)
        # The sandbox is a CR field, not a chart value: its fix is not a --set-string flag.
        [line] = [line for line in err.splitlines() if line.startswith("MISSING shell sandbox")]
        self.assertNotIn("--set-string", line)

    def test_a_sandbox_pin_to_an_existing_image_passes(self):
        runner = FakeRunner(existing={f"{AR}/credential-proxy:t1", f"{AR}/hermes-bridge:t1", f"{AR}/agent-sandbox:t1"})
        rc, out, err = _main(["--agent-image", f"{AR}/platform-agent:t1", "--sandbox-image", f"{AR}/agent-sandbox:t1"], runner)
        self.assertEqual(rc, 0, err)
        self.assertIn(f"shell sandbox: {AR}/agent-sandbox:t1 (pinned): exists", out)

    def test_a_sandbox_pin_outside_artifact_registry_is_not_checked(self):
        runner = FakeRunner(existing={f"{AR}/credential-proxy:t1", f"{AR}/hermes-bridge:t1"})
        rc, out, err = _main(["--agent-image", f"{AR}/platform-agent:t1", "--sandbox-image", "ghcr.io/x/agent-sandbox:0.54.0"], runner)
        self.assertEqual(rc, 0, err)
        self.assertIn("shell sandbox: ghcr.io/x/agent-sandbox:0.54.0 (pinned): not checked", out)

    def test_no_sandbox_flag_checks_no_sandbox_image(self):
        runner = FakeRunner(existing={f"{AR}/credential-proxy:t1", f"{AR}/hermes-bridge:t1"})
        rc, out, err = _main(["--agent-image", f"{AR}/platform-agent:t1"], runner)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("shell sandbox", out + err)
        self.assertFalse([c for c in runner.calls if "agent-sandbox" in " ".join(c)])

    def test_an_agent_image_with_no_tag_is_a_usage_error(self):
        rc, _, err = _main(["--agent-image", f"{AR}/platform-agent"], FakeRunner())
        self.assertEqual(rc, 2)
        self.assertIn("has no tag", err)

    def test_a_registry_that_cannot_be_asked_is_not_checked_rather_than_missing(self):
        runner = FakeRunner(gcloud_error="ERROR: (gcloud.auth) You do not currently have an active account selected.")
        rc, out, err = _main(["--agent-image", f"{AR}/platform-agent:t1"], runner)
        self.assertEqual(rc, 0)
        self.assertNotIn("MISSING", err)
        self.assertEqual(out.count("not checked"), 2)

    def test_pins_already_on_the_operator_replace_the_derivation(self):
        """CREDENTIAL_PROXY_IMAGE / A2A_BRIDGE_IMAGE on the operator win, so the derived images are never pulled."""
        pins = {"CREDENTIAL_PROXY_IMAGE": f"{AR}/credential-proxy:base", "A2A_BRIDGE_IMAGE": f"{AR}/hermes-bridge:base"}
        runner = FakeRunner(existing=set(pins.values()), operator_env=pins)
        rc, out, err = _main(["--agent-image", f"{AR}/platform-agent:t1", "--context", "ctx"], runner)
        self.assertEqual(rc, 0, err)
        self.assertIn(f"{AR}/credential-proxy:base (pinned): exists", out)
        self.assertIn(f"{AR}/hermes-bridge:base (pinned): exists", out)


class OperatorPinsTest(unittest.TestCase):
    """The pins come from the operator's manager container, last entry winning, empty clearing (#8794 review)."""

    @staticmethod
    def _deployment(*containers):
        return {"spec": {"template": {"spec": {"containers": list(containers)}}}}

    def test_selects_the_operator_by_label(self):
        runner = FakeRunner(deployments=[])
        check.operator_pins("ns", "ctx", runner)
        self.assertIn("-l", runner.calls[0])
        self.assertIn(check.OPERATOR_DEPLOYMENT_SELECTOR, runner.calls[0])

    def test_reads_only_the_manager_container(self):
        sidecar = {"name": "kube-rbac-proxy", "env": [{"name": "CREDENTIAL_PROXY_IMAGE", "value": f"{AR}/credential-proxy:stray"}]}
        manager = {"name": "manager", "env": []}
        pins = check.operator_pins("ns", "ctx", FakeRunner(deployments=[self._deployment(sidecar, manager)]))
        self.assertEqual(pins, {})

    def test_an_empty_later_entry_clears_the_pin(self):
        manager = {"name": "manager", "env": [
            {"name": "CREDENTIAL_PROXY_IMAGE", "value": f"{AR}/credential-proxy:chart"},
            {"name": "CREDENTIAL_PROXY_IMAGE", "value": ""},
            {"name": "A2A_BRIDGE_IMAGE", "value": f"{AR}/hermes-bridge:chart"},
            {"name": "A2A_BRIDGE_IMAGE", "valueFrom": {"configMapKeyRef": {"name": "x", "key": "y"}}},
        ]}
        pins = check.operator_pins("ns", "ctx", FakeRunner(deployments=[self._deployment(manager)]))
        self.assertEqual(pins, {})

    def test_the_last_non_empty_entry_wins(self):
        manager = {"name": "manager", "env": [
            {"name": "A2A_BRIDGE_IMAGE", "value": f"{AR}/hermes-bridge:chart"},
            {"name": "A2A_BRIDGE_IMAGE", "value": f"{AR}/hermes-bridge:extra"},
        ]}
        pins = check.operator_pins("ns", "ctx", FakeRunner(deployments=[self._deployment(manager)]))
        self.assertEqual(pins, {"A2A_BRIDGE_IMAGE": f"{AR}/hermes-bridge:extra"})


class HistoryTest(unittest.TestCase):
    ARGS = ["--agent-image", f"{AR}/platform-agent:t1", "--release", "kube-agents", "--context", "ctx"]
    BUILT = {f"{AR}/credential-proxy:t1", f"{AR}/hermes-bridge:t1"}

    def test_a_long_history_warns_and_names_the_revisions_an_upgrade_would_delete(self):
        """kubeagents-demo, 2026-12-09: an upgrade at the default --history-max pruned the baseline revision 12."""
        rc, _, err = _main(self.ARGS, FakeRunner(self.BUILT, revisions=list(range(3, 26))))
        self.assertEqual(rc, 0)
        self.assertIn("holds 23 revisions", err)
        self.assertIn("deletes revision(s) 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16", err)
        self.assertIn("Pass --history-max 0", err)

    def test_a_short_history_says_nothing(self):
        rc, _, err = _main(self.ARGS, FakeRunner(self.BUILT, revisions=[1, 2, 3]))
        self.assertEqual((rc, err), (0, ""))

    def test_the_last_deployed_revision_is_never_named(self):
        """removeLeastRecent keeps the deployed revision; after failed upgrades the next oldest goes instead."""
        warning = check.history_warning(list(range(1, 11)), deployed=1)
        self.assertIn("deletes revision(s) 2,", warning + ",")

    def test_history_at_the_limit_warns_about_the_oldest(self):
        self.assertIn("deletes revision(s) 1,", check.history_warning(list(range(1, 11))) + ",")

    def test_an_unreadable_history_still_says_to_pass_history_max_0(self):
        rc, _, err = _main(self.ARGS, FakeRunner(self.BUILT, helm_rc=1))
        self.assertEqual(rc, 0)
        self.assertIn("could not read helm history", err)

    def test_the_history_read_targets_the_given_context_and_namespace(self):
        runner = FakeRunner(self.BUILT, revisions=[1])
        _main(self.ARGS, runner)
        helm = [c for c in runner.calls if c[0] == "helm"][0]
        self.assertEqual(helm[:5], ["helm", "history", "kube-agents", "-n", "kubeagents-system"])
        self.assertIn("ctx", helm)


if __name__ == "__main__":
    unittest.main()
