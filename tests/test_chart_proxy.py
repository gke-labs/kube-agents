"""The chart's outbound proxy value (platformAgent.proxy).

One value gives the proxy variables to LiteLLM, which the chart renders, and
passes spec.proxy to the PlatformAgent, from which the operator gives them to
the pods it owns. The NO_PROXY defaults exist twice, in the chart's helper and
in the operator, and must be the same list: a host one side bypasses and the
other does not sends in-cluster or metadata-server traffic to the proxy from
some pods only.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
CHART_DIR = REPO_ROOT / "charts" / "kube-agents"
OPERATOR_PROXY = REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_proxy.go"

HARNESS_ARGS = [
    "--set-string",
    "platformAgent.harness.projectId=p",
    "--set-string",
    "platformAgent.harness.clusterName=c",
    "--set-string",
    "platformAgent.harness.location=us-central1",
]
PROXY_URL = "http://proxy.corp.example:3128"
PROXY_ARGS = [
    "--set-string",
    f"platformAgent.proxy.httpsProxy={PROXY_URL}",
    "--set",
    "platformAgent.proxy.noProxy={.corp.example,localhost}",
    "--set-string",
    "platformAgent.proxy.egress[0].to[0].cidr=10.50.0.10/32",
    "--set",
    "platformAgent.proxy.egress[0].ports[0].port=3128",
    "--set-string",
    "platformAgent.proxy.egress[0].ports[0].protocol=TCP",
]
NO_PROXY_DEFAULTS = [
    "localhost",
    "127.0.0.1",
    "::1",
    ".svc",
    ".cluster.local",
    "metadata.google.internal",
    "169.254.169.254",
    "169.254.169.252",
    "$(KUBERNETES_SERVICE_HOST)",
]


def _helm(*extra_args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["helm", "template", "test-release", str(CHART_DIR), *HARNESS_ARGS, *extra_args],
        capture_output=True,
        text=True,
        check=False,
    )


def _docs(rendered: str) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(rendered) if isinstance(doc, dict)]


def _litellm_env(docs: list[dict]) -> dict[str, str]:
    for doc in docs:
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == "litellm":
            container = doc["spec"]["template"]["spec"]["containers"][0]
            return {e["name"]: e.get("value", "") for e in container.get("env", [])}
    raise AssertionError("no litellm Deployment rendered")


def _platform_agent(docs: list[dict]) -> dict:
    for doc in docs:
        if doc.get("kind") == "PlatformAgent":
            return doc
    raise AssertionError("no PlatformAgent rendered")


@unittest.skipUnless(shutil.which("helm"), "helm is required")
class ChartProxyTest(unittest.TestCase):
    def test_no_proxy_sets_nothing(self) -> None:
        result = _helm()
        self.assertEqual(result.returncode, 0, result.stderr)
        docs = _docs(result.stdout)
        env = _litellm_env(docs)
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
            self.assertNotIn(name, env)
        self.assertNotIn("proxy", _platform_agent(docs)["spec"])
        # No line of whitespace is left where the variables would be, at the
        # env entries' indentation.
        self.assertIsNone(re.search(r"^ {12}$", result.stdout, flags=re.M))

    def test_proxy_reaches_litellm_and_the_platform_agent(self) -> None:
        result = _helm(*PROXY_ARGS)
        self.assertEqual(result.returncode, 0, result.stderr)
        docs = _docs(result.stdout)

        env = _litellm_env(docs)
        self.assertEqual(env["HTTPS_PROXY"], PROXY_URL)
        self.assertEqual(env["https_proxy"], PROXY_URL)
        self.assertNotIn("HTTP_PROXY", env)
        # The defaults first, then the entries the install adds, each once.
        want = ",".join(NO_PROXY_DEFAULTS + [".corp.example"])
        self.assertEqual(env["NO_PROXY"], want)
        self.assertEqual(env["no_proxy"], want)

        proxy = _platform_agent(docs)["spec"]["proxy"]
        self.assertEqual(proxy["httpsProxy"], PROXY_URL)
        self.assertEqual(proxy["noProxy"], [".corp.example", "localhost"])
        self.assertEqual(
            proxy["egress"],
            [{"to": [{"cidr": "10.50.0.10/32"}], "ports": [{"port": 3128, "protocol": "TCP"}]}],
        )

    def test_http_proxy_alone(self) -> None:
        result = _helm("--set-string", f"platformAgent.proxy.httpProxy={PROXY_URL}")
        self.assertEqual(result.returncode, 0, result.stderr)
        env = _litellm_env(_docs(result.stdout))
        self.assertEqual(env["HTTP_PROXY"], PROXY_URL)
        self.assertEqual(env["http_proxy"], PROXY_URL)
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertEqual(env["NO_PROXY"], ",".join(NO_PROXY_DEFAULTS))

    def test_a_misspelt_key_fails_the_render(self) -> None:
        result = _helm("--set-string", f"platformAgent.proxy.httpsproxy={PROXY_URL}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("/platformAgent/proxy", result.stderr)

    def test_an_emptied_url_is_left_out_of_the_platform_agent(self) -> None:
        # An override file blanks one URL with "": the CRD's pattern refuses an
        # empty string, so the key must not reach the PlatformAgent.
        result = _helm(
            "--set-string",
            f"platformAgent.proxy.httpsProxy={PROXY_URL}",
            "--set-string",
            "platformAgent.proxy.httpProxy=",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        docs = _docs(result.stdout)
        self.assertEqual(_platform_agent(docs)["spec"]["proxy"], {"httpsProxy": PROXY_URL})
        self.assertNotIn("HTTP_PROXY", _litellm_env(docs))

    def test_no_proxy_or_egress_without_a_url_fails_the_render(self) -> None:
        result = _helm("--set", "platformAgent.proxy.noProxy={.corp.example}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("names no proxy", result.stderr)

    def test_a_proxy_without_the_operator_managed_policy_fails_the_render(self) -> None:
        # The chart's static litellm-policy takes no rule for the proxy: LiteLLM
        # would get variables that may point at an address its policy blocks.
        for switch in ("operator.enabled=false", "platformAgent.enabled=false"):
            result = _helm(*PROXY_ARGS, "--set", switch)
            self.assertNotEqual(result.returncode, 0, switch)
            self.assertIn("litellm-policy", result.stderr, switch)
        # With LiteLLM's policy off altogether there is nothing to block it.
        result = _helm(*PROXY_ARGS, "--set", "operator.enabled=false", "--set", "litellm.networkPolicy=false")
        self.assertEqual(result.returncode, 0, result.stderr)
        # A proxy with no egress rules is refused too: the render cannot tell
        # whether the static policy admits its address.
        result = _helm(
            "--set-string",
            "platformAgent.proxy.httpsProxy=http://10.50.0.10:3128",
            "--set",
            "operator.enabled=false",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("litellm-policy", result.stderr)

    def test_the_model_server_host_bypasses_the_proxy(self) -> None:
        # The chart reaches an openai_compatible model server directly, and an
        # in-cluster one may be a bare Service name that no default matches.
        result = _helm(
            "--set-string",
            f"platformAgent.proxy.httpProxy={PROXY_URL}",
            "--set-string",
            "litellm.modelProvider=openai_compatible",
            "--set-string",
            "litellm.modelDefaultName=m",
            "--set-string",
            "litellm.openaiCompatible.apiBase=http://VLLM:8000/v1",
            "--set",
            "litellm.openaiCompatible.targetPort=8000",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        env = _litellm_env(_docs(result.stdout))
        self.assertEqual(env["NO_PROXY"], ",".join(NO_PROXY_DEFAULTS + ["vllm"]))
        self.assertEqual(env["no_proxy"], env["NO_PROXY"])

    def test_a_public_model_endpoint_stays_behind_the_proxy(self) -> None:
        # The chart opens no direct route to a public openai_compatible
        # endpoint, so its host must not bypass the proxy: on a network whose
        # only way out is the proxy, a direct call would fail.
        result = _helm(
            "--set-string",
            f"platformAgent.proxy.httpsProxy={PROXY_URL}",
            "--set-string",
            "litellm.modelProvider=openai_compatible",
            "--set-string",
            "litellm.modelDefaultName=m",
            "--set-string",
            "litellm.openaiCompatible.apiBase=https://openrouter.ai/api/v1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        env = _litellm_env(_docs(result.stdout))
        self.assertEqual(env["NO_PROXY"], ",".join(NO_PROXY_DEFAULTS))

    def test_no_proxy_defaults_match_the_operator(self) -> None:
        source = OPERATOR_PROXY.read_text(encoding="utf-8")
        block = re.search(r"var proxyNoProxyDefaults = \[\]string\{(.*?)\n\}", source, flags=re.S)
        self.assertIsNotNone(block, "proxyNoProxyDefaults not found in the operator")
        entries = [
            "169.254.169.252" if token == "metadataDaemonIP" else token.strip('"')
            for token in re.findall(r'"[^"]*"|metadataDaemonIP', block.group(1))
        ]
        self.assertEqual(entries, NO_PROXY_DEFAULTS)
        daemon = re.search(
            r'metadataDaemonIP\s*=\s*"([^"]+)"',
            "\n".join(
                p.read_text(encoding="utf-8")
                for p in (REPO_ROOT / "k8s-operator" / "internal" / "controller").glob("*.go")
                if not p.name.endswith("_test.go")
            ),
        )
        self.assertIsNotNone(daemon)
        self.assertEqual(daemon.group(1), "169.254.169.252")


if __name__ == "__main__":
    unittest.main()
