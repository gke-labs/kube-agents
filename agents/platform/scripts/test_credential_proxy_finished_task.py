"""The broker refuses a task's credential when the pod of its one-task Job ended.

The pod of a finished one-task Job is in a final phase, or it is gone. This
test puts the broker's pod binding and its task gate, both real, behind one
handler. It sends one request, with one ServiceAccount token and one task
credential that is inside its lifetime, while the pod runs and in each of
those states.
"""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import credential_proxy
import task_credential
import test_credential_proxy_pod_binding as binding_tests
import test_credential_proxy_profile as profile_tests
from credential_proxy import CredentialProxyHandler, Policy

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

NAMESPACE = "kubeagents-profiles"
SERVICE_ACCOUNT_TOKEN = "profile-worker-token"
LOOPBACK = "127.0.0.1"
KUBECTL_READ = {"argv": ["kubectl", "get", "pods"]}
POD_GONE = HTTPStatus.NOT_FOUND.value
REQUEST_TIMEOUT_SECONDS = 10


class FinishedTaskCredentialTest(unittest.TestCase):
    def setUp(self):
        attributes = ("policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator", "profile_gate")
        for attribute in attributes:
            self.addCleanup(
                profile_tests.ProfileRouteTest._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        own_token = Path(tmp.name) / "token"
        own_token.write_text("broker-own-token", encoding="utf-8")
        # The pod read goes to this stand-in for the API server; the binding's
        # own handling of its answer runs for real.
        self.api = binding_tests.FakeApiServer()
        patcher = mock.patch.object(credential_proxy.urllib.request, "build_opener", self.api.build_opener)
        patcher.start()
        self.addCleanup(patcher.stop)

        binding = credential_proxy.PodAddressBinding(
            api_host="10.0.0.1", api_port="443", ca_file="", token_file=str(own_token), cache_seconds=0.0,
        )
        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={"aud": credential_proxy.CALLER_ROLE_PROFILE},
            allowed_callers=frozenset({profile_tests.PROFILE_SA}), api_host="10.0.0.1", api_port="443", ca_file="",
            token_file=str(own_token), cache_seconds=0.0, pod_binding=binding,
        )
        # The TokenReview step is a stand-in: it answers with the worker's pod.
        authenticator._review = lambda token: credential_proxy.Principal(
            workload=profile_tests.PROFILE_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE,
            pod=profile_tests.POD, pod_uid=profile_tests.POD_UID,
        )
        CredentialProxyHandler.authenticator = authenticator
        CredentialProxyHandler.profile_gate = credential_proxy.ProfileTaskGate(
            trusted=tuple(profile_tests.DOC["trusted"]),
            identities={profile_tests.PROFILE_SA: task_credential.ProfileIdentity("auditor", "read")},
            max_lifetime_raw=f"{profile_tests.DOC['max_lifetime_seconds']}s",
            clock=lambda: profile_tests.VALID["now"],
        )
        self.executor = profile_tests._RecordingExecutor()
        CredentialProxyHandler.executor = self.executor
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True

        self.server = ThreadingHTTPServer((LOOPBACK, 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def pod(self, phase):
        return binding_tests.pod_object(
            ips=(LOOPBACK,), uid=profile_tests.POD_UID, name=profile_tests.POD, namespace=NAMESPACE, phase=phase,
        )

    def call(self, pod_read):
        """Send the one request, with the pod read answering ``pod_read``; return its status and the broker's log."""
        self.api.answers = [pod_read]
        # http.client, since the broker's urllib opener is the stand-in above.
        connection = http.client.HTTPConnection(LOOPBACK, self.server.server_port, timeout=REQUEST_TIMEOUT_SECONDS)
        self.addCleanup(connection.close)
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            connection.request(
                "POST", "/v1/exec", body=json.dumps(KUBECTL_READ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {SERVICE_ACCOUNT_TOKEN}",
                    credential_proxy.TASK_CREDENTIAL_HEADER: profile_tests.VALID["token"],
                },
            )
            response = connection.getresponse()
            response.read()
        return response.status, "\n".join(logs.output)

    def test_the_credential_of_a_task_whose_job_pod_ended_is_refused(self):
        # The task runs: the broker admits the call and runs the command.
        status, log = self.call(self.pod("Running"))
        self.assertEqual(HTTPStatus.OK, status, log)
        self.assertEqual(1, len(self.executor.calls))

        # The task is over. The same token and the same task credential, at the
        # same time on the gate's clock, are refused in each state that the
        # pod of a finished Job can have.
        for pod_read, reason in (
            (self.pod("Succeeded"), "has stopped"),
            (self.pod("Failed"), "has stopped"),
            (POD_GONE, "does not exist"),
        ):
            with self.subTest(reason=reason, pod_read=pod_read):
                status, log = self.call(pod_read)
                self.assertEqual(HTTPStatus.UNAUTHORIZED, status, log)
                self.assertIn(f"the token's pod {NAMESPACE}/{profile_tests.POD} {reason}", log)
                self.assertEqual(1, len(self.executor.calls), "a refused call reached the executor")


if __name__ == "__main__":
    unittest.main()
