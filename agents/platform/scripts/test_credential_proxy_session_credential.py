"""The session role's credential (#5624, Track 7): the session-signing key.

A person's chat turn runs on a session pod. The gateway will mint it a
claims-only credential-proxy credential signed with the session-signing key, a
separate keypair from the dispatcher's task-signing key. These tests hold the
readers and the broker to: the session key verifies the claims-only shape and
nothing else, only for the session role, only for the TokenReview's pod and
UID; neither key set verifies the other's credentials; and with no credential
the session role is what it was.
"""

from __future__ import annotations

import http.client
import json
import os
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import credential_proxy
import task_credential
from credential_proxy import CredentialProxyHandler, Policy
import test_credential_proxy_profile as profile_tests
from test_credential_proxy_profile import _RecordingExecutor, _StubAuthenticator

FIXTURES = Path(__file__).resolve().parents[3] / "a2a" / "taskcred" / "testdata" / "session_fixtures.json"
DOC = json.loads(FIXTURES.read_text(encoding="utf-8"))
CASES = {case["name"]: case for case in DOC["cases"]}
SESSION = CASES["claims-only, signed by the session key"]
DISPATCHER = CASES["claims-only, signed by the task-signing key"]
WITH_TARGET = CASES["a target, a requester and interactive, signed by the session key"]
AT_CEILING = CASES["claims-only, signed by the session key, expiring at the lifetime ceiling"]
PAST_CEILING = CASES["claims-only, signed by the session key, expiring past the lifetime ceiling"]
NULL_CLAIMS = {claim: CASES[f"claims-only with a null {claim}, signed by the session key"]
               for claim in ("target", "trigger", "scheduled_run")}

SESSION_KEYS = task_credential.parse_session_keys(",".join(DOC["session_trusted"]))
TASK_KEYS = tuple(DOC["task_trusted"])
MAX_LIFETIME = float(DOC["max_lifetime_seconds"])
SKEW = float(DOC["skew_seconds"])

SESSION_SA = "system:serviceaccount:kubeagents-system:test-agent-a2a-session"
SESSION_POD = "chat-session-abc12"
POD_UID = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
PROFILE_SA = "system:serviceaccount:kubeagents-profiles:agentprofile-chat-read"
# Profile credentials that carry a permit (credential_proxy_fixtures.json).
PERMIT = profile_tests.CASES["a permit"]
UNATTENDED = profile_tests.CASES["the unattended permit, a builtin schedule trigger with a stream"]
UNATTENDED_REPORT = profile_tests.CASES["the unattended permit on a report credential"]


class _RevocationHandler(BaseHTTPRequestHandler):
    """The revocation process's check API, answering what the test sets."""

    def do_GET(self):  # noqa: N802 - http.server's name
        server = self.server
        server.requests.append(self.path)
        if server.delay:
            time.sleep(server.delay)
        status, body = server.answer
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - http.server's name
        pass

    def address_string(self):
        return "unix"


class FakeRevocations(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """A unix-socket HTTP server standing in for `a2a session-revocations`."""

    daemon_threads = True

    def __init__(self, path):
        super().__init__(path, _RevocationHandler)
        self.requests = []
        self.answer = (200, b'{"ok":true}')
        self.delay = 0.0

    def handle_error(self, request, client_address):
        # A client that gave up (the timeout test) breaks the pipe; that is
        # the case under test, not a failure of the fake.
        pass

    @classmethod
    def start(cls, test):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "revocations.sock")
        server = cls(path)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        test.addCleanup(os.rmdir, directory)
        test.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        return server


def _verdict(call) -> bool:
    try:
        call()
    except task_credential.TaskCredentialError:
        return False
    return True


class SessionFixtureTest(unittest.TestCase):
    """Go's VerifySession and Verify, and this module's, give one verdict per token."""

    def test_every_case_gets_its_session_and_task_verdict(self):
        for case in DOC["cases"]:
            with self.subTest(case=case["name"]):
                self.assertEqual(case["session_ok"], _verdict(lambda: task_credential.verify_session(
                    case["token"], SESSION_KEYS, case["now"], MAX_LIFETIME, SKEW)))
                self.assertEqual(case["task_ok"], _verdict(lambda: task_credential.verify(
                    case["token"], TASK_KEYS, case["now"], MAX_LIFETIME, SKEW)))

    def test_no_token_verifies_under_both_key_sets(self):
        self.assertTrue(SESSION["session_ok"] and DISPATCHER["task_ok"])
        for case in DOC["cases"]:
            self.assertFalse(case["session_ok"] and case["task_ok"], case["name"])

    def test_the_lifetime_ceiling_holds(self):
        task_credential.verify_session(AT_CEILING["token"], SESSION_KEYS, AT_CEILING["now"], MAX_LIFETIME, SKEW)
        with self.assertRaisesRegex(task_credential.TaskCredentialError, "ceiling"):
            task_credential.verify_session(PAST_CEILING["token"], SESSION_KEYS, PAST_CEILING["now"], MAX_LIFETIME, SKEW)

    def test_a_null_target_trigger_or_scheduled_run_is_refused(self):
        for claim, case in NULL_CLAIMS.items():
            with self.subTest(claim=claim), self.assertRaisesRegex(task_credential.TaskCredentialError, claim):
                task_credential.verify_session(case["token"], SESSION_KEYS, case["now"], MAX_LIFETIME, SKEW)

    def test_a_shape_verify_accepts_is_refused_for_the_session_rule(self):
        session_as_task_keys = task_credential.verify(WITH_TARGET["token"], SESSION_KEYS.keys, WITH_TARGET["now"], MAX_LIFETIME, SKEW)
        self.assertFalse(session_as_task_keys.claims_only)
        with self.assertRaisesRegex(task_credential.TaskCredentialError, "claims-only"):
            task_credential.verify_session(WITH_TARGET["token"], SESSION_KEYS, WITH_TARGET["now"], MAX_LIFETIME, SKEW)

    def test_each_verifier_takes_its_own_key_type_only(self):
        with self.assertRaisesRegex(task_credential.TaskCredentialError, "not a task-signing key list"):
            task_credential.verify(SESSION["token"], SESSION_KEYS, SESSION["now"], MAX_LIFETIME, SKEW)
        with self.assertRaisesRegex(task_credential.TaskCredentialError, "not session-signing keys"):
            task_credential.verify_session(SESSION["token"], SESSION_KEYS.keys, SESSION["now"], MAX_LIFETIME, SKEW)
        with self.assertRaisesRegex(task_credential.TaskCredentialError, "no session-signing key"):
            task_credential.verify_session(SESSION["token"], task_credential.SessionKeys(), SESSION["now"], MAX_LIFETIME, SKEW)

    def test_parse_session_keys(self):
        self.assertEqual((), task_credential.parse_session_keys("").keys)
        self.assertEqual((), task_credential.parse_session_keys(None).keys)
        key = DOC["session_trusted"][0]
        for raw in ("not-a-key", f"{key},{key}", f"{key},"):
            with self.subTest(raw=raw[:20]):
                with self.assertRaisesRegex(task_credential.TaskCredentialError, "session-signing keys"):
                    task_credential.parse_session_keys(raw)
        self.assertTrue(SESSION_KEYS.overlaps([key]))
        self.assertFalse(SESSION_KEYS.overlaps(TASK_KEYS))


class BindSessionTest(unittest.TestCase):
    def setUp(self):
        self.claims = task_credential.verify_session(SESSION["token"], SESSION_KEYS, SESSION["now"], MAX_LIFETIME, SKEW)

    def test_the_attested_pod_uid_and_session_profile_bind(self):
        task_credential.bind_session(self.claims, pod=SESSION_POD, pod_uid=POD_UID, profile="chat")

    def test_another_pod_uid_or_profile_is_refused(self):
        for kwargs, reason in (
            ({"pod": "chat-session-other", "pod_uid": POD_UID, "profile": "chat"}, "another pod"),
            ({"pod": "", "pod_uid": POD_UID, "profile": "chat"}, "another pod"),
            ({"pod": SESSION_POD, "pod_uid": "1b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0", "profile": "chat"}, "another pod UID"),
            ({"pod": SESSION_POD, "pod_uid": "", "profile": "chat"}, "another pod UID"),
            ({"pod": SESSION_POD, "pod_uid": POD_UID, "profile": "auditor"}, "another profile"),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(task_credential.TaskCredentialError, reason):
                    task_credential.bind_session(self.claims, **kwargs)


class SessionRouteTest(unittest.TestCase):
    """The broker end to end for a session caller."""

    ATTRIBUTES = (
        "policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator", "profile_gate", "session_gate",
    )

    def setUp(self):
        for attribute in self.ATTRIBUTES:
            self.addCleanup(
                self._restore, attribute, attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        self.executor = _RecordingExecutor()
        CredentialProxyHandler.executor = self.executor
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.max_request_bytes = 1 << 20
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.profile_gate = None
        self.now = SESSION["now"]
        self.revocations = FakeRevocations.start(self)
        self.use_principal(SESSION_POD, POD_UID)
        self.set_gate()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    @staticmethod
    def _restore(attribute, was_set, original):
        if was_set:
            setattr(CredentialProxyHandler, attribute, original)
        elif attribute in CredentialProxyHandler.__dict__:
            delattr(CredentialProxyHandler, attribute)

    def use_principal(self, pod, pod_uid):
        self.principal = credential_proxy.Principal(
            workload=SESSION_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_SESSION, pod=pod, pod_uid=pod_uid,
        )
        CredentialProxyHandler.authenticator = _StubAuthenticator(self.principal)

    def set_gate(self, trusted=SESSION_KEYS, socket_path=None, timeout=1.0):
        CredentialProxyHandler.session_gate = credential_proxy.SessionTurnGate(
            trusted=trusted, max_lifetime_raw=f"{DOC['max_lifetime_seconds']}s", clock=lambda: self.now,
            revocation_socket=socket_path or self.revocations.server_address, revocation_timeout=timeout,
        )

    def post(self, token=None, argv=("gcloud", "container", "clusters", "list")):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[credential_proxy.TASK_CREDENTIAL_HEADER] = token
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/exec",
            data=json.dumps({"argv": list(argv)}).encode("utf-8"), headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def assert_refused(self, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual("SECURITY_POLICY_BLOCKED", body.get("code"), body)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, body["rule"])
        self.assertEqual([], self.executor.calls, "a refused call reached the executor")

    def calls_without_kwargs_objects(self):
        # The executor's plain arguments; the per-connection objects (the
        # socket, the confined command) differ between any two requests.
        plain = (str, int, float, bool, type(None))
        return [(argv, {k: v for k, v in kwargs.items() if isinstance(v, plain)}) for argv, kwargs in self.executor.calls]

    def test_no_credential_is_the_session_role_as_it_was(self):
        # The same request with no gate at all and with a gate: one answer and
        # one executor call, so the gate changes nothing without a credential.
        CredentialProxyHandler.session_gate = None
        before = self.post()
        before_calls = self.calls_without_kwargs_objects()
        self.executor.calls.clear()
        self.set_gate()
        for token in (None, "", "   "):
            with self.subTest(token=token):
                self.assertEqual(before, self.post(token=token))
                self.assertEqual(before_calls, self.calls_without_kwargs_objects())
                self.executor.calls.clear()
        self.assertEqual(200, before[0], before)

    def test_a_bound_session_credential_is_admitted_as_the_session_role(self):
        without = self.post()
        without_calls = self.calls_without_kwargs_objects()
        self.executor.calls.clear()
        self.assertEqual(without, self.post(token=SESSION["token"]))
        self.assertEqual(without_calls, self.calls_without_kwargs_objects())

    def test_the_revocation_check_is_asked_with_the_jti_and_iat(self):
        claims = task_credential.verify_session(SESSION["token"], SESSION_KEYS, SESSION["now"], MAX_LIFETIME, SKEW)
        status, body = self.post(token=SESSION["token"])
        self.assertEqual(200, status, body)
        self.assertEqual(1, len(self.revocations.requests))
        url = urllib.parse.urlsplit(self.revocations.requests[0])
        self.assertEqual("/check", url.path)
        self.assertEqual({"jti": [claims.jti], "iat": [str(claims.issued_at)]}, urllib.parse.parse_qs(url.query))

    def test_the_revocation_check_is_not_asked_without_a_credential(self):
        status, body = self.post()
        self.assertEqual(200, status, body)
        self.assertEqual([], self.revocations.requests)

    def test_every_answer_but_ok_true_refuses_the_credential(self):
        for status, body in (
            (200, b'{"ok":false,"reason":"its turn has ended"}'),
            (403, b'{"ok":false,"reason":"its turn has ended"}'),
            (403, b'{"ok":true}'),
            (500, b'{"ok":true}'),
            (500, b"boom"),
            (200, b"not json"),
            (200, b""),
            (200, b'{"ok":"true"}'),
            (200, b'{"ok":1}'),
            (200, b"[true]"),
            (200, b'{"ok":true,"pad":"' + b"x" * credential_proxy.SESSION_REVOCATIONS_MAX_ANSWER_BYTES + b'"}'),
        ):
            with self.subTest(status=status, body=body[:60]):
                self.revocations.answer = (status, body)
                self.assert_refused(*self.post(token=SESSION["token"]))

    def test_the_session_refusals_say_what_they_always_said(self):
        # The session check's messages, pinned: the shared client
        # (_ask_revocations) must keep them word for word.
        path = self.revocations.server_address
        self.revocations.answer = (200, b'{"ok":false,"reason":"its turn has ended"}')
        with self.assertRaises(credential_proxy.TaskCredentialRefused) as refused:
            credential_proxy.check_session_revocation(path, "j1", 1, 1.0)
        self.assertEqual("the session credential is revoked or cannot be checked: its turn has ended (jti j1)",
                         str(refused.exception))
        self.revocations.answer = (500, b"boom")
        with self.assertRaises(credential_proxy.TaskCredentialRefused) as refused:
            credential_proxy.check_session_revocation(path, "j2", 1, 1.0)
        self.assertEqual("the session credential is revoked or cannot be checked (status 500) (jti j2)",
                         str(refused.exception))
        with self.assertRaises(credential_proxy.TaskCredentialRefused) as refused:
            credential_proxy.check_session_revocation(path + ".absent", "j3", 1, 1.0)
        self.assertRegex(str(refused.exception), r"^the session revocation check did not answer \(\w+\) \(jti j3\)$")
        self.assertNotIsInstance(refused.exception, credential_proxy.TaskCredentialEnded)

    def test_no_socket_refuses_the_credential(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.set_gate(socket_path=os.path.join(directory.name, "absent.sock"))
        self.assert_refused(*self.post(token=SESSION["token"]))
        status, body = self.post()
        self.assertEqual(200, status, body)

    def test_a_slow_answer_refuses_the_credential(self):
        self.revocations.delay = 0.5
        self.set_gate(timeout=0.1)
        self.assert_refused(*self.post(token=SESSION["token"]))

    def test_a_dispatcher_key_credential_is_refused(self):
        self.assert_refused(*self.post(token=DISPATCHER["token"]))

    def test_a_session_credential_for_another_pod_or_uid_is_refused(self):
        for pod, pod_uid in (("chat-session-other", POD_UID), (SESSION_POD, "1b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"), (SESSION_POD, "")):
            with self.subTest(pod=pod, pod_uid=pod_uid):
                self.use_principal(pod, pod_uid)
                self.assert_refused(*self.post(token=SESSION["token"]))

    def test_a_session_key_credential_of_another_shape_is_refused(self):
        for case in DOC["cases"]:
            if case["session_ok"]:
                continue
            with self.subTest(case=case["name"]):
                self.now = case["now"]
                self.assert_refused(*self.post(token=case["token"]))

    def test_a_credential_with_no_session_key_configured_is_refused(self):
        for gate in (None, credential_proxy.SessionTurnGate(trusted=None, max_lifetime_raw=None)):
            with self.subTest(gate=gate):
                CredentialProxyHandler.session_gate = gate
                self.assert_refused(*self.post(token=SESSION["token"]))

    def test_an_unusable_lifetime_refuses_every_session_credential(self):
        CredentialProxyHandler.session_gate = credential_proxy.SessionTurnGate(
            trusted=SESSION_KEYS, max_lifetime_raw="forever", clock=lambda: self.now,
        )
        self.assert_refused(*self.post(token=SESSION["token"]))
        status, body = self.post()
        self.assertEqual(200, status, body)

    def test_two_credential_headers_are_refused(self):
        body = json.dumps({"argv": ["gcloud", "container", "clusters", "list"]}).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/v1/exec")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(body)))
        connection.putheader(credential_proxy.TASK_CREDENTIAL_HEADER, SESSION["token"])
        connection.putheader(credential_proxy.TASK_CREDENTIAL_HEADER, SESSION["token"])
        connection.endheaders(body)
        response = connection.getresponse()
        self.assertEqual(403, response.status)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL, json.loads(response.read())["rule"])

    def test_the_session_gate_does_not_run_for_the_profile_role(self):
        # A profile caller's credential goes to the profile gate alone, which
        # trusts the task-signing key: a session-key credential is refused
        # there for its key, even with the session gate configured.
        CredentialProxyHandler.profile_gate = credential_proxy.ProfileTaskGate(
            trusted=TASK_KEYS,
            identities={PROFILE_SA: task_credential.ProfileIdentity("chat", "read")},
            max_lifetime_raw=f"{DOC['max_lifetime_seconds']}s",
            clock=lambda: self.now,
        )
        CredentialProxyHandler.authenticator = _StubAuthenticator(credential_proxy.Principal(
            workload=PROFILE_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE, pod=SESSION_POD, pod_uid=POD_UID,
        ))
        self.assert_refused(*self.post(token=SESSION["token"]))


class ProfileGateRefusesTheSessionKeyTest(unittest.TestCase):
    def test_the_profile_gate_refuses_a_session_key_credential_for_its_key(self):
        principal = credential_proxy.Principal(
            workload=PROFILE_SA, uid="sa-uid", role=credential_proxy.CALLER_ROLE_PROFILE, pod=SESSION_POD, pod_uid=POD_UID,
        )
        gate = credential_proxy.ProfileTaskGate(
            trusted=TASK_KEYS,
            identities={PROFILE_SA: task_credential.ProfileIdentity("chat", "read")},
            max_lifetime_raw=f"{DOC['max_lifetime_seconds']}s",
            clock=lambda: SESSION["now"],
        )
        with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "not a trusted task-signing key"):
            gate.admit(principal, SESSION["token"])
        # The dispatcher's claims-only credential, bound to the same pod, is
        # one the profile gate does take: the refusal above is the key's.
        self.assertIs(principal, gate.admit(principal, DISPATCHER["token"]))


class SessionGateEnvironmentTest(unittest.TestCase):
    """build_session_gate reads the operator's rendering."""

    BASE = {
        "CREDENTIAL_PROXY_AUTH_MODE": "serviceaccount",
        "CREDENTIAL_PROXY_ALLOWED_CALLERS": f"system:serviceaccount:ns:agent,{SESSION_SA}",
        "CREDENTIAL_PROXY_AUDIENCE": "aud-shell",
        "CREDENTIAL_PROXY_CHAT_AUDIENCE": "aud-chat",
        "CREDENTIAL_PROXY_SESSION_AUDIENCE": "aud-session",
        "CREDENTIAL_PROXY_SESSION_CALLERS": SESSION_SA,
        "KUBERNETES_SERVICE_HOST": "10.0.0.1",
    }

    def build(self, drop=(), **env):
        merged = {**self.BASE, **env}
        for name in drop:
            merged.pop(name, None)
        with mock.patch.dict(os.environ, merged, clear=True):
            return credential_proxy.build_session_gate(credential_proxy.build_authenticator())

    def test_the_session_key_is_trusted_with_the_session_role(self):
        gate = self.build(A2A_SESSION_SIGNING_PUBLIC_KEYS=DOC["session_trusted"][0])
        self.assertEqual(SESSION_KEYS, gate.trusted)
        self.assertEqual(task_credential.DEFAULT_MAX_LIFETIME_SECONDS, gate.max_lifetime)

    def test_a_lowered_lifetime_ceiling_reaches_the_gate(self):
        # The fixture credential expires 600s after its "now": inside the
        # default ceiling, past a lowered one of 300s.
        principal = credential_proxy.Principal(workload=SESSION_SA, role=credential_proxy.CALLER_ROLE_SESSION,
                                               pod=SESSION_POD, pod_uid=POD_UID)
        # The revocation check answers yes, so only the ceiling decides.
        revocations = FakeRevocations.start(self)
        default = self.build(A2A_SESSION_SIGNING_PUBLIC_KEYS=DOC["session_trusted"][0])
        default.clock = lambda: SESSION["now"]
        default.revocation_socket = revocations.server_address
        self.assertIs(principal, default.admit(principal, SESSION["token"]))
        lowered = self.build(A2A_SESSION_SIGNING_PUBLIC_KEYS=DOC["session_trusted"][0],
                             A2A_TASK_CREDENTIAL_MAX_LIFETIME="300s")
        self.assertEqual(300.0, lowered.max_lifetime)
        lowered.clock = lambda: SESSION["now"]
        lowered.revocation_socket = revocations.server_address
        with self.assertRaisesRegex(credential_proxy.TaskCredentialRefused, "ceiling"):
            lowered.admit(principal, SESSION["token"])

    def test_no_session_role_is_no_gate(self):
        self.assertIsNone(self.build(drop=("CREDENTIAL_PROXY_SESSION_AUDIENCE",),
                                     A2A_SESSION_SIGNING_PUBLIC_KEYS=DOC["session_trusted"][0]))

    def test_no_session_key_is_a_gate_that_refuses_every_credential(self):
        gate = self.build()
        self.assertIsNone(gate.trusted)
        principal = credential_proxy.Principal(workload=SESSION_SA, role=credential_proxy.CALLER_ROLE_SESSION,
                                               pod=SESSION_POD, pod_uid=POD_UID)
        self.assertIs(principal, gate.admit(principal, None))
        with self.assertRaises(credential_proxy.TaskCredentialRefused):
            gate.admit(principal, SESSION["token"])

    def test_a_session_key_that_is_also_a_task_key_stops_the_broker(self):
        key = DOC["session_trusted"][0]
        with self.assertRaisesRegex(RuntimeError, "also names"):
            self.build(A2A_SESSION_SIGNING_PUBLIC_KEYS=key, A2A_TASK_SIGNING_PUBLIC_KEYS=key)

    def test_malformed_session_keys_stop_the_broker(self):
        with self.assertRaisesRegex(RuntimeError, "A2A_SESSION_SIGNING_PUBLIC_KEYS"):
            self.build(A2A_SESSION_SIGNING_PUBLIC_KEYS="not-a-key")

    def test_the_two_env_names_agree_across_modules(self):
        self.assertEqual(task_credential.SESSION_SIGNING_KEYS_ENV, credential_proxy.SESSION_SIGNING_KEYS_ENV)




# The task check's ok answer echoes its kind (#10497's revocation process).
TASK_OK = b'{"ok":true,"kind":"task"}'


class TaskEndCheckTest(unittest.TestCase):
    """The task check (check_task_revocation) for a profile caller's credential that carries a permit.

    The same revocation process and socket as the session check, asked with
    kind=task. A credential without a permit is never asked about.
    """

    def setUp(self):
        self.revocations = FakeRevocations.start(self)
        self.revocations.answer = (200, TASK_OK)
        self.task_ends = True
        self.socket_path = None
        self.timeout = 1.0
        profile_tests.ProfileRouteTest.setUp(self)

    _restore = staticmethod(profile_tests.ProfileRouteTest._restore)
    post = profile_tests.ProfileRouteTest.post

    def set_gate(self):
        CredentialProxyHandler.profile_gate = credential_proxy.ProfileTaskGate(
            trusted=tuple(profile_tests.DOC["trusted"]),
            identities=self.identities,
            max_lifetime_raw=f"{profile_tests.DOC['max_lifetime_seconds']}s",
            clock=lambda: self.now,
            task_ends=self.task_ends,
            revocation_socket=self.socket_path or self.revocations.server_address,
            revocation_timeout=self.timeout,
        )

    def kubectl(self, case):
        return self.post({"argv": ["kubectl", "get", "pods"]}, token=case["token"])

    def assert_ended(self, status, body):
        self.assertEqual(403, status, body)
        self.assertEqual("SECURITY_POLICY_BLOCKED", body.get("code"), body)
        self.assertEqual(credential_proxy.RULE_TASK_CREDENTIAL_ENDED, body["rule"])
        self.assertEqual([], self.executor.calls, "a refused call reached the executor")

    def test_an_ok_answer_admits_a_permit_credential_and_is_asked_with_kind_jti_and_iat(self):
        claims = task_credential.verify(PERMIT["token"], tuple(profile_tests.DOC["trusted"]), PERMIT["now"],
                                        float(profile_tests.DOC["max_lifetime_seconds"]))
        status, body = self.kubectl(PERMIT)
        self.assertEqual(200, status, body)
        self.assertEqual(1, len(self.revocations.requests))
        url = urllib.parse.urlsplit(self.revocations.requests[0])
        self.assertEqual("/check", url.path)
        self.assertEqual({"kind": ["task"], "jti": [claims.jti], "iat": [str(claims.issued_at)]},
                         urllib.parse.parse_qs(url.query))

    def test_every_answer_but_ok_true_refuses_a_permit_credential(self):
        for status, body in (
            (200, b'{"ok":false,"reason":"its task has ended"}'),
            (403, b'{"ok":false,"reason":"its task has ended"}'),
            (403, b'{"ok":false,"reason":"not served by this revocation process"}'),
            (400, b'{"ok":false,"reason":"kind, if given, is session or task"}'),
            (403, b'{"ok":true}'),
            (500, b'{"ok":true}'),
            (200, b"not json"),
            (200, b""),
            (200, b'{"ok":"true"}'),
            (200, b'{"ok":1}'),
            (200, b"[true]"),
            (200, b'{"ok":true,"pad":"' + b"x" * credential_proxy.SESSION_REVOCATIONS_MAX_ANSWER_BYTES + b'"}'),
        ):
            with self.subTest(status=status, body=body[:60]):
                self.revocations.answer = (status, body)
                self.assert_ended(*self.kubectl(PERMIT))

    def test_no_socket_refuses_a_permit_credential(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.socket_path = os.path.join(directory.name, "absent.sock")
        self.set_gate()
        self.assert_ended(*self.kubectl(PERMIT))
        status, body = self.kubectl(profile_tests.VALID)
        self.assertEqual(200, status, body)

    def test_a_slow_answer_refuses_a_permit_credential(self):
        self.revocations.delay = 0.5
        self.timeout = 0.1
        self.set_gate()
        self.assert_ended(*self.kubectl(PERMIT))

    def test_each_permit_is_checked(self):
        for case in (PERMIT, UNATTENDED):
            with self.subTest(case=case["name"]):
                self.revocations.requests.clear()
                self.revocations.answer = (200, TASK_OK)
                status, body = self.kubectl(case)
                self.assertEqual(200, status, body)
                self.assertEqual(1, len(self.revocations.requests))
                self.revocations.answer = (403, b'{"ok":false,"reason":"its task has ended"}')
                self.executor.calls.clear()
                self.assert_ended(*self.kubectl(case))

    def test_a_report_credential_with_a_permit_is_checked(self):
        self.identities = {profile_tests.PROFILE_SA: task_credential.ProfileIdentity("auditor", "unattended")}
        self.set_gate()
        self.revocations.answer = (403, b'{"ok":false,"reason":"its task has ended"}')
        self.assert_ended(*self.kubectl(UNATTENDED_REPORT))

    def test_every_request_is_checked(self):
        for _ in range(3):
            status, body = self.kubectl(PERMIT)
            self.assertEqual(200, status, body)
        self.assertEqual(3, len(self.revocations.requests))
        self.revocations.answer = (403, b'{"ok":false,"reason":"its task has ended"}')
        self.executor.calls.clear()
        self.assert_ended(*self.kubectl(PERMIT))

    def test_an_ok_without_the_task_kind_is_refused(self):
        # A process that predates kind=task answers as the session check does,
        # with no kind: that's no task answer.
        for body in (b'{"ok":true}', b'{"ok":true,"kind":"session"}', b'{"ok":true,"kind":"Task"}', b'{"ok":true,"kind":null}'):
            with self.subTest(body=body):
                self.revocations.answer = (200, body)
                self.assert_ended(*self.kubectl(PERMIT))

    def test_a_refusal_while_the_process_catches_up_is_for_that_request_only(self):
        # During start-up the process refuses (not caught up yet). Nothing is
        # remembered: the same credential is admitted on retry once the process
        # answers ok.
        self.revocations.answer = (403, b'{"ok":false,"reason":"the dispatcher has not been heard for long enough"}')
        self.assert_ended(*self.kubectl(PERMIT))
        self.revocations.answer = (200, TASK_OK)
        self.executor.calls.clear()
        status, body = self.kubectl(PERMIT)
        self.assertEqual(200, status, body)
        self.assertEqual(1, len(self.executor.calls))
        self.assertEqual(2, len(self.revocations.requests))

    def test_a_credential_without_a_permit_is_never_checked(self):
        # The same answer and executor call with the check off and on, and
        # with nothing listening: no permit, no socket call.
        self.task_ends = False
        self.set_gate()
        before = self.kubectl(profile_tests.VALID)
        before_calls = list(self.executor.calls)
        self.assertEqual(200, before[0], before)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.task_ends = True
        for socket_path in (None, os.path.join(directory.name, "absent.sock")):
            with self.subTest(socket_path=socket_path):
                self.socket_path = socket_path
                self.set_gate()
                self.revocations.answer = (403, b'{"ok":false,"reason":"its task has ended"}')
                self.executor.calls.clear()
                self.assertEqual(before, self.kubectl(profile_tests.VALID))
                self.assertEqual(len(before_calls), len(self.executor.calls))
                self.assertEqual(before_calls[0][0], self.executor.calls[0][0])
        self.assertEqual([], self.revocations.requests)

    def test_check_end_asks_nothing_without_a_task_or_a_permit(self):
        gate = CredentialProxyHandler.profile_gate
        gate.revocation_socket = "/nonexistent/revocations.sock"
        gate.check_end(self.principal)
        valid = gate.admit(self.principal, profile_tests.VALID["token"])
        gate.check_end(valid)
        with self.assertRaises(credential_proxy.TaskCredentialEnded):
            gate.admit(self.principal, PERMIT["token"])
        with self.assertRaises(credential_proxy.TaskCredentialEnded):
            gate.check_end(gate._admit(self.principal, PERMIT["token"], False))

    def test_the_check_is_not_asked_when_the_task_half_is_not_running(self):
        # Readers first: without A2A_TASK_REVOCATIONS=1 the revocation process
        # runs no task half, so a permit credential is admitted as it was.
        self.task_ends = False
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.socket_path = os.path.join(directory.name, "absent.sock")
        self.set_gate()
        for case in (PERMIT, UNATTENDED):
            with self.subTest(case=case["name"]):
                status, body = self.kubectl(case)
                self.assertEqual(200, status, body)
        self.assertEqual([], self.revocations.requests)


class TaskEndCheckEnvironmentTest(unittest.TestCase):
    """build_profile_gate turns the task check on exactly when A2A_TASK_REVOCATIONS is "1"."""

    def build(self, **env):
        return profile_tests.ProfileEnvironmentTest.build(
            self,
            CREDENTIAL_PROXY_PROFILE_AUDIENCE="aud-profile",
            CREDENTIAL_PROXY_PROFILE_IDENTITIES=json.dumps({profile_tests.PROFILE_SA: {"profile": "auditor", "tier": "read"}}),
            A2A_TASK_SIGNING_PUBLIC_KEYS=profile_tests.DOC["trusted"][0],
            **env,
        )[1]

    BASE = profile_tests.ProfileEnvironmentTest.BASE

    def test_one_turns_the_check_on(self):
        gate = self.build(A2A_TASK_REVOCATIONS="1")
        self.assertTrue(gate.task_ends)
        self.assertEqual(credential_proxy.SESSION_REVOCATIONS_SOCKET, gate.revocation_socket)

    def test_anything_else_leaves_it_off(self):
        self.assertFalse(self.build().task_ends)
        for value in ("", "0", "true", "yes", " 1"):
            with self.subTest(value=value):
                self.assertFalse(self.build(A2A_TASK_REVOCATIONS=value).task_ends)


if __name__ == "__main__":
    unittest.main()
