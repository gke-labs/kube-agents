"""A task credential carrying the unattended write permit is held to its pod as read for each request.

The pod binding, the task gate and the handler are real; the API server and
the TokenReview are stand-ins. A credential without the permit is checked as
before.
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

NAMESPACE = "kubeagents-profiles"
SERVICE_ACCOUNT_TOKEN = "profile-worker-token"
LOOPBACK = "127.0.0.1"
KUBECTL_READ = {"argv": ["kubectl", "get", "pods"]}
POD_GONE = HTTPStatus.NOT_FOUND.value
POD_READ_FAILS = HTTPStatus.INTERNAL_SERVER_ERROR.value
REQUEST_TIMEOUT_SECONDS = 10
CACHE_SECONDS = credential_proxy.POD_ADDRESS_CACHE_SECONDS
PERMIT = profile_tests.CASES["the unattended permit, a builtin schedule trigger with a stream"]
# The confirmed-change permit (vcs:proposal-create) is held to a live pod the
# same way.
PROPOSAL_PERMIT = profile_tests.CASES["a permit"]
NO_PERMIT = profile_tests.VALID


class UnattendedPermitLivePodTest(unittest.TestCase):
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
        self.api = binding_tests.FakeApiServer()
        patcher = mock.patch.object(credential_proxy.urllib.request, "build_opener", self.api.build_opener)
        patcher.start()
        self.addCleanup(patcher.stop)

        # The shipped cache, on a clock that does not move: a cached entry
        # stays good for the whole test.
        self.binding = credential_proxy.PodAddressBinding(
            api_host="10.0.0.1", api_port="443", ca_file="", token_file=str(own_token),
            cache_seconds=CACHE_SECONDS, clock=lambda: 1000.0,
        )
        authenticator = credential_proxy.ServiceAccountAuthenticator(
            audience_roles={"aud": credential_proxy.CALLER_ROLE_PROFILE},
            allowed_callers=frozenset({profile_tests.PROFILE_SA}), api_host="10.0.0.1", api_port="443", ca_file="",
            token_file=str(own_token), cache_seconds=0.0, pod_binding=self.binding,
        )
        # The TokenReview stand-in is not cached (a cached review is rebound to
        # a profile map this test does not build); the pod cache is restored to
        # the shipped length the authenticator just capped.
        self.binding.cache_seconds = CACHE_SECONDS
        authenticator._review = lambda token: credential_proxy.Principal(
            workload=profile_tests.PROFILE_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE,
            pod=profile_tests.POD, pod_uid=profile_tests.POD_UID,
        )
        self.authenticator = authenticator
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
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def pod(self, phase="Running", terminating=False, uid=profile_tests.POD_UID, ips=(LOOPBACK,)):
        pod = binding_tests.pod_object(ips=ips, uid=uid, name=profile_tests.POD, namespace=NAMESPACE, phase=phase)
        if terminating:
            pod["metadata"]["deletionTimestamp"] = "2030-01-01T00:00:00Z"
        return pod

    def call(self, pod_read, case=PERMIT):
        """Send one request with ``case``'s credential, the pod read answering ``pod_read``; return status and log."""
        self.api.answers = [pod_read]
        connection = http.client.HTTPConnection(LOOPBACK, self.server.server_port, timeout=REQUEST_TIMEOUT_SECONDS)
        self.addCleanup(connection.close)
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            connection.request(
                "POST", "/v1/exec", body=json.dumps(KUBECTL_READ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {SERVICE_ACCOUNT_TOKEN}",
                    credential_proxy.TASK_CREDENTIAL_HEADER: case["token"],
                },
            )
            response = connection.getresponse()
            response.read()
        return response.status, "\n".join(logs.output)

    def warm(self, case=PERMIT):
        """One admitted request on a running pod, so its addresses are cached."""
        status, log = self.call(self.pod(), case)
        self.assertEqual(HTTPStatus.OK, status, log)
        return len(self.api.requests)

    def test_the_spelling_is_task_credentials(self):
        self.assertEqual(task_credential.PERMIT_VCS_UNATTENDED_WRITE, credential_proxy.VCS_UNATTENDED_WRITE_PERMIT)
        self.assertEqual(task_credential.PERMIT_VCS_PROPOSAL_CREATE, credential_proxy.VCS_PROPOSAL_CREATE_PERMIT)
        self.assertEqual(
            {task_credential.PERMIT_VCS_UNATTENDED_WRITE, task_credential.PERMIT_VCS_PROPOSAL_CREATE},
            set(credential_proxy.WRITE_PERMITS_NEEDING_A_LIVE_POD),
        )

    def test_the_proposal_permit_is_held_to_a_live_pod_too(self):
        self.assertIn(task_credential.PERMIT_VCS_PROPOSAL_CREATE, PROPOSAL_PERMIT["claims"]["permits"])
        reads = self.warm(PROPOSAL_PERMIT)
        self.assertEqual(2, reads, "the binding's read, then the permit's own")
        for pod_read, reason in (
            (self.pod(terminating=True), "is terminating"),
            (self.pod("Succeeded"), "has stopped"),
            (POD_GONE, "does not exist"),
        ):
            with self.subTest(reason=reason):
                calls = len(self.executor.calls)
                status, log = self.call(pod_read, PROPOSAL_PERMIT)
                self.assertEqual(HTTPStatus.FORBIDDEN, status, log)
                self.assertIn("a write permit needs a live pod", log)
                self.assertIn(reason, log)
                self.assertEqual(calls, len(self.executor.calls), "a refused call reached the executor")
        self.authenticator.pod_binding = None
        status, log = self.call(self.pod(), PROPOSAL_PERMIT)
        self.assertEqual(HTTPStatus.FORBIDDEN, status, log)
        self.assertIn("this broker binds no pod", log)

    def test_a_confirm_minted_credential_on_a_running_pod_is_accepted(self):
        """A person's confirm mints vcs:proposal-create today, so a false refusal
        here would break console confirms: while its pod runs, every request
        passes the live-pod check and reaches the executor, the cached request
        included, each with a pod read of its own."""
        self.assertIn(task_credential.PERMIT_VCS_PROPOSAL_CREATE, PROPOSAL_PERMIT["claims"]["permits"])
        for attempt in range(3):
            with self.subTest(attempt=attempt):
                calls, reads = len(self.executor.calls), len(self.api.requests)
                status, log = self.call(self.pod(), PROPOSAL_PERMIT)
                self.assertEqual(HTTPStatus.OK, status, log)
                self.assertEqual(calls + 1, len(self.executor.calls), "an admitted request didn't reach the executor")
                self.assertGreater(len(self.api.requests), reads, "the permit's own pod read didn't happen")

    def test_a_running_pod_admits_the_permit_with_a_read_of_its_own(self):
        reads = self.warm()
        self.assertEqual(2, reads, "the binding's read, then the permit's own")
        self.assertEqual(1, len(self.executor.calls))
        status, log = self.call(self.pod())
        self.assertEqual(HTTPStatus.OK, status, log)
        self.assertEqual(3, len(self.api.requests), "the permit read again; the binding used its cache")

    def test_the_permit_is_refused_once_its_pod_ends_even_with_its_addresses_cached(self):
        for pod_read, reason in (
            (self.pod("Succeeded"), "has stopped"),
            (self.pod("Failed"), "has stopped"),
            (self.pod(terminating=True), "is terminating"),
            (POD_GONE, "does not exist"),
            (POD_READ_FAILS, "could not be read: HTTP 500"),
            (self.pod(uid="another-uid"), "UID differs"),
            (self.pod(ips=("10.9.9.9",)), "did not come from the token's pod"),
        ):
            with self.subTest(reason=reason):
                reads = self.warm()
                calls = len(self.executor.calls)
                status, log = self.call(pod_read)
                self.assertEqual(HTTPStatus.FORBIDDEN, status, log)
                self.assertIn("a write permit needs a live pod", log)
                self.assertIn(reason, log)
                self.assertEqual(reads + 1, len(self.api.requests), "the permit's own read, the binding's cached")
                self.assertEqual(calls, len(self.executor.calls), "a refused call reached the executor")

    def test_an_unexpected_failure_of_the_read_refuses_the_permit(self):
        self.warm()
        with mock.patch.object(self.binding, "_read_pod", side_effect=RuntimeError("boom")):
            status, log = self.call(self.pod())
        self.assertEqual(HTTPStatus.FORBIDDEN, status, log)
        self.assertIn("could not be read: RuntimeError", log)
        self.assertEqual(1, len(self.executor.calls))

    def test_an_unknown_peer_refuses_the_permit(self):
        principal = credential_proxy.Principal(
            workload=profile_tests.PROFILE_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE,
            pod=profile_tests.POD, pod_uid=profile_tests.POD_UID,
        )
        self.api.answers = [self.pod()]
        for peer in (None, "", "not-an-address", "127.0.0.1, 10.0.0.9"):
            with self.subTest(peer=peer), self.assertRaisesRegex(
                credential_proxy.AuthenticationError, "peer address is unknown"
            ):
                self.binding.check_live(principal, peer)
        self.assertEqual([], self.api.requests, "the pod was read for an unknown peer")

    def test_a_report_credential_with_the_permit_is_held_to_its_pod(self):
        CredentialProxyHandler.profile_gate.identities = {
            profile_tests.PROFILE_SA: task_credential.ProfileIdentity("auditor", "unattended")
        }
        report = profile_tests.CASES["the unattended permit on a report credential"]
        self.api.answers = [self.pod()]
        self.call(self.pod(), report)
        reads = len(self.api.requests)
        self.assertEqual(2, reads, "the binding's read, then the permit's own")
        status, log = self.call(self.pod(terminating=True), report)
        self.assertEqual(HTTPStatus.FORBIDDEN, status, log)
        self.assertIn("is terminating", log)

    def test_a_credential_without_the_permit_keeps_the_cached_path(self):
        # A terminating pod is not refused for it, and its pod is read once.
        reads = self.warm(NO_PERMIT)
        self.assertEqual(1, reads)
        status, log = self.call(self.pod(terminating=True), NO_PERMIT)
        self.assertEqual(HTTPStatus.OK, status, log)
        self.assertEqual(1, len(self.api.requests), "a credential without the permit read its pod again")

    def test_the_permit_is_refused_with_no_pod_binding(self):
        self.authenticator.pod_binding = None
        status, log = self.call(self.pod())
        self.assertEqual(HTTPStatus.FORBIDDEN, status, log)
        self.assertIn("this broker binds no pod", log)
        self.assertEqual([], self.executor.calls)
        # Without the permit the same broker admits as before.
        status, log = self.call(self.pod(), NO_PERMIT)
        self.assertEqual(HTTPStatus.OK, status, log)


if __name__ == "__main__":
    unittest.main()
