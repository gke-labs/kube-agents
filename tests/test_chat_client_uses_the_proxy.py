"""The broker's Google Chat API client goes through the outbound proxy.

The client is google-api-python-client on httplib2, and httplib2 uses a proxy
from the environment only when PySocks is importable: without it
`ProxyInfo.isgood()` is false and the request connects directly, with no
error. Two images install the client, and each installs PySocks and checks it
at build time (deploy/docker/Dockerfile). The first tests here hold that
pairing for the agent image's install step by reading the Dockerfile;
tests/test_credential_proxy_requirements.py holds it for the credential-proxy
image, which is the one the broker runs in and which installs from its own
pinned requirements. The last builds the transport the way the broker's relay does
(`GoogleChatRelay._build_http`) and sends a request to a proxy on loopback; it
needs the client libraries, which requirements-test.txt lists for it.
"""

from __future__ import annotations

import importlib.util
import re
import select
import socket
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "deploy" / "docker" / "Dockerfile"
BROKER_SCRIPTS = REPO_ROOT / "agents" / "platform" / "scripts"
CLIENT_PACKAGE = "google-api-python-client"
PROXY_PACKAGE = "pysocks"
CLIENT_LIBRARIES = ("httplib2", "googleapiclient", "google_auth_httplib2", "socks")
# What follows a package name in a requirement: a version specifier or extras.
SPECIFIER_RE = re.compile(r"[\[=<>~!;].*$")


def _install_step() -> str:
    """The RUN instruction that installs the client, continuation lines joined."""
    steps = re.findall(r"^RUN (?:.*\\\n)*.*$", DOCKERFILE.read_text(), flags=re.M)
    matches = [step for step in steps if CLIENT_PACKAGE in step and "uv pip install" in step]
    assert len(matches) == 1, f"{len(matches)} RUN steps install {CLIENT_PACKAGE}"
    return matches[0]


class ImageInstallsProxySupportTest(unittest.TestCase):
    def test_the_step_that_installs_the_client_installs_pysocks(self) -> None:
        # The requirements are the words between `uv pip install` and the
        # first `&&`, less options and their values; a pin or extras on a
        # name, or its place in the list, changes nothing here.
        install = _install_step().replace("\\\n", " ").split("&&")[0]
        words = install.split("uv pip install", 1)[1].split()
        names = []
        skip = False
        for word in words:
            if skip:
                skip = False
                continue
            if word.startswith("-"):
                skip = word == "--python"
                continue
            names.append(SPECIFIER_RE.sub("", word.strip("\"'")).lower())
        self.assertIn(CLIENT_PACKAGE, names)
        self.assertIn(PROXY_PACKAGE, names, names)

    def test_the_build_fails_when_httplib2_has_no_proxy_support(self) -> None:
        step = _install_step()
        self.assertIn("httplib2.socks is not None", step)
        self.assertIn(".isgood()", step)
        # A failing check must fail the step: nothing after it may swallow
        # its exit status.
        check = step[step.index("httplib2.socks is not None") :]
        self.assertNotIn("||", check)
        self.assertNotIn("; true", check)


class _ConnectProxy:
    """A CONNECT proxy on loopback that records each request line it is sent."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self._server = socket.socket()
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(4)
        self.port = self._server.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = client.recv(4096)
            if not chunk:
                return
            data += chunk
        line = data.split(b"\r\n", 1)[0].decode()
        self.seen.append(line)
        host, port = line.split(" ")[1].rsplit(":", 1)
        upstream = socket.create_connection((host, int(port)), timeout=10)
        client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        pair = [client, upstream]
        while True:
            readable, _, _ = select.select(pair, [], [], 10)
            if not readable:
                return
            for sock in readable:
                chunk = sock.recv(65536)
                if not chunk:
                    return
                (upstream if sock is client else client).sendall(chunk)

    def close(self) -> None:
        self._server.close()


@unittest.skipUnless(
    all(importlib.util.find_spec(name) for name in CLIENT_LIBRARIES),
    "needs google-api-python-client, google-auth-httplib2 and PySocks (requirements-test.txt)",
)
class ClientTransportUsesTheProxyTest(unittest.TestCase):
    def _relay_transport(self):
        """The httplib2 transport as the broker's relay builds it for a call."""
        sys.path.insert(0, str(BROKER_SCRIPTS))
        self.addCleanup(sys.path.remove, str(BROKER_SCRIPTS))
        import credential_proxy

        relay = credential_proxy.GoogleChatRelay.__new__(credential_proxy.GoogleChatRelay)
        relay._credentials = mock.Mock()
        return relay._build_http().http

    def test_a_request_is_sent_to_the_proxy(self) -> None:
        target = socket.socket()
        target.bind(("127.0.0.1", 0))
        target.listen(1)
        self.addCleanup(target.close)
        target_port = target.getsockname()[1]
        proxy = _ConnectProxy()
        self.addCleanup(proxy.close)

        environ = {"HTTPS_PROXY": f"http://127.0.0.1:{proxy.port}", "https_proxy": f"http://127.0.0.1:{proxy.port}"}
        with mock.patch.dict("os.environ", environ) as patched:
            patched.pop("NO_PROXY", None)
            patched.pop("no_proxy", None)
            http = self._relay_transport()
            http.timeout = 3
            # The target speaks no TLS, so the request itself fails; what is
            # under test is where the connection went.
            with self.assertRaises(Exception):
                http.request(f"https://localhost:{target_port}/")
        self.assertEqual([f"CONNECT localhost:{target_port} HTTP/1.1"], proxy.seen[:1])


if __name__ == "__main__":
    unittest.main()
