"""The CA bundle of an outbound proxy that re-signs HTTPS, in git.

The operator names one file holding the public roots and the proxy's CA in
`CREDENTIAL_PROXY_OUTBOUND_CA_BUNDLE` (spec.proxy.caBundleRef). The broker's
other clients read the same file through a variable each (`SSL_CERT_FILE`,
`REQUESTS_CA_BUNDLE`, `HTTPLIB2_CA_CERTS`, `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH`),
which a brokered command inherits; git reads none of them, so the broker pins
it in the layer it forces on every git. The loopback tests reuse the throwaway
CA and TLS listener of `test_forge_ca_trust` and are skipped where `openssl` is
absent.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import credential_proxy
import providers
from test_forge_ca_trust import make_pki, serve_tls

ENV = credential_proxy.OUTBOUND_CA_BUNDLE_ENV
BUNDLE = "/etc/kube-agents/outbound-ca-trust/ca-bundle.pem"
FORGE = (
    {"provider": "gitlab", "host": "gitlab.internal", "token_path": "/t", "allowed_paths": ("g",),
     "ca_file": "/ca/internal.crt", "ca_source": ""},
)


def _executor(state_dir: str, entries=()):
    with mock.patch.object(credential_proxy, "_configured_forge_entries", return_value=entries):
        return credential_proxy.CommandExecutor(
            timeout_seconds=20, max_output_bytes=1 << 16, state_dir=state_dir, scoped_pool=None
        )


def _forced_pairs(environment) -> list[tuple[str, str]]:
    return [
        (environment[f"GIT_CONFIG_KEY_{i}"], environment[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(int(environment["GIT_CONFIG_COUNT"]))
    ]


class OutboundCAGitConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_no_bundle_pins_nothing(self):
        self.assertEqual((), credential_proxy.outbound_ca_git_config({}))
        self.assertEqual((), credential_proxy.outbound_ca_git_config({ENV: "  "}))
        with mock.patch.dict("os.environ", clear=False) as environ:
            environ.pop(ENV, None)
            executor = _executor(self.tmp.name)
        self.assertEqual((), executor.outbound_ca_config)
        self.assertNotIn("http.sslCAInfo", [key for key, _ in _forced_pairs(executor.environment)])

    def test_the_bundle_is_pinned_for_every_host(self):
        self.assertEqual((("http.sslCAInfo", BUNDLE),), credential_proxy.outbound_ca_git_config({ENV: BUNDLE}))
        with mock.patch.dict("os.environ", {ENV: BUNDLE}):
            executor = _executor(self.tmp.name, FORGE)
        pairs = _forced_pairs(executor.environment)
        self.assertIn(("http.sslCAInfo", BUNDLE), pairs)
        # A forge's own CA keeps its URL-scoped pin beside it, and the forced
        # pins still come last.
        self.assertIn(("http.https://gitlab.internal/.sslCAInfo", "/ca/internal.crt"), pairs)
        self.assertEqual(credential_proxy.GIT_FORCED_CONFIG[-1], pairs[-1])


class OutboundCACommandEnvironmentTest(unittest.TestCase):
    """A brokered command reads the CA file through the same variables the
    broker's own clients do: gcloud through requests, others through httplib2
    or gRPC. The executor builds a command's environment from a fixed list."""

    FORWARDED = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HTTPLIB2_CA_CERTS", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH")

    def test_a_brokered_command_inherits_the_ca_variables(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict("os.environ", {name: BUNDLE for name in self.FORWARDED}):
            executor = _executor(tmp.name)
        for name in self.FORWARDED:
            with self.subTest(name):
                self.assertEqual(BUNDLE, executor.environment.get(name))

    def test_no_variable_is_invented(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.dict("os.environ", clear=False) as environ:
            for name in self.FORWARDED:
                environ.pop(name, None)
            executor = _executor(tmp.name)
        for name in self.FORWARDED:
            self.assertNotIn(name, executor.environment)


@unittest.skipUnless(shutil.which("openssl") and shutil.which("git"), "needs openssl and git")
class OutboundCAGitLoopbackTest(unittest.TestCase):
    """A real git against a loopback server a test CA signed, on the path that
    clones and pushes (`execute_vcs_git`, which rebuilds the forced layer)."""

    CREDENTIAL_CONFIG = (("credential.helper", ""),)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.ca, cert, key = make_pki(root / "pki", key_usage=True)
        server, port = serve_tls(cert, key)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"https://localhost:{port}/g/p.git"

    def ls_remote(self, *, bundle: bool):
        state = Path(self.tmp.name) / ("bundle" if bundle else "bare")
        with mock.patch.dict("os.environ", {ENV: str(self.ca)} if bundle else {}) as environ:
            if not bundle:
                environ.pop(ENV, None)
            executor = _executor(str(state))
        executor.vcs_root.mkdir(parents=True, exist_ok=True)
        return executor.execute_vcs_git(
            ["git", "ls-remote", self.url], executor.vcs_root, check=False, config=self.CREDENTIAL_CONFIG
        )

    def test_git_trusts_the_bundle_and_refuses_without_it(self):
        with_bundle = self.ls_remote(bundle=True)
        self.assertIsNone(providers.classify_tls(with_bundle.stderr)[0] or None, with_bundle.stderr)
        bare = self.ls_remote(bundle=False)
        self.assertEqual("untrusted", providers.classify_tls(bare.stderr)[0], bare.stderr)


if __name__ == "__main__":
    unittest.main()
