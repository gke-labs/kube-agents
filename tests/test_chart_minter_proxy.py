"""The token minter behind the install's outbound proxy (platformAgent.proxy).

The minter is a Deployment the chart renders, and it calls the GitHub API,
Cloud KMS and Google's sign-in endpoints. With a proxy set it gets the proxy variables the other pods get,
its NetworkPolicy gains the rules in platformAgent.proxy.egress, and with a CA
bundle it trusts the bundle through SSL_CERT_DIR, which Go reads as a list of
directories: the bundle's directory stands beside a GitHub Enterprise Server
CA's when the install has both. An install with no proxy renders the minter it
rendered before.
"""

import json
import pathlib
import subprocess
import unittest

import yaml

from tests.test_chart_proxy import NO_PROXY_DEFAULTS

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_TEMPLATE = "templates/github-minter.yaml"
_SCHEMA = _CHART / "values.schema.json"
_CRD = _REPO_ROOT / "k8s-operator" / "config" / "crd" / "bases" / "kubeagents.x-k8s.io_platformagents.yaml"
# What a schema node bounds a value with; descriptions and formats are not bounds.
_SCHEMA_BOUNDS = ("required", "minItems", "maxItems", "minLength", "maxLength", "pattern", "enum", "minimum", "maximum")
_PROXY = "platformAgent.proxy."
_FORGE = "platformAgent.integration.forges[0]."
_PROXY_URL = "http://proxy.corp.example:3128"
_PROXY_NAMES = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
# The list test_chart_proxy.py holds equal to the operator's.
_NO_PROXY_DEFAULTS = ",".join(NO_PROXY_DEFAULTS)
_OUTBOUND_CA_DIR = "/etc/kube-agents/outbound-ca"
_GHES_CA_DIR = "/etc/kube-agents/minter-ca"

_BASE = (
    "platformAgent.harness.projectId=p",
    "platformAgent.harness.clusterName=c",
    "platformAgent.harness.location=us-central1",
    "githubMinter.enabled=true",
    "githubMinter.org=acme",
    "githubMinter.repo=acme/infra",
)
_HTTPS_PROXY = (f"{_PROXY}httpsProxy={_PROXY_URL}",)
_EGRESS = (
    f"{_PROXY}egress[0].to[0].cidr=10.9.0.5",
    f"{_PROXY}egress[0].to[1].cidr=10.20.0.0/16",
    f"{_PROXY}egress[0].to[1].except[0]=10.20.9.0/24",
    f"{_PROXY}egress[0].ports[0].protocol=TCP",
    f"{_PROXY}egress[0].ports[0].port=3128",
)
_BUNDLE = (f"{_PROXY}caBundleRef.name=corp-proxy-ca", f"{_PROXY}caBundleRef.key=bundle.pem")
_GHES_WITH_CA = (
    f"{_FORGE}name=github",
    f"{_FORGE}provider=github",
    f"{_FORGE}host=ghe.corp.example",
    f"{_FORGE}caBundleRef.name=ghes-ca",
)


def _render(*sets: str) -> subprocess.CompletedProcess:
    args = ["helm", "template", "t", str(_CHART), "--show-only", _TEMPLATE]
    for value in _BASE + sets:
        args += ["--set", value]
    return subprocess.run(args, capture_output=True, text=True)


def _documents(*sets: str) -> list[dict]:
    result = _render(*sets)
    if result.returncode != 0:
        raise AssertionError(f"helm template failed: {result.stderr}")
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _kind(documents: list[dict], kind: str) -> dict:
    found = [d for d in documents if d.get("kind") == kind]
    if len(found) != 1:
        raise AssertionError(f"want one {kind}, got {len(found)}")
    return found[0]


def _pod(*sets: str) -> dict:
    return _kind(_documents(*sets), "Deployment")["spec"]["template"]["spec"]


def _env(pod: dict) -> dict:
    entries = pod["containers"][0]["env"]
    names = [e["name"] for e in entries]
    if len(names) != len(set(names)):
        raise AssertionError(f"duplicate env names: {names}")
    return {e["name"]: e.get("value") for e in entries}


def _egress(*sets: str) -> list[dict]:
    return _kind(_documents(*sets), "NetworkPolicy")["spec"]["egress"]


class MinterProxyVariablesTest(unittest.TestCase):
    def test_an_https_proxy_sets_its_variables_and_no_proxy(self) -> None:
        env = _env(_pod(*_HTTPS_PROXY, f"{_PROXY}noProxy[0]=.corp.example"))
        self.assertEqual(env["HTTPS_PROXY"], _PROXY_URL)
        self.assertEqual(env["https_proxy"], _PROXY_URL)
        self.assertNotIn("HTTP_PROXY", env)
        self.assertNotIn("http_proxy", env)
        for name in ("NO_PROXY", "no_proxy"):
            self.assertEqual(env[name], _NO_PROXY_DEFAULTS + ",.corp.example")

    def test_an_http_proxy_sets_its_own_pair(self) -> None:
        env = _env(_pod(f"{_PROXY}httpProxy={_PROXY_URL}"))
        self.assertEqual(env["HTTP_PROXY"], _PROXY_URL)
        self.assertEqual(env["http_proxy"], _PROXY_URL)
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertEqual(env["NO_PROXY"], _NO_PROXY_DEFAULTS)

    def test_no_proxy_renders_the_minter_as_before(self) -> None:
        pod = _pod()
        env = _env(pod)
        for name in _PROXY_NAMES + ("SSL_CERT_DIR",):
            self.assertNotIn(name, env)
        self.assertEqual([v["name"] for v in pod["volumes"]], ["config-volume"])


class MinterProxyEgressTest(unittest.TestCase):
    def test_the_policy_gains_the_proxy_rules(self) -> None:
        before = _egress()
        after = _egress(*_HTTPS_PROXY, *_EGRESS)
        self.assertEqual(after[: len(before)], before)
        self.assertEqual(
            after[len(before) :],
            [
                {
                    "to": [
                        {"ipBlock": {"cidr": "10.9.0.5/32"}},
                        {"ipBlock": {"cidr": "10.20.0.0/16", "except": ["10.20.9.0/24"]}},
                    ],
                    "ports": [{"protocol": "TCP", "port": 3128}],
                }
            ],
        )

    def test_a_bare_ipv6_address_is_a_block_of_one(self) -> None:
        after = _egress(*_HTTPS_PROXY, f"{_PROXY}egress[0].to[0].cidr=fd00::5")
        self.assertEqual(after[-1], {"to": [{"ipBlock": {"cidr": "fd00::5/128"}}]})

    def test_a_proxy_with_no_egress_rules_leaves_the_policy_alone(self) -> None:
        self.assertEqual(_egress(*_HTTPS_PROXY), _egress())

    def test_a_proxy_on_a_link_local_address_is_admitted(self) -> None:
        # The operator admits one on the policies it manages.
        after = _egress(*_HTTPS_PROXY, f"{_PROXY}egress[0].to[0].cidr=169.254.20.20")
        self.assertEqual(after[-1], {"to": [{"ipBlock": {"cidr": "169.254.20.20/32"}}]})

    def test_an_entry_the_crd_refuses_fails_the_values_check(self) -> None:
        # The PlatformAgent is off here, so no CRD stands between the value
        # and the minter's policy: the chart's schema has to.
        off = ("platformAgent.enabled=false", "litellm.networkPolicy=false")
        peer = (f"{_PROXY}egress[0].to[0].cidr=10.9.0.5",)
        tcp = (f"{_PROXY}egress[0].ports[0].protocol=TCP",)
        for name, sets in (
            ("no peer", (f"{_PROXY}egress[0].ports[0].port=3128", *tcp)),
            ("the whole internet", (f"{_PROXY}egress[0].to[0].cidr=0.0.0.0/0",)),
            ("broader than the IPv6 floor", (f"{_PROXY}egress[0].to[0].cidr=fd00::/32",)),
            ("not an address", (f"{_PROXY}egress[0].to[0].cidr=proxy.corp.example",)),
            ("a port entry with no port", (*peer, *tcp)),
            ("a port out of range", (*peer, f"{_PROXY}egress[0].ports[0].port=70000", *tcp)),
            ("a protocol the API does not have", (*peer, f"{_PROXY}egress[0].ports[0].port=3128", f"{_PROXY}egress[0].ports[0].protocol=FOO")),
            ("a rule that is not a rule", (f"{_PROXY}egress[0]=10.9.0.5",)),
        ):
            with self.subTest(name):
                result = _render(*_HTTPS_PROXY, *off, *sets)
                self.assertNotEqual(result.returncode, 0, result.stdout[-400:])
                self.assertIn("/platformAgent/proxy/egress", result.stderr)

    def test_an_ipv4_mapped_peer_fails_the_render(self) -> None:
        # The CRD's pattern admits one; the operator rewrites it as IPv4 and
        # holds it to the IPv4 floor, so ::ffff:0:0/96 would be every address.
        # Every spelling starts with a zero group, so that range is refused.
        for cidr in (
            "::ffff:0:0/96",
            "::FFFF:a00:0/104",
            "0:0:0:0:0:ffff:a00:5",
            "0:0::ffff:a00:5",
            "::0:ffff:0:0/96",
            "0:0:0:0:0:ffff::/96",
            "0000::0:ffff:a00:5",
        ):
            with self.subTest(cidr):
                result = _render(*_HTTPS_PROXY, f"{_PROXY}egress[0].to[0].cidr={cidr}")
                self.assertNotEqual(result.returncode, 0, result.stdout[-400:])
                self.assertIn("0000::/16", result.stderr)
        # An except in that range is refused too: the operator rewrites it as IPv4.
        result = _render(
            *_HTTPS_PROXY,
            f"{_PROXY}egress[0].to[0].cidr=10.20.0.0/16",
            f"{_PROXY}egress[0].to[0].except[0]=::ffff:a14:900/120",
        )
        self.assertNotEqual(result.returncode, 0, result.stdout[-400:])
        self.assertIn("0000::/16", result.stderr)

    def test_a_bare_except_is_a_block_of_one(self) -> None:
        after = _egress(
            *_HTTPS_PROXY,
            f"{_PROXY}egress[0].to[0].cidr=10.20.0.0/16",
            f"{_PROXY}egress[0].to[0].except[0]=10.20.9.7",
        )
        self.assertEqual(after[-1], {"to": [{"ipBlock": {"cidr": "10.20.0.0/16", "except": ["10.20.9.7/32"]}}]})

    def test_the_schema_holds_the_list_to_the_crds_rules(self) -> None:
        """The chart's platformAgent.proxy.egress accepts what spec.proxy.egress does.

        The CIDR prefix floors, the except pattern, the protocol enum, the port
        range and the item limits are copied from the CRD; this holds the copy
        in step.
        """
        crd_doc = yaml.safe_load(_CRD.read_text())
        spec = crd_doc["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]
        crd = spec["properties"]["proxy"]["properties"]["egress"]
        values = json.loads(_SCHEMA.read_text())
        chart = values["properties"]["platformAgent"]["properties"]["proxy"]["properties"]["egress"]

        def bounds(node: dict) -> dict:
            kept = {k: v for k, v in node.items() if k in _SCHEMA_BOUNDS}
            if "required" in kept:
                kept["required"] = sorted(kept["required"])
            for key in ("items",):
                if key in node:
                    kept[key] = bounds(node[key])
            if "properties" in node:
                kept["properties"] = {name: bounds(child) for name, child in node["properties"].items()}
            return kept

        self.assertEqual(bounds(chart), bounds(crd))


class MinterOutboundCATest(unittest.TestCase):
    def _ca(self, pod: dict, volume: str) -> tuple[dict, dict]:
        mounts = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == volume]
        volumes = [v for v in pod["volumes"] if v["name"] == volume]
        self.assertEqual(len(mounts), 1)
        self.assertEqual(len(volumes), 1)
        return mounts[0], volumes[0]

    def test_the_bundle_is_mounted_and_named_in_ssl_cert_dir(self) -> None:
        pod = _pod(*_HTTPS_PROXY, *_BUNDLE)
        self.assertEqual(_env(pod)["SSL_CERT_DIR"], _OUTBOUND_CA_DIR)
        mount, volume = self._ca(pod, "outbound-ca")
        self.assertEqual(mount, {"name": "outbound-ca", "mountPath": _OUTBOUND_CA_DIR, "readOnly": True})
        self.assertEqual(
            volume["secret"],
            {
                "secretName": "corp-proxy-ca",
                "items": [{"key": "bundle.pem", "path": "ca.crt"}],
                "defaultMode": 0o444,
                "optional": True,
            },
        )
        # SSL_CERT_FILE would replace the image's own roots.
        self.assertNotIn("SSL_CERT_FILE", _env(pod))

    def test_the_bundle_stands_beside_a_github_enterprise_server_ca(self) -> None:
        pod = _pod(*_HTTPS_PROXY, *_BUNDLE, *_GHES_WITH_CA)
        self.assertEqual(_env(pod)["SSL_CERT_DIR"], f"{_GHES_CA_DIR}:{_OUTBOUND_CA_DIR}")
        self._ca(pod, "outbound-ca")
        self._ca(pod, "ghes-ca")

    def test_a_github_enterprise_server_ca_alone_is_unchanged(self) -> None:
        pod = _pod(*_GHES_WITH_CA)
        self.assertEqual(_env(pod)["SSL_CERT_DIR"], _GHES_CA_DIR)
        self.assertEqual([v["name"] for v in pod["volumes"]], ["config-volume", "ghes-ca"])

    def test_a_bundle_without_an_https_proxy_is_not_mounted(self) -> None:
        # The PlatformAgent template refuses this pair; with it off, the minter
        # must not mount a bundle its proxy cannot need.
        pod = _pod(
            f"{_PROXY}httpProxy={_PROXY_URL}",
            *_BUNDLE,
            "platformAgent.enabled=false",
            "litellm.networkPolicy=false",
        )
        self.assertNotIn("SSL_CERT_DIR", _env(pod))
        self.assertEqual([v["name"] for v in pod["volumes"]], ["config-volume"])


if __name__ == "__main__":
    unittest.main()
