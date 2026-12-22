"""The chart's side of the outbound proxy's CA bundle (platformAgent.proxy.caBundleRef).

The chart renders the bundle on the PlatformAgent, where the operator mounts it
in the credential broker, the A2A gateway, the Teams inbound receiver and
kube-proxy, and on LiteLLM itself: an init container writes the image's own CA bundle and the
proxy's into one file, on a volume the gateway mounts read-only, and
SSL_CERT_FILE and REQUESTS_CA_BUNDLE name that file. The operator's constants
for the same paths are in platformagent_outbound_ca.go; the last test keeps
the two in step.
"""

from __future__ import annotations

import re
import shutil
import unittest
from pathlib import Path

from test_chart_proxy import PROXY_URL, _docs, _helm, _platform_agent

REPO_ROOT = Path(__file__).resolve().parent.parent
OPERATOR_FILE = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_outbound_ca.go"
COMMON_TYPES_FILE = REPO_ROOT / "k8s-operator" / "api" / "v1alpha1" / "common_types.go"
BROKER_FILE = REPO_ROOT / "agents" / "platform" / "scripts" / "credential_proxy.py"

HTTPS_PROXY_ARGS = ["--set-string", f"platformAgent.proxy.httpsProxy={PROXY_URL}"]
BUNDLE_ARGS = [*HTTPS_PROXY_ARGS, "--set-string", "platformAgent.proxy.caBundleRef.name=corp-proxy-ca"]
TRUST_FILE = "/etc/kube-agents/outbound-ca-trust/ca-bundle.pem"
CA_VARIABLES = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")


def _litellm_pod(docs: list[dict]) -> dict:
    for doc in docs:
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == "litellm":
            return doc["spec"]["template"]["spec"]
    raise AssertionError("no litellm Deployment rendered")


def _by_name(items: list[dict]) -> dict[str, dict]:
    return {item["name"]: item for item in items or []}


@unittest.skipUnless(shutil.which("helm"), "helm is required")
class ChartOutboundCABundleTest(unittest.TestCase):
    def test_no_bundle_renders_nothing(self) -> None:
        for args in ([], HTTPS_PROXY_ARGS):
            with self.subTest(args=args):
                result = _helm(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                docs = _docs(result.stdout)
                pod = _litellm_pod(docs)
                self.assertNotIn("initContainers", pod)
                self.assertFalse([v for v in _by_name(pod["volumes"]) if v.startswith("outbound-ca")])
                env = _by_name(pod["containers"][0]["env"])
                for name in CA_VARIABLES:
                    self.assertNotIn(name, env)
                self.assertNotIn("caBundleRef", _platform_agent(docs)["spec"].get("proxy", {}))

    def test_the_bundle_reaches_the_platform_agent(self) -> None:
        result = _helm(*BUNDLE_ARGS, "--set-string", "platformAgent.proxy.caBundleRef.key=bundle.pem")
        self.assertEqual(result.returncode, 0, result.stderr)
        proxy = _platform_agent(_docs(result.stdout))["spec"]["proxy"]
        self.assertEqual(
            proxy["caBundleRef"],
            {"name": "corp-proxy-ca", "key": "bundle.pem"},
        )
        self.assertNotIn("trustCABundleForCloudAPIRelay", proxy)

    def test_cloud_api_relay_ca_opt_in_reaches_the_platform_agent_and_requires_bundle(self) -> None:
        result = _helm(*BUNDLE_ARGS, "--set", "platformAgent.proxy.trustCABundleForCloudAPIRelay=true")
        self.assertEqual(result.returncode, 0, result.stderr)
        proxy = _platform_agent(_docs(result.stdout))["spec"]["proxy"]
        self.assertIs(proxy["trustCABundleForCloudAPIRelay"], True)

        # Explicit false is omitted cleanly.
        result = _helm(*BUNDLE_ARGS, "--set", "platformAgent.proxy.trustCABundleForCloudAPIRelay=false")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("trustCABundleForCloudAPIRelay", _platform_agent(_docs(result.stdout))["spec"]["proxy"])

        # True without caBundleRef fails the render.
        result = _helm(*HTTPS_PROXY_ARGS, "--set", "platformAgent.proxy.trustCABundleForCloudAPIRelay=true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("caBundleRef is not set", result.stderr)

        # True without any proxy fails the render.
        result = _helm("--set", "platformAgent.proxy.trustCABundleForCloudAPIRelay=true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("names no proxy", result.stderr)

    def test_cloud_api_relay_opt_in_carries_crd_field_guard(self) -> None:
        template = (REPO_ROOT / "charts" / "kube-agents" / "templates" / "platform-agent-cr.yaml").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            'include "kube-agents.crdFieldGuard" (dict "value" "platformAgent.proxy.trustCABundleForCloudAPIRelay" "path" (list "proxy") "field" "trustCABundleForCloudAPIRelay")',
            template,
        )

    def test_litellm_reads_one_combined_file_it_cannot_write(self) -> None:
        result = _helm(*BUNDLE_ARGS)
        self.assertEqual(result.returncode, 0, result.stderr)
        pod = _litellm_pod(_docs(result.stdout))

        volumes = _by_name(pod["volumes"])
        secret = volumes["outbound-ca"]["secret"]
        self.assertEqual(secret["secretName"], "corp-proxy-ca")
        # The one named key, as ca.crt; the key defaults to ca.crt.
        self.assertEqual(secret["items"], [{"key": "ca.crt", "path": "ca.crt"}])
        self.assertTrue(secret["optional"])
        self.assertEqual(secret["defaultMode"], 0o444)
        self.assertIn("sizeLimit", volumes["outbound-ca-trust"]["emptyDir"])

        self.assertEqual(len(pod["initContainers"]), 1)
        init = pod["initContainers"][0]
        gateway = pod["containers"][0]
        # The same image, so the public roots in the file are the ones it ships.
        self.assertEqual(init["image"], gateway["image"])
        self.assertEqual(
            init["command"][-3:],
            ["/etc/ssl/certs/ca-certificates.crt", "/etc/kube-agents/outbound-ca/ca.crt", TRUST_FILE],
        )
        self.assertTrue(init["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(init["securityContext"]["allowPrivilegeEscalation"])
        self.assertIn("limits", init["resources"])
        init_mounts = _by_name(init["volumeMounts"])
        self.assertTrue(init_mounts["outbound-ca"]["readOnly"])
        self.assertFalse(init_mounts["outbound-ca-trust"].get("readOnly", False))

        mounts = _by_name(gateway["volumeMounts"])
        self.assertTrue(mounts["outbound-ca-trust"]["readOnly"])
        self.assertEqual(mounts["outbound-ca-trust"]["mountPath"], str(Path(TRUST_FILE).parent))
        self.assertNotIn("outbound-ca", mounts)
        env = _by_name(gateway["env"])
        for name in CA_VARIABLES:
            self.assertEqual(env[name]["value"], TRUST_FILE)

    def test_the_named_key_is_the_one_projected(self) -> None:
        result = _helm(*BUNDLE_ARGS, "--set-string", "platformAgent.proxy.caBundleRef.key=bundle.pem")
        self.assertEqual(result.returncode, 0, result.stderr)
        secret = _by_name(_litellm_pod(_docs(result.stdout))["volumes"])["outbound-ca"]["secret"]
        self.assertEqual(secret["items"], [{"key": "bundle.pem", "path": "ca.crt"}])

    def test_a_bundle_needs_an_https_proxy(self) -> None:
        # A proxy for plain HTTP re-signs nothing.
        result = _helm(
            "--set-string",
            f"platformAgent.proxy.httpProxy={PROXY_URL}",
            "--set-string",
            "platformAgent.proxy.caBundleRef.name=corp-proxy-ca",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("platformAgent.proxy.httpsProxy is not", result.stderr)
        # And none at all is the existing refusal.
        result = _helm("--set-string", "platformAgent.proxy.caBundleRef.name=corp-proxy-ca")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("names no proxy", result.stderr)

    def test_a_bundle_needs_a_secret_name(self) -> None:
        result = _helm(*HTTPS_PROXY_ARGS, "--set-string", "platformAgent.proxy.caBundleRef.key=ca.crt")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("names no Secret", result.stderr)

    def test_a_misspelt_key_fails_the_render(self) -> None:
        result = _helm(*BUNDLE_ARGS, "--set-string", "platformAgent.proxy.caBundleRef.secretName=x")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("secretName", result.stderr)

    def test_paths_match_the_operator(self) -> None:
        source = OPERATOR_FILE.read_text()
        constants = dict(re.findall(r'^\s*(outboundCA\w+)\s*=\s*"([^"]*)"', source, flags=re.M))
        result = _helm(*BUNDLE_ARGS)
        self.assertEqual(result.returncode, 0, result.stderr)
        pod = _litellm_pod(_docs(result.stdout))
        init = pod["initContainers"][0]
        self.assertEqual(init["name"], constants["outboundCAInitContainerName"])
        self.assertEqual(
            init["command"][-3:],
            [
                constants["outboundCASystemBundle"],
                f'{constants["outboundCADir"]}/{constants["outboundCAFileName"]}',
                f'{constants["outboundCATrustDir"]}/{constants["outboundCATrustFileName"]}',
            ],
        )
        volumes = _by_name(pod["volumes"])
        self.assertIn(constants["outboundCAVolumeName"], volumes)
        self.assertIn(constants["outboundCATrustVolumeName"], volumes)
        # The script, less its indentation, is the operator's.
        script = re.search(r"outboundCAInitScript = `(.*?)`", source, flags=re.S).group(1)
        self.assertEqual(init["command"][2].strip(), script.strip())


class BrokerOutboundCAParityTest(unittest.TestCase):
    def test_broker_ca_constants_match_the_operator(self) -> None:
        operator_source = OPERATOR_FILE.read_text()
        common_types_source = COMMON_TYPES_FILE.read_text()
        broker_source = BROKER_FILE.read_text()

        operator_system_bundle = re.search(
            r'^\s*outboundCASystemBundle\s*=\s*"([^"]*)"', operator_source, flags=re.M
        )
        broker_system_bundle = re.search(
            r'^SYSTEM_CA_BUNDLE_PATH\s*=\s*"([^"]*)"', broker_source, flags=re.M
        )
        self.assertIsNotNone(operator_system_bundle)
        self.assertIsNotNone(broker_system_bundle)
        self.assertEqual(broker_system_bundle.group(1), operator_system_bundle.group(1))

        operator_relay_env = re.search(
            r'^\s*const\s+CredentialProxyCloudAPIRelayCABundleEnv\s*=\s*"([^"]*)"',
            common_types_source,
            flags=re.M,
        )
        broker_relay_env = re.search(
            r'^CLOUD_API_RELAY_CA_BUNDLE_ENV\s*=\s*"([^"]*)"', broker_source, flags=re.M
        )
        self.assertIsNotNone(operator_relay_env)
        self.assertIsNotNone(broker_relay_env)
        self.assertEqual(broker_relay_env.group(1), operator_relay_env.group(1))


if __name__ == "__main__":
    unittest.main()
