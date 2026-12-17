"""The agent deploy must prove the tag it set reached the pod template.

scripts/confirm_agent_image.sh's header owns why the deploy needs this at all.
Four things are pinned here. That the workflow runs the read-back before the
rollout gate, and that its failure can still fail the job. That the read-back
covers every release image in the template, because the credential-proxy
sidecar is derived separately from the agent's own reference and the two can
come apart. That it identifies those images the way images.json does rather
than by registry prefix, which a mirrored install would break. And that the
script fails loudly when its own inputs are wrong, rather than exiting 0
having read nothing.
"""

import hashlib
import os
import pathlib
import re
import subprocess
import tempfile
import textwrap
import unittest

import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_UPGRADE_SCRIPT = _ROOT / "upgrade.sh"
_SCRIPT = _ROOT / "scripts" / "confirm_agent_image.sh"
_READINESS_SCRIPT = _ROOT / "scripts" / "release" / "wait_for_gke_readiness.sh"

_GATEWAY = "platform-agent-gateway"
# upgrade.sh spells the gateway through installer_common.sh's constant, so the
# gate is matched by the literal name or by the constant that holds it, the way
# test_gateway_rollout_budgets.py's rollout_gate_pattern does.
_GATEWAY_GATE = re.compile(
    r'rollout status "?deployment/(?:platform-agent-gateway|\$\{PLATFORM_AGENT_DEPLOYMENT\})'
)
_TAG = "f1908801e545abffd967d3b8bf34d58833f5d945"
_OLD = "a1456a4b0b5b60090b96bd70edb030a53873768d"
# The digest reference of the operator image that the stager init container runs.
_STAGER_DIGEST = "sha256:" + "5" * 64

_GHCR = "ghcr.io/gke-labs/kube-agents"
_MIRROR = "europe-docker.pkg.dev/acme/mirror"


class DeployWorkflowWiringTest(unittest.TestCase):
    """Where the read-back sits in the upgrade and deploy flow."""

    def setUp(self):
        self.text = _UPGRADE_SCRIPT.read_text()

    def test_the_deploy_confirms_the_tag_it_set(self):
        self.assertIn(_SCRIPT.name, self.text)

    def test_the_confirmation_precedes_the_rollout_gate(self):
        # Ordering is not cosmetic; past the gate the job has already reported success.
        confirm = self.text.index(_SCRIPT.name)
        gate = _GATEWAY_GATE.search(self.text)
        self.assertIsNotNone(gate, f"could not find the rollout gate for {_GATEWAY}")
        self.assertLess(
            confirm,
            gate.start(),
            "the tag confirmation must run before `kubectl rollout status`",
        )

    def test_the_confirmation_can_still_fail_the_job(self):
        # A guard whose failure is swallowed is worse than no guard.
        matching_lines = [
            line.strip()
            for line in self.text.splitlines()
            if _SCRIPT.name in line and not line.strip().startswith("#")
        ]
        self.assertTrue(
            matching_lines,
            f"no active invocation of {_SCRIPT.name} found in {_UPGRADE_SCRIPT.name}",
        )
        for line in matching_lines:
            self.assertNotRegex(
                line,
                r"(\|\|\s*(true|:|exit\s+0)|;\s*exit\s+0)\s*$",
                f"the confirmation's exit status must reach the caller and not be swallowed: {line}",
            )


class ReleaseReadinessDelegatesTest(unittest.TestCase):
    """The RC path asserts the same thing, and must do it the same way.

    wait_for_gke_readiness.sh had its own copy of this read-back. It matched on
    `.containers[*]` only and passed on the first container carrying the SHA, so
    an agent left behind by a credential-proxy that had rolled forward -- the
    skew the guard exists to name -- went green on the release path.
    """

    def setUp(self):
        self.text = _READINESS_SCRIPT.read_text()

    def test_it_calls_the_shared_confirmation(self):
        self.assertIn(_SCRIPT.name, self.text)

    def test_it_does_not_open_code_the_image_read_back(self):
        self.assertNotRegex(
            self.text,
            r"jsonpath='\{\.spec\.template\.spec\.containers\[\*\]\.image\}'",
            "a second, weaker expression of the image read-back has come back",
        )

    def test_the_confirmation_precedes_the_gateway_rollout_gate(self):
        confirm = self.text.index(_SCRIPT.name)
        gate = _GATEWAY_GATE.search(self.text)
        self.assertIsNotNone(gate, f"could not find the rollout gate for {_GATEWAY}")
        self.assertLess(confirm, gate.start())


class _StubKubectl:
    """Drives the script against a stub `kubectl` on PATH.

    Shared so the classes below exercise the script's real control flow rather
    than a transcription of it.
    """

    def _run(
        self,
        *templates,
        tag=_TAG,
        timeout="0",
        interval="0",
        cr_image=f"{_GHCR}/platform-agent",
        cr_phase="Ready",
        cr_reason="Reconciled",
        deployment_missing=False,
        images_json=None,
        agent_release="kube-agents",
        plugin_releases="",
        declared_sidecars="",
        sidecar_owner="platform-agent",
        operator_env=None,
    ):
        """Run the script against one or more stubbed reads of the template.

        `operator_env` is the controller manager's env as `NAME=value` lines,
        which answers the script's read of the operator Deployment; None reads
        as no operator Deployment under the label.

        Each `name=image` listing answers one `kubectl get deployment` call, the
        last repeating once they run out, so a sequence exercises the poll. The
        two CR reads on the failure path are answered separately, from
        `cr_image` and `cr_phase`, and do not consume one — they are what the
        script uses to tell a CR that is wrong from an operator that never
        reconciled. `deployment_missing` makes the template read fail the way a
        real cluster does, on stderr, which is a third outcome again.

        A zero timeout makes the failure paths immediate: the loop checks for
        success before it checks the deadline, so the passing cases are
        unaffected. Tests that need the loop to go round pass their own.
        """
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        stub_dir = pathlib.Path(holder.name)

        for index, template in enumerate(templates):
            (stub_dir / f"read-{index}").write_text(textwrap.dedent(template).strip() + "\n")
        if operator_env is not None:
            (stub_dir / "operator-env").write_text(textwrap.dedent(operator_env).strip() + "\n")

        if deployment_missing:
            template_branch = textwrap.dedent(
                f"""\
                echo 'Error from server (NotFound): deployments.apps "{_GATEWAY}" not found' >&2
                exit 1
                """
            )
        else:
            # Refuse a template read that does not ask for image volumes, so the
            # tests below go red if the range is dropped rather than passing on
            # a listing the stub would print whatever it was asked.
            template_branch = textwrap.dedent(
                f"""\
                if [[ "$*" != *'volumes[*]}}{{.name}}={{.image.reference}}'* ]]; then
                  echo 'stub kubectl: the template read does not cover image volumes' >&2
                  exit 1
                fi
                count_file="{stub_dir}/calls"
                count=$(cat "$count_file" 2>/dev/null || echo 0)
                echo $((count + 1)) >"$count_file"
                last={len(templates) - 1}
                [ "$count" -gt "$last" ] && count="$last"
                cat "{stub_dir}/read-${{count}}"
                """
            )

        kubectl = stub_dir / "kubectl"
        kubectl.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                if [[ "$*" == *kube-agents-operator* ]]; then
                  if [[ "$*" != *'containers[?(@.name=="manager")]'* ]]; then
                    echo 'stub kubectl: the operator read does not name the manager container' >&2
                    exit 1
                  fi
                  cat "{stub_dir}/operator-env" 2>/dev/null
                  exit 0
                fi
                if [[ "$*" == *release-name* && "$*" == *platformagent* ]]; then
                  printf '%s\\n' '{agent_release}'
                  exit 0
                fi
                if [[ "$*" == *agentplugin* ]]; then
                  printf '%s\\n' '{plugin_releases}'
                  exit 0
                fi
                if [[ "$*" == *ownerReferences* ]]; then
                  echo 'platform-agent'
                  exit 0
                fi
                if [[ "$*" == *sidecars* ]]; then
                  if [[ "$*" == *'platformagent/{sidecar_owner}'* ]]; then
                    printf '%s\\n' '{declared_sidecars}'
                  fi
                  exit 0
                fi
                if [[ "$*" == *status.phase* ]]; then
                  echo '  platform-agent: {cr_phase}'
                  echo '    Ready=False {cr_reason}'
                  exit 0
                fi
                if [[ "$*" == *platformagent* ]]; then
                  echo 'platform-agent={cr_image}={tag}'
                  exit 0
                fi
                """
            )
            + template_branch
        )
        kubectl.chmod(0o755)

        env = dict(os.environ)
        env["PATH"] = f"{stub_dir}:{env['PATH']}"
        if images_json is not None:
            env["IMAGES_JSON"] = images_json
        env["AGENT_IMAGE_CONFIRM_TIMEOUT"] = timeout
        env["AGENT_IMAGE_CONFIRM_INTERVAL"] = interval
        result = subprocess.run(
            [str(_SCRIPT), "kubeagents-system", _GATEWAY, tag],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        calls_file = stub_dir / "calls"
        self.calls = int(calls_file.read_text()) if calls_file.exists() else 0
        return result


class ConfirmAgentImageScriptTest(_StubKubectl, unittest.TestCase):
    """What the script accepts and what it refuses."""

    def test_it_passes_when_every_release_image_carries_the_tag(self):
        result = self._run(
            f"""
            sandbox-credential-cleanup={_GHCR}/platform-agent:{_TAG}
            envoy-credential-proxy={_GHCR}/credential-proxy:{_TAG}
            platform-agent={_GHCR}/platform-agent:{_TAG}
            fluent-bit=docker.io/fluent/fluent-bit:5.2.1
            """
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("3 release image", result.stdout)

    def test_it_ignores_a_third_party_pin_on_its_own_registry(self):
        result = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            fluent-bit=docker.io/fluent/fluent-bit:5.2.1
            """
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_it_ignores_a_third_party_pin_mirrored_under_the_release_prefix(self):
        # The shape a single-prefix mirror renders: fluent-bit under the same
        # prefix as the release images, on its own upstream version. The script
        # header owns why that is what a mirror produces.
        result = self._run(
            f"""
            sandbox-credential-cleanup={_MIRROR}/platform-agent:{_TAG}
            envoy-credential-proxy={_MIRROR}/credential-proxy:{_TAG}
            platform-agent={_MIRROR}/platform-agent:{_TAG}
            fluent-bit={_MIRROR}/fluent-bit:5.2.1
            """
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("3 release image", result.stdout)

    def test_it_fails_when_a_plugin_image_volume_is_on_an_older_tag(self):
        """On a cluster with ImageVolumeSource the plugin image is a volume.

        The reference lives under .volumes[].image, not in a container, and a
        re-tag that left it behind is the same defect as a stale init
        container (#1808).
        """
        result = self._run(
            f"""
            sandbox-credential-cleanup={_GHCR}/platform-agent:{_TAG}
            platform-agent={_GHCR}/platform-agent:{_TAG}
            fluent-bit=docker.io/fluent/fluent-bit:5.2.1
            platform-agent-data-vol=
            plugin-pubsubplatform={_GHCR}/pubsub-platform:{_OLD}
            """,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"plugin-pubsubplatform: {_GHCR}/pubsub-platform:{_OLD}", result.stdout)
        self.assertIn("Only plugin images are off the tag", result.stdout)
        self.assertIn("--set plugins.<name>.image.tag", result.stdout)

    def test_a_sidecar_the_cr_declares_is_not_judged(self):
        """An install can declare its own Hermes bridge on
        spec.deployment.sidecars (the operator then renders none), a release image (built from the agent image
        of its own commit) whose tag no deploy of this release sets. It is
        reported and left out of the verdict; the same container with no
        declaration behind it is judged like any other release image.
        """
        listing = f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            hermes-bridge={_GHCR}/hermes-bridge:{_OLD}
            """
        result = self._run(listing, declared_sidecars="hermes-bridge")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("all 1 release image(s)", result.stdout)
        self.assertIn("sidecar declared on the PlatformAgent", result.stdout)
        self.assertIn(f"hermes-bridge: {_GHCR}/hermes-bridge:{_OLD}", result.stdout)

        undeclared = self._run(listing)
        self.assertEqual(undeclared.returncode, 1, undeclared.stdout + undeclared.stderr)
        self.assertIn(f"hermes-bridge: {_GHCR}/hermes-bridge:{_OLD}", undeclared.stdout)

        # Only the owning CR's declaration counts: a sidecar of that name on
        # another PlatformAgent in the namespace does not take this
        # Deployment's container out of the verdict.
        other = self._run(listing, declared_sidecars="hermes-bridge", sidecar_owner="other-agent")
        self.assertEqual(other.returncode, 1, other.stdout + other.stderr)
        self.assertIn(f"hermes-bridge: {_GHCR}/hermes-bridge:{_OLD}", other.stdout)

    def test_the_stager_on_the_operator_image_is_not_judged(self):
        """Where plugins are staged, the operator renders an init container
        that installs the staging copier from its own image, by digest. That
        reference has no tag and does not move with the agent, so a deploy
        must not red on it; a container of the name on any other release image
        is judged like the rest.
        """
        listing = f"""
            sandbox-credential-cleanup={_GHCR}/platform-agent:{_TAG}
            kube-agents-stager={_GHCR}/k8s-operator@{_STAGER_DIGEST}
            stage-pubsubplatform={_GHCR}/pubsub-platform:{_TAG}
            platform-agent={_GHCR}/platform-agent:{_TAG}
            """
        result = self._run(listing)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("all 3 release image(s)", result.stdout)
        self.assertIn(f"kube-agents-stager: {_GHCR}/k8s-operator@{_STAGER_DIGEST} (the operator's own image", result.stdout)

        mirrored = self._run(listing.replace(_GHCR, _MIRROR))
        self.assertEqual(mirrored.returncode, 0, mirrored.stdout + mirrored.stderr)

        by_tag = self._run(listing.replace(f"k8s-operator@{_STAGER_DIGEST}", f"k8s-operator:{_OLD}"))
        self.assertEqual(by_tag.returncode, 0, by_tag.stdout + by_tag.stderr)

        other_image = self._run(
            f"""
            kube-agents-stager={_GHCR}/platform-agent:{_OLD}
            platform-agent={_GHCR}/platform-agent:{_TAG}
            """
        )
        self.assertEqual(other_image.returncode, 1, other_image.stdout + other_image.stderr)
        self.assertIn(f"kube-agents-stager: {_GHCR}/platform-agent:{_OLD}", other_image.stdout)

        other_name = self._run(
            f"""
            some-init={_GHCR}/k8s-operator@{_STAGER_DIGEST}
            platform-agent={_GHCR}/platform-agent:{_TAG}
            """
        )
        self.assertEqual(other_name.returncode, 1, other_name.stdout + other_name.stderr)

    def test_a_bridge_the_operator_renders_is_judged_and_moves_with_the_agent(self):
        """Under `mode: next` the operator renders the Hermes bridge itself,
        from the agent image with the last path segment swapped and the tag
        kept (a2aBridgeImage), so it is not a declared sidecar: it counts as a
        release image, and on the deploy's tag it passes.
        """
        result = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            hermes-bridge={_GHCR}/hermes-bridge:{_TAG}
            """
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("all 2 release image(s)", result.stdout)
        self.assertNotIn("sidecar declared on the PlatformAgent", result.stdout)
        # The same on a mirror: the operator keeps the agent image's registry.
        mirrored = self._run(
            f"""
            platform-agent={_MIRROR}/platform-agent:{_TAG}
            hermes-bridge={_MIRROR}/hermes-bridge:{_TAG}
            """
        )
        self.assertEqual(mirrored.returncode, 0, mirrored.stdout + mirrored.stderr)
        self.assertIn("all 2 release image(s)", mirrored.stdout)

    def test_a_companion_the_operator_pins_is_not_judged(self):
        """CREDENTIAL_PROXY_IMAGE and A2A_BRIDGE_IMAGE on the operator (the
        chart's credentialProxy.image and hermesBridge.image) name the
        agent-api-auth and hermes-bridge images outright, at a tag no re-tag of
        the agent moves. A container on the pin is reported and left out of the
        verdict; the same containers with no pin behind them are judged.
        """
        listing = f"""
            agent-api-auth={_GHCR}/credential-proxy:{_OLD}
            platform-agent={_GHCR}/platform-agent:{_TAG}
            hermes-bridge={_GHCR}/hermes-bridge:{_OLD}
            """
        pins = f"""
            ENABLE_WEBHOOKS=false
            POD_NAMESPACE=
            CREDENTIAL_PROXY_IMAGE={_GHCR}/credential-proxy:{_OLD}
            A2A_BRIDGE_IMAGE={_GHCR}/hermes-bridge:{_OLD}
            """
        result = self._run(listing, operator_env=pins)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("all 1 release image(s)", result.stdout)
        self.assertIn(
            f"agent-api-auth: {_GHCR}/credential-proxy:{_OLD} (pinned by CREDENTIAL_PROXY_IMAGE",
            result.stdout,
        )
        self.assertIn(
            f"hermes-bridge: {_GHCR}/hermes-bridge:{_OLD} (pinned by A2A_BRIDGE_IMAGE",
            result.stdout,
        )

        unpinned = self._run(listing)
        self.assertEqual(unpinned.returncode, 1, unpinned.stdout + unpinned.stderr)
        self.assertIn(f"agent-api-auth: {_GHCR}/credential-proxy:{_OLD}", unpinned.stdout)
        self.assertIn(f"hermes-bridge: {_GHCR}/hermes-bridge:{_OLD}", unpinned.stdout)
        self.assertNotIn("pinned by", unpinned.stdout)

        # An operator Deployment that carries neither variable pins nothing.
        bare = self._run(listing, operator_env="ENABLE_WEBHOOKS=false")
        self.assertEqual(bare.returncode, 1, bare.stdout + bare.stderr)
        self.assertNotIn("pinned by", bare.stdout)

    def test_a_pin_the_container_is_not_on_does_not_excuse_it(self):
        """A pin set after the operator last rendered, or one it never read,
        leaves the container where it was: off the pin and off the deploy's
        tag, which is the skew the read-back exists to name.
        """
        stale = "0" * 40
        result = self._run(
            f"""
            agent-api-auth={_GHCR}/credential-proxy:{_OLD}
            platform-agent={_GHCR}/platform-agent:{_TAG}
            hermes-bridge={_GHCR}/hermes-bridge:{_OLD}
            """,
            operator_env=f"""
            CREDENTIAL_PROXY_IMAGE={_GHCR}/credential-proxy:{stale}
            A2A_BRIDGE_IMAGE={_GHCR}/hermes-bridge:{stale}
            """,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"agent-api-auth: {_GHCR}/credential-proxy:{_OLD}", result.stdout)
        self.assertIn(f"hermes-bridge: {_GHCR}/hermes-bridge:{_OLD}", result.stdout)
        self.assertNotIn("pinned by", result.stdout)

    def test_the_last_entry_of_a_repeated_pin_is_the_one_that_counts(self):
        """The chart appends operator.extraEnv after its own entry so that it
        wins in the container; the read-back takes the same entry.
        """
        winner = "1" * 40
        listing = f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            hermes-bridge={_GHCR}/hermes-bridge:{winner}
            """
        pins = f"""
            A2A_BRIDGE_IMAGE={_GHCR}/hermes-bridge:{_OLD}
            A2A_BRIDGE_IMAGE={_GHCR}/hermes-bridge:{winner}
            """
        result = self._run(listing, operator_env=pins)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("pinned by A2A_BRIDGE_IMAGE", result.stdout)

        overridden = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            hermes-bridge={_GHCR}/hermes-bridge:{_OLD}
            """,
            operator_env=pins,
        )
        self.assertEqual(overridden.returncode, 1, overridden.stdout + overridden.stderr)
        self.assertNotIn("pinned by", overridden.stdout)

    def test_a_plugin_installed_outside_the_release_is_not_judged(self):
        """agentplugins/*/install.sh releases a plugin on its own, at its own tag.

        The operator stages it like any other, but no re-tag of this release
        moves it, so it is reported and left out of the verdict.
        """
        result = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            stage-pubsubplatform={_GHCR}/pubsub-platform:{_OLD}
            plugin-gkestockoutinvestigator={_GHCR}/gke-stockout-investigator:{_OLD}
            """,
            plugin_releases="pubsubplatform=pubsubplatform\ngkestockoutinvestigator=gkestockoutinvestigator",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("all 1 release image(s)", result.stdout)
        self.assertIn("Not judged, not tagged by this release", result.stdout)
        self.assertIn("stage-pubsubplatform", result.stdout)

    def test_a_plugin_of_the_release_on_an_older_tag_still_fails(self):
        result = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            plugin-pubsubplatform={_GHCR}/pubsub-platform:{_OLD}
            """,
            plugin_releases="pubsubplatform=kube-agents",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"plugin-pubsubplatform: {_GHCR}/pubsub-platform:{_OLD}", result.stdout)

    def test_without_a_release_on_the_agent_every_plugin_counts(self):
        """A kustomize install has no Helm annotation; nothing is skipped."""
        result = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            plugin-pubsubplatform={_GHCR}/pubsub-platform:{_OLD}
            """,
            agent_release="",
            plugin_releases="pubsubplatform=pubsubplatform",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"plugin-pubsubplatform: {_GHCR}/pubsub-platform:{_OLD}", result.stdout)

    @staticmethod
    def _operator_name(prefix, plugin, limit):
        """buildPluginStagingContainerName / buildPluginVolumeName, mirrored."""
        name = prefix + plugin
        if len(name) > limit:
            digest = hashlib.sha256(plugin.encode()).hexdigest()[:8]
            name = name[: limit - 9] + "-" + digest
        return name

    def test_a_truncated_staging_container_name_still_finds_its_plugin(self):
        """Past 35 characters the operator cuts stage-<name> and appends a hash."""
        plugin = "a-plugin-with-a-very-long-name-that-gets-hashed"
        entry = self._operator_name("stage-", plugin, 35)
        self.assertNotEqual(entry, "stage-" + plugin)
        result = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            {entry}={_GHCR}/pubsub-platform:{_OLD}
            """,
            plugin_releases=f"{plugin}=standalone",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Not judged", result.stdout)

    def test_a_truncated_volume_name_still_finds_its_plugin(self):
        """Past 63 characters the operator cuts plugin-<name> the same way."""
        plugin = "a-plugin-whose-name-is-long-enough-that-its-volume-name-passes-sixty-three"
        entry = self._operator_name("plugin-", plugin, 63)
        self.assertNotEqual(entry, "plugin-" + plugin)
        result = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            {entry}={_GHCR}/pubsub-platform:{_OLD}
            """,
            plugin_releases=f"{plugin}=kube-agents",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{entry}: {_GHCR}/pubsub-platform:{_OLD}", result.stdout)

    def test_a_volume_without_an_image_reference_is_not_counted(self):
        result = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            platform-agent-data-vol=
            tmp-scratch=
            """,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("all 1 release image(s)", result.stdout)

    def test_the_template_read_covers_image_volumes(self):
        text = _SCRIPT.read_text()
        self.assertIn("{range .spec.template.spec.volumes[*]}{.name}={.image.reference}", text)

    def test_it_fails_when_the_agent_is_pinned_to_an_older_tag(self):
        # spec.deployment.image pinned to a full reference, so the tag the
        # deploy set was never consulted.
        result = self._run(
            f"""
            sandbox-credential-cleanup={_GHCR}/platform-agent:{_OLD}
            envoy-credential-proxy={_GHCR}/credential-proxy:{_OLD}
            platform-agent={_GHCR}/platform-agent:{_OLD}
            fluent-bit=docker.io/fluent/fluent-bit:5.2.1
            """,
            cr_image=f"{_GHCR}/platform-agent:{_OLD}",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(_OLD, result.stdout)
        self.assertIn("kubectl patch platformagent", result.stdout)

    def test_it_recognises_a_digest_pin_on_a_registry_with_a_port(self):
        # A registry port puts a colon in the first path segment, so the
        # segment has to be taken before the tag is stripped. Get that order
        # wrong and the reference reduces to the registry host, stops matching
        # any release name, and the failure reports finding no release image
        # rather than naming the pin it exists to name.
        result = self._run(
            "platform-agent=registry.local:5000/kube-agents/platform-agent@sha256:" + "0" * 64,
            cr_image="registry.local:5000/kube-agents/platform-agent@sha256:" + "0" * 64,
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Found no first-party release image", result.stdout)
        self.assertIn("kubectl patch platformagent", result.stdout)

    def test_it_reports_the_operator_status_on_failure(self):
        result = self._run(
            f"platform-agent={_GHCR}/platform-agent:{_OLD}",
            cr_phase="Degraded",
            cr_reason="RuntimeClassNotFound",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Degraded", result.stdout)
        self.assertIn("RuntimeClassNotFound", result.stdout)

    def test_it_does_not_blame_the_cr_when_the_cr_is_healthy(self):
        # A CR that is wrong is not the only way to get here -- an operator that
        # is absent, crash-looping, or returning early never re-renders the pod
        # template. Printing a CR remedy regardless sends the reader after a CR
        # that is fine.
        result = self._run(
            f"platform-agent={_GHCR}/platform-agent:{_OLD}",
            cr_image=f"{_GHCR}/platform-agent",
            cr_phase="Degraded",
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("kubectl patch platformagent", result.stdout)
        self.assertIn("the CR is not the cause", result.stdout)

    def test_it_names_an_unset_cr_image_as_the_cause(self):
        # The third cause, and the one an unpinned/pinned split misses:
        # resolveAgentImage reads spec.deployment.tag only when
        # spec.deployment.image is set, so clearing that field makes the
        # operator serve its own default and skip the tag entirely. Reported as
        # a healthy CR, this sends the on-caller to audit an operator that is
        # working exactly as written.
        result = self._run(
            f"platform-agent={_GHCR}/platform-agent:{_OLD}",
            cr_image="",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("is unset", result.stdout)
        self.assertNotIn("the CR is not the cause", result.stdout)

    def test_it_separates_a_missing_deployment_from_an_unrecognisable_one(self):
        # buildStatefulSet renders the gateway as a StatefulSet when custom RWO
        # storage meets multiple replicas, so the Deployment may never arrive
        # under this name at all. Folded into "found no release image", that
        # reads as a template problem and drags the CR diagnostics in behind it.
        result = self._run("", deployment_missing=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"No Deployment {_GATEWAY}", result.stdout)
        self.assertNotIn("Found no first-party release image", result.stdout)

    def test_it_fails_on_a_sidecar_that_moved_without_the_agent(self):
        # The digest-pin path: the agent freezes at its digest while the
        # credential proxy beside it takes spec.deployment.tag and rolls
        # forward every deploy. Only a template-wide check reports which images
        # came apart, and the reverse skew is invisible without it.
        result = self._run(
            f"""
            platform-agent={_GHCR}/platform-agent:{_TAG}
            envoy-credential-proxy={_GHCR}/credential-proxy:{_OLD}
            fluent-bit=docker.io/fluent/fluent-bit:5.2.1
            """
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("envoy-credential-proxy", result.stdout)

    def test_it_fails_on_a_digest_pinned_agent(self):
        # A digest carries no tag, so the deploy's tag demonstrably did not
        # take effect however current the digest happens to be.
        result = self._run(f"platform-agent={_GHCR}/platform-agent@sha256:" + "0" * 64)
        self.assertEqual(result.returncode, 1)

    def test_it_fails_when_no_release_image_is_present(self):
        # An unrecognisable read-back is not a pass.
        result = self._run("fluent-bit=docker.io/fluent/fluent-bit:5.2.1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Found no first-party release image", result.stdout)

    def test_it_waits_out_a_template_the_operator_has_not_written_yet(self):
        # The reason the script is a loop. The operator reconciles
        # asynchronously and the deploy returns before it does, so a stale read
        # is the expected first answer -- giving up on it would red every real
        # deploy while accusing the CR of being pinned.
        result = self._run(
            f"platform-agent={_GHCR}/platform-agent:{_OLD}",
            f"platform-agent={_GHCR}/platform-agent:{_OLD}",
            f"platform-agent={_GHCR}/platform-agent:{_TAG}",
            timeout="30",
            interval="1",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls, 3, "expected the loop to poll until the template caught up")

    def test_it_waits_out_an_empty_read(self):
        # A Deployment the operator has not created yet reads back as nothing,
        # which is indistinguishable from a slow one this early.
        result = self._run(
            "",
            f"platform-agent={_GHCR}/platform-agent:{_TAG}",
            timeout="30",
            interval="1",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls, 2)


class ConfirmAgentImageMisconfigurationTest(_StubKubectl, unittest.TestCase):
    """The guard must not go green when the guard itself is misconfigured.

    This is the script's own version of the bug it exists to catch. Both paths
    below reached `exit 0` having read nothing from the cluster, which in CI is
    a step that logs an error and lets the deploy through.
    """

    def test_a_non_integer_budget_fails_loudly(self):
        # `set -u` makes $((SECONDS + abc)) fatal, and an EXIT trap whose last
        # command is a successful `rm` then supplies the shell's exit status.
        result = self._run(f"platform-agent={_GHCR}/platform-agent:{_TAG}", timeout="abc")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("AGENT_IMAGE_CONFIRM_TIMEOUT", result.stdout)

    def test_a_non_integer_interval_fails_loudly(self):
        result = self._run(f"platform-agent={_GHCR}/platform-agent:{_TAG}", interval="1.5")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("AGENT_IMAGE_CONFIRM_INTERVAL", result.stdout)

    def test_a_missing_inventory_fails_with_an_annotation(self):
        # `set -e` aborted on jq's own status before the "no release images"
        # guard could run, so the step carried jq's exit code and raw stderr --
        # which GitHub does not render as an annotation.
        result = self._run(
            f"platform-agent={_GHCR}/platform-agent:{_TAG}",
            images_json="/nonexistent/images.json",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("::error::", result.stdout)
        self.assertIn("does not exist", result.stdout)

    def test_an_inventory_with_no_release_images_fails_with_an_annotation(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        empty = pathlib.Path(holder.name) / "images.json"
        empty.write_text('{"images": []}\n')
        result = self._run(
            f"platform-agent={_GHCR}/platform-agent:{_TAG}",
            images_json=str(empty),
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("No first-party release images", result.stdout)


if __name__ == "__main__":
    unittest.main()
