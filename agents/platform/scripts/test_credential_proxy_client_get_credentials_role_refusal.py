#!/usr/bin/env python3
"""A test for the shim's get-credentials check against a broker that refuses the caller's role.

The Cloud API relay admits the shell role and the profile role. A caller with
another role, such as a session pod's, gets a 403 with the code
`CALLER_ROLE_FORBIDDEN` (`credential_proxy`'s `_role_permits`). Where `requests`
is importable, the check (`answer_get_credentials_locally`) sends its one relay
read to that broker; the test holds that the refusal is no answer and that the
command then goes to `/v1/exec`.

The handler answers as the broker's role check does. The session is the one
`ApiSession` builds, on a stand-in for the `requests` module that sends each
request with the standard library, so the test also runs where `requests` is
absent.

Run:  python3 agents/platform/scripts/test_credential_proxy_client_get_credentials_role_refusal.py
"""

import http
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.absolute()))

import credential_proxy_client

_CALLER_TOKEN = "caller-token"
_ARGV = [
    "gcloud", "container", "clusters", "get-credentials", "ka-a",
    "--location=us-central1-a", "--project=acme-prod",
]
_RELAY_PATH = (
    credential_proxy_client.API_RELAY_PREFIX
    + "container.googleapis.com/v1/projects/acme-prod/locations/us-central1-a/clusters/ka-a"
)
# What the broker's role check answers (`credential_proxy.CredentialProxyHandler._role_permits`).
_ROLE_REFUSAL = {"error": "this route is not available to this caller", "code": "CALLER_ROLE_FORBIDDEN"}
# What this broker answers on `/v1/exec`: a result that only the broker's run of the command has.
_EXEC_EXIT_CODE = 9
_EXEC_STDERR = "ERROR: the broker ran the command\n"
_EXEC_ANSWER = {"exitCode": _EXEC_EXIT_CODE, "stdout": "", "stderr": _EXEC_STDERR}


class _Answer:
    """What `ApiSession` reads of a `requests` response."""

    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return json.loads(self._body)


class _StdlibSession:
    """A `requests.Session` stand-in that sends a GET with the standard library and takes no proxy."""

    built = []

    def __init__(self):
        self.trust_env = True
        self.max_redirects = 30
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        _StdlibSession.built.append(self)

    def get(self, url, params=None, headers=None, timeout=None):  # noqa: ARG002 - the check sends no params
        request = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return _Answer(response.status, response.read())
        except urllib.error.HTTPError as refusal:
            return _Answer(refusal.code, refusal.read())


class _RoleRefusingBroker(http.server.BaseHTTPRequestHandler):
    """Keeps each request; refuses a relay read by role, and answers `/v1/exec` with the command's result."""

    def log_message(self, *args):  # noqa: ARG002 - no access log in the test output
        return

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        sent = self.rfile.read(length) if length else b""
        # Header names in lower case: the standard library changes the case of a name that it sends.
        headers = {name.lower(): value for name, value in self.headers.items()}
        self.server.seen.append({"method": self.command, "path": self.path, "headers": headers, "body": sent})
        if self.path.startswith(credential_proxy_client.API_RELAY_PREFIX):
            status, payload = http.HTTPStatus.FORBIDDEN, _ROLE_REFUSAL
        elif self.path == credential_proxy_client.EXEC_ROUTE:
            status, payload = http.HTTPStatus.OK, _EXEC_ANSWER
        else:
            status, payload = http.HTTPStatus.NOT_FOUND, {}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer


class TheGetCredentialsCheckAgainstARoleRefusalTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        token = self.directory / "token"
        token.write_text(_CALLER_TOKEN, encoding="utf-8")
        self.destination = self.directory / "out.yaml"
        self.env = {
            "KUBE_PROXY_URL": "https://kube-proxy.kubeagents-system.svc:8443",
            "KUBE_PROXY_CA_FILE": "/ca.crt",
            "CREDENTIAL_PROXY_TOKEN_FILE": str(token),
            # No task token: a session pod has none, and a profile task skips the check.
            credential_proxy_client.TASK_TOKEN_FILE_ENV: "",
            "KUBECONFIG": "",
            # The commercial universe: the relay path below has its host.
            credential_proxy_client.GOOGLE_CLOUD_UNIVERSE_DOMAIN_ENV: "",
            credential_proxy_client.CLOUDSDK_UNIVERSE_DOMAIN_ENV: "",
        }
        self.broker = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RoleRefusingBroker)
        self.broker.seen = []
        # A short poll, so the shutdown of the server costs no half second.
        thread = threading.Thread(target=self.broker.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.broker.server_close)
        self.addCleanup(self.broker.shutdown)
        _StdlibSession.built.clear()

    def test_a_role_refusal_is_no_answer_and_the_command_goes_to_the_broker(self):
        endpoint = f"http://127.0.0.1:{self.broker.server_address[1]}"
        stderr = io.StringIO()
        with patch.dict(os.environ, self.env, clear=False), \
                patch.dict(sys.modules, {"requests": types.SimpleNamespace(Session=_StdlibSession)}), \
                patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=stderr):
            code = credential_proxy_client.execute(endpoint, _ARGV + [f"--kubeconfig={self.destination}"])

        # One relay read leaves, on the session that `ApiSession` built, and then the exec call.
        self.assertEqual(
            [("GET", _RELAY_PATH), ("POST", credential_proxy_client.EXEC_ROUTE)],
            [(request["method"], request["path"]) for request in self.broker.seen],
        )
        self.assertEqual(1, len(_StdlibSession.built))
        relay, command = self.broker.seen
        self.assertEqual(f"Bearer {_CALLER_TOKEN}", relay["headers"]["authorization"])
        self.assertEqual("1", relay["headers"][credential_proxy_client.GET_CREDENTIALS_CHECK_HEADER.lower()])
        self.assertNotIn(credential_proxy_client.TASK_CREDENTIAL_HEADER.lower(), relay["headers"])
        # The check gave no answer: the command's result is the broker's.
        self.assertEqual(_ARGV, json.loads(command["body"])["argv"][: len(_ARGV)])
        self.assertEqual(_EXEC_EXIT_CODE, code)
        self.assertIn(_EXEC_STDERR, stderr.getvalue())
        self.assertNotIn("kubeconfig entry generated", stderr.getvalue())
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
