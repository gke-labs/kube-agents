"""Unit tests for the credential proxy's `/v1/exec` route: its gates, replies, redaction and capacity.

`FeedbackRouteTest` is here too: it runs on the same loopback server, `_ExecRouteServer`.

Split from `test_credential_proxy.py`, which holds the rest of the broker's tests.

Run: python3 -m unittest test_credential_proxy_exec_route -v
"""

import contextlib
import http.client
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import credential_proxy
import config_connector_metadata
import credential_proxy_client
import feedback_broker
import container_metadata
import instance_metadata
import no_live_kubectl
from credential_proxy import (
    CommandExecutor,
    CredentialProxyHandler,
    Policy,
)
from credential_proxy_test_support import (
    _BODY_LARGER_THAN_SOCKET_BUFFERS,
    _SHORT_IDLE_SECONDS,
)

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)
# The command timeout of the executors that these tests share. It exists to end
# a hang: no test here gets its result from it, and a test of a timeout sets a
# shorter one itself. At 5 seconds a stub that a busy runner held back ran past
# it, and the test failed on the empty output.
EXECUTOR_HANG_DEADLINE_SECONDS = 60


def setUpModule():
    # No test here reaches a cluster: a read of the state ConfigMap that a test
    # leaves unstubbed is unreadable, and any other kubectl found on PATH fails
    # the module.
    global _NO_KUBECTL
    _NO_KUBECTL = no_live_kubectl.install()


def tearDownModule():
    _NO_KUBECTL.uninstall()


class _ExecRouteServer(unittest.TestCase):
    """A proxy serving /v1/exec on loopback, with an empty policy."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        policy_path = Path(self.temp_dir.name) / "policy.json"
        policy_path.write_text(
            json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8"
        )
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=EXECUTOR_HANG_DEADLINE_SECONDS,
            max_output_bytes=4096,
            state_dir=str(Path(self.temp_dir.name) / "state"),
            scoped_pool=None,
        )
        CredentialProxyHandler.max_request_bytes = 65536
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, payload):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/exec",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())



class GitLeaseGateWiringTest(_ExecRouteServer):
    """The git gates over HTTP, through /v1/exec.

    `/v1/exec` refuses `git` outright (`ExecRouteRefusesGitTest`), so these
    put it back on the route to reach the gates behind that refusal: they are
    what stands if `git` is ever admitted there again.
    """

    def setUp(self):
        patcher = mock.patch.object(
            credential_proxy,
            "EXEC_ROUTE_EXECUTABLES",
            (*credential_proxy.EXEC_ROUTE_EXECUTABLES, "git"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def test_an_unleased_commit_comes_back_as_a_policy_block(self):
        # The shim renders `SECURITY_POLICY_BLOCKED` as a refusal the agent can
        # read and act on, rather than an unexplained proxy failure.
        workspace = CredentialProxyHandler.executor.workspace_dir
        status, body = self.post(
            {"argv": ["git", "commit", "-m", "x"], "cwd": str(workspace)}
        )
        self.assertEqual(403, status)
        self.assertEqual("blocked", body["status"])
        self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
        self.assertEqual("git.workspace.lease", body["rule"])
        self.assertIn("audit_report.py start", body["message"])

    def test_a_refused_kubectl_write_carries_its_verb_and_render_flag(self):
        status, body = self.post({"argv": ["kubectl", "scale", "deploy/x", "--replicas=3"], "cwd": "/tmp"})
        self.assertEqual(403, status)
        self.assertEqual("kubernetes.read-only", body["rule"])
        self.assertEqual(["scale"], body["verb"], "the positional after the verb is the caller's and stays out of the body")
        self.assertFalse(body["local_render"])
        self.assertIs(True, body["write_refusal"])
        status, body = self.post({"argv": ["kubectl", "create", "deployment", "x", "--image=y", "--dry-run=client"], "cwd": "/tmp"})
        self.assertEqual(403, status)
        self.assertEqual(["create"], body["verb"])
        self.assertTrue(body["local_render"])
        self.assertIs(False, body["write_refusal"])
        status, body = self.post({"argv": ["kubectl", "rollout", "restart", "deploy/x\npolicy render: local"], "cwd": "/tmp"})
        self.assertEqual(["rollout", "restart"], body["verb"])
        status, body = self.post({"argv": ["kubectl", "certificate", "approve", "csr-tenant-b"], "cwd": "/tmp"})
        self.assertEqual(["certificate", "approve"], body["verb"])
        status, body = self.post({"argv": ["kubectl", "rollout", "csr-tenant-b", "deploy/x"], "cwd": "/tmp"})
        self.assertEqual(["rollout"], body["verb"], "a word after a subcommand verb that is not a subcommand is the caller's")
        status, body = self.post({"argv": ["kubectl", "cluster-info", "dump"], "cwd": "/tmp"})
        self.assertEqual(["cluster-info", "dump"], body["verb"])
        # Every multi-word verb the policy knows is in the vocabulary.
        policy = credential_proxy.command_policy
        for head, second in sorted(v for v in policy.KUBECTL_READ_VERBS | policy.KUBECTL_REFUSED_SUBCOMMANDS if len(v) > 1):
            self.assertIn(second, credential_proxy._KUBECTL_SUBCOMMANDS[head], (head, second))

    def test_a_config_flag_comes_back_as_a_policy_block(self):
        # Refused before the lease check, and with its own rule id: an agent
        # that gets "take a lease" back for `git -c` would take a lease and try
        # again, which is a refusal that teaches the wrong lesson.
        workspace = CredentialProxyHandler.executor.workspace_dir
        status, body = self.post(
            {
                "argv": ["git", "-c", "protocol.ext.allow=always", "clone",
                         "ext::sh -c id", "d"],
                "cwd": str(workspace),
            }
        )
        self.assertEqual(403, status)
        self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
        self.assertEqual("git.argument.refused", body["rule"])

    def test_an_unallowlisted_builtin_subcommand_comes_back_as_a_policy_block(self):
        workspace = CredentialProxyHandler.executor.workspace_dir
        status, body = self.post(
            {"argv": ["git", "gc"], "cwd": str(workspace)}
        )
        self.assertEqual(403, status)
        self.assertEqual("blocked", body["status"])
        self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
        self.assertEqual("git.argument.refused", body["rule"])
        self.assertIn("subcommand is not supported by the credential proxy", body["message"])

    def test_a_leased_commit_reaches_the_executor(self):
        workspace = (
            CredentialProxyHandler.executor.workspace_dir / "gitops" / "t_card"
        )
        (workspace / "acme__fleet").mkdir(parents=True)
        (workspace / ".lease").write_text('{"lease": "t_card"}', encoding="utf-8")
        status, body = self.post(
            {
                "argv": ["git", "status", "--porcelain"],
                "cwd": str(workspace / "acme__fleet"),
            }
        )
        # git runs and fails on "not a repository" — what matters is that the
        # gate let it through rather than answering 403 itself.
        self.assertEqual(200, status)
        self.assertEqual("completed", body["status"])

    def test_an_alias_in_leased_repo_is_expanded_and_executed_over_v1_exec(self):
        workspace = (
            CredentialProxyHandler.executor.workspace_dir / "gitops" / "t_card"
        )
        repo_dir = workspace / "acme__fleet"
        subprocess.run(["git", "init", "--quiet", str(repo_dir)], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "config", "alias.status-short", "status --porcelain"], check=True)
        (workspace / ".lease").write_text('{"lease": "t_card"}', encoding="utf-8")

        executed_argvs = []
        original_execute = CredentialProxyHandler.executor.execute

        def recording_execute(argv, **kwargs):
            executed_argvs.append(argv)
            return original_execute(argv, **kwargs)

        with mock.patch.object(CredentialProxyHandler.executor, "execute", side_effect=recording_execute):
            status, body = self.post(
                {
                    "argv": ["git", "status-short"],
                    "cwd": str(repo_dir),
                }
            )
        self.assertEqual(200, status)
        self.assertEqual("completed", body["status"])
        self.assertTrue(len(executed_argvs) > 0)
        self.assertEqual(["git", "status", "--porcelain"], executed_argvs[0])


class ExecRouteRefusesGitTest(_ExecRouteServer):
    """`git` posted to /v1/exec never runs, leased workspace or not.

    The broker's `git` carries its credential helper, so a read the lease gate
    does not fence -- `ls-remote` of a private repository -- would answer under
    the broker's credential. A sandbox reaches a repository through the verbs.
    """

    def assert_refused(self, argv, cwd):
        status, body = self.post({"argv": argv, "cwd": cwd})
        self.assertEqual(403, status)
        self.assertEqual("executable.allowlist", body["rule"])

    def test_a_read_the_lease_gate_does_not_fence_is_refused(self):
        workspace = CredentialProxyHandler.executor.workspace_dir
        self.assert_refused(
            ["git", "ls-remote", "https://github.com/acme/private.git"], str(workspace)
        )

    def test_a_leased_command_is_refused_too(self):
        workspace = (
            CredentialProxyHandler.executor.workspace_dir / "gitops" / "t_card"
        )
        (workspace / "acme__fleet").mkdir(parents=True)
        (workspace / ".lease").write_text('{"lease": "t_card"}', encoding="utf-8")
        self.assert_refused(["git", "status", "--porcelain"], str(workspace / "acme__fleet"))
        self.assertNotIn("git", credential_proxy.EXEC_ROUTE_EXECUTABLES)

    def test_the_verbs_only_the_retired_workspace_ran_are_refused_as_before(self):
        """`diff`, `grep` and `check-ref-format` left the git argument gate
        with the content workspace. /v1/exec refuses `git` before that gate,
        so the answer to them is the allowlist's, as it was."""
        workspace = CredentialProxyHandler.executor.workspace_dir
        for argv in (["git", "diff"], ["git", "grep", "x"], ["git", "check-ref-format", "refs/heads/main"]):
            with self.subTest(argv=argv):
                self.assertNotIn(argv[1], credential_proxy.ALLOWED_GIT_SUBCOMMANDS)
                self.assert_refused(argv, str(workspace))


class ResourcePressureRouteTest(unittest.TestCase):
    """The resource watermark gate (#4333) as a caller meets it: over /v1/exec
    and /v1/vcs/*, and on the watcher's Kubernetes reads."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        policy_path = root / "policy.json"
        policy_path.write_text(json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8")
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=EXECUTOR_HANG_DEADLINE_SECONDS,
            max_output_bytes=4096,
            state_dir=str(root / "state"),
            scoped_pool=None,
        )
        stub_dir = root / "bin"
        stub_dir.mkdir()
        for exe in ("kubectl", "gcloud"):
            stub = stub_dir / exe
            stub.write_text("#!/bin/bash\necho pods\n", encoding="utf-8")
            stub.chmod(0o755)
            CredentialProxyHandler.executor.executables[exe] = str(stub)
        CredentialProxyHandler.max_request_bytes = 65536
        self.cgroup = root / "cgroup"
        self.cgroup.mkdir()
        (self.cgroup / "memory.max").write_text("1000\n")
        self.set_memory_percent(86)
        self.gate = credential_proxy.ResourceWatermarkGate(
            credential_proxy.watermark_thresholds_from_env({}),
            (credential_proxy.WatchedVolume("tmp", root / "tmp", 1000),),
            cgroup_dir=self.cgroup,
            tree_bytes=lambda path: 0,
            retry_after=lambda low, high: 11,
        )
        CredentialProxyHandler.executor.watermark_gate = self.gate
        CredentialProxyHandler.watermark_gate = self.gate
        self.addCleanup(setattr, CredentialProxyHandler, "watermark_gate", None)
        self.metrics = credential_proxy.ProxyMetrics()
        self.addCleanup(setattr, CredentialProxyHandler, "metrics", CredentialProxyHandler.metrics)
        CredentialProxyHandler.metrics = self.metrics
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def set_memory_percent(self, percent):
        (self.cgroup / "memory.current").write_text(f"{percent * 10}\n")

    def as_role(self, role):
        authenticator = types.SimpleNamespace(
            authenticates=True,
            authenticate=lambda headers: credential_proxy.Principal(workload="system:serviceaccount:ns:caller", role=role),
        )
        patcher = mock.patch.object(CredentialProxyHandler, "authenticator", authenticator)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, payload, path="/v1/exec"):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, dict(response.headers), json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), json.loads(error.read())

    def test_a_shell_caller_at_the_hard_watermark_is_answered_429_with_retry_after(self):
        self.as_role(credential_proxy.CALLER_ROLE_SHELL)
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            status, headers, body = self.post({"argv": ["gcloud", "container", "clusters", "list"]})
        self.assertEqual(429, status)
        self.assertEqual("11", headers["Retry-After"])
        self.assertEqual(
            {"status": "busy", "code": "CREDENTIAL_PROXY_RESOURCE_PRESSURE", "retry_after": 11},
            {key: body[key] for key in ("status", "code", "retry_after")},
        )
        self.assertIn("hard resource watermark (memory=86%)", body["error"])
        self.assertIn("command refused under resource pressure request_id=", "\n".join(logs.output))
        self.assertEqual(0, CredentialProxyHandler.executor.slots_in_use)
        # The shell role is interactive to the executor's class caps (admission_class) and
        # background to the gate (INTERACTIVE_ROLES); the counter carries the former.
        self.assertIn(
            'kubeagents_credential_proxy_admission_refusals_total{bound="pressure",class="interactive"} 1',
            self.metrics.render(),
        )
        self.assertIn('status="busy"', self.metrics.render())

    def test_a_session_caller_is_admitted_at_the_hard_watermark_and_everyone_under_it(self):
        self.as_role(credential_proxy.CALLER_ROLE_SESSION)
        status, headers, body = self.post({"argv": ["gcloud", "container", "clusters", "list"]})
        self.assertEqual(200, status, body)
        self.assertNotIn("Retry-After", headers)
        self.set_memory_percent(50)
        self.as_role(credential_proxy.CALLER_ROLE_SHELL)
        status, _, body = self.post({"argv": ["gcloud", "container", "clusters", "list"]})
        self.assertEqual(200, status, body)

    def test_a_vcs_verb_at_the_hard_watermark_is_answered_429_before_its_body_is_read(self):
        self.as_role(credential_proxy.CALLER_ROLE_SHELL)
        with (
            mock.patch.object(CredentialProxyHandler, "vcs", object(), create=True),
            mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value={"probe": lambda payload: {"ok": True}}),
        ):
            status, headers, body = self.post({}, path="/v1/vcs/probe")
        self.assertEqual(429, status)
        self.assertEqual("11", headers["Retry-After"])
        self.assertEqual("CREDENTIAL_PROXY_RESOURCE_PRESSURE", body["code"])

    def _watcher_handler(self, path):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.command = "GET"
        handler.path = path
        handler.headers = {}
        handler.principal = credential_proxy.Principal(workload="system:serviceaccount:ns:gateway", role=credential_proxy.CALLER_ROLE_WATCHER)
        handler.replies = []
        handler._json = lambda status, payload, headers=None: handler.replies.append((status, payload, headers))
        handler.endpoints_asked = []
        handler._watcher_cluster_endpoint = lambda target, request_id: handler.endpoints_asked.append(target) or None
        return handler

    def test_a_vcs_request_refused_after_its_slot_wait_still_delivers_its_503_under_a_large_body(self):
        # The queue refusal takes the same branch as the gate's, after a wait:
        # the vcs route enters its slot before reading the body, and a wait
        # that runs the whole of COMMAND_SLOT_WAIT_SECONDS ends after the
        # request's own read deadline, counted from its first byte, has
        # passed. The drain must then still read the body, under a deadline
        # of its own, or its first read fails before any byte, the 503 is
        # written over an unread body and the close resets a caller still
        # sending the bundle. Drained, the 503 is framed on a connection kept
        # open, and the next request on it is answered.
        self.as_role(credential_proxy.CALLER_ROLE_SHELL)
        body = json.dumps({"repository": "acme/fleet", "pad": "x" * _BODY_LARGER_THAN_SOCKET_BUFFERS}).encode("utf-8")

        def wait_out_the_queue(*_args):
            time.sleep(_SLOT_WAIT_PAST_THE_WINDOW_SECONDS)
            raise credential_proxy.CommandSlotUnavailable("every slot is taken")

        with (
            mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS),
            mock.patch.object(CredentialProxyHandler, "vcs", mock.Mock()),
            mock.patch.object(CredentialProxyHandler, "_request_slot", side_effect=wait_out_the_queue),
            self.assertLogs(credential_proxy.LOGGER, level="WARNING"),
        ):
            request = (
                b"POST /v1/vcs/publish HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
            )
            with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=10) as client:
                try:
                    client.sendall(request)
                    refusal = http.client.HTTPResponse(client)
                    refusal.begin()
                    payload = refusal.read()
                except OSError as exc:
                    self.fail(
                        "the broker abandoned the connection instead of delivering its 503, "
                        f"which reads to a caller as a dead broker: {exc}"
                    )
                self.assertEqual(503, refusal.status)
                self.assertNotEqual("close", (refusal.getheader("Connection") or "").lower())
                self.assertEqual("CREDENTIAL_PROXY_BUSY", json.loads(payload)["code"])
                client.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                probe = http.client.HTTPResponse(client)
                probe.begin()
                self.assertEqual((200, b'{"status":"ok"}'), (probe.status, probe.read()))

    def test_a_vcs_request_admitted_after_its_slot_wait_reads_its_body_and_keeps_the_connection(self):
        # The refusal above, admitted instead: the slot wait ends after the
        # connection's window, counted from the request's first byte, has
        # passed, and the body is then read under the route's own deadline,
        # which runs from admission. Were the connection's deadline left
        # armed, the first read would fail before any byte and the request
        # would go unanswered. The body read is counted, so the answer is
        # framed with no announced close, and the next request on the same
        # connection is answered.
        self.as_role(credential_proxy.CALLER_ROLE_SHELL)
        pad = "x" * _BODY_LARGER_THAN_SOCKET_BUFFERS
        body = json.dumps({"repository": "acme/fleet", "pad": pad}).encode("utf-8")

        @contextlib.contextmanager
        def admitted_after_the_window(*_args):
            time.sleep(_SLOT_WAIT_PAST_THE_WINDOW_SECONDS)
            yield

        with (
            mock.patch.object(credential_proxy, "KEEPALIVE_IDLE_SECONDS", _SHORT_IDLE_SECONDS),
            mock.patch.object(CredentialProxyHandler, "vcs", mock.Mock()),
            mock.patch.object(CredentialProxyHandler, "max_request_bytes", 2 * len(body)),
            mock.patch.object(CredentialProxyHandler, "_request_slot", admitted_after_the_window),
            mock.patch.object(
                credential_proxy.vcs_broker,
                "route_table",
                return_value={"publish": lambda payload: {"padded": len(payload["pad"])}},
            ),
            mock.patch.object(credential_proxy.vcs_broker, "UNGATED_VERBS", frozenset({"publish"})),
        ):
            request = (
                b"POST /v1/vcs/publish HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
            )
            with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=10) as client:
                try:
                    client.sendall(request)
                    answer = http.client.HTTPResponse(client)
                    answer.begin()
                    payload = answer.read()
                except OSError as exc:
                    self.fail(f"the admitted request went unanswered: {exc}")
                self.assertEqual(200, answer.status)
                self.assertEqual({"padded": len(pad)}, json.loads(payload))
                self.assertNotEqual("close", (answer.getheader("Connection") or "").lower())
                client.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                probe = http.client.HTTPResponse(client)
                probe.begin()
                self.assertEqual((200, b'{"status":"ok"}'), (probe.status, probe.read()))

    def test_a_watcher_list_at_the_hard_watermark_is_refused_and_a_watch_passes(self):
        listing = self._watcher_handler("/v1/k8s/kagents-dev/us-central1/prod/api/v1/events?limit=500")
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            listing._handle_watcher_k8s()
        status, payload, headers = listing.replies[0]
        self.assertEqual(HTTPStatus.TOO_MANY_REQUESTS, status)
        self.assertEqual("CREDENTIAL_PROXY_RESOURCE_PRESSURE", payload["code"])
        self.assertEqual({"Retry-After": "11"}, headers)
        self.assertEqual([], listing.endpoints_asked)
        watch = self._watcher_handler("/v1/k8s/kagents-dev/us-central1/prod/api/v1/events?watch=true&resourceVersion=1")
        watch._handle_watcher_k8s()
        self.assertEqual([], watch.replies)
        self.assertEqual(1, len(watch.endpoints_asked))
        self.set_memory_percent(50)
        listing = self._watcher_handler("/v1/k8s/kagents-dev/us-central1/prod/api/v1/events?limit=500")
        listing._handle_watcher_k8s()
        self.assertEqual([], listing.replies)
        self.assertEqual(1, len(listing.endpoints_asked))


class ExecRouteTruncationReplyTest(unittest.TestCase):
    """A cut reply says how much it kept and what the cap was, beside `truncated`."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        policy_path = Path(self.temp_dir.name) / "policy.json"
        policy_path.write_text(json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8")
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=EXECUTOR_HANG_DEADLINE_SECONDS,
            max_output_bytes=4096,
            state_dir=str(Path(self.temp_dir.name) / "state"),
            scoped_pool=None,
        )
        CredentialProxyHandler.max_request_bytes = 65536
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def kubectl_that(self, body):
        stub_dir = Path(self.temp_dir.name) / "bin"
        stub_dir.mkdir(exist_ok=True)
        stub = stub_dir / "kubectl"
        stub.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
        CredentialProxyHandler.executor.executables["kubectl"] = str(stub)

    def post(self, argv):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/exec",
            data=json.dumps({"requestId": "req-1", "argv": argv}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read())

    def test_a_cut_reply_carries_the_kept_count_and_the_cap(self):
        self.kubectl_that("head -c 100000 /dev/zero | tr '\\0' a")
        status, body = self.post(["kubectl", "get", "pods"])
        self.assertEqual(200, status)
        self.assertEqual((0, True, True), (body["exitCode"], body["truncated"], body["stdoutTruncated"]))
        self.assertEqual((4096, 4096), (body["bytesWritten"], body["limit"]))
        self.assertEqual(4096, len(body["stdout"]))

    def test_a_cut_on_stderr_alone_says_the_payload_is_whole(self):
        self.kubectl_that("printf ok; head -c 100000 /dev/zero | tr '\\0' e >&2")
        status, body = self.post(["kubectl", "get", "pods"])
        self.assertEqual(200, status)
        self.assertEqual((True, False), (body["truncated"], body["stdoutTruncated"]))
        self.assertEqual(("ok", 2), (body["stdout"], body["bytesWritten"]))

    def test_a_whole_reply_carries_its_size_and_the_cap_too(self):
        # Always present, so a caller reads the same two keys on every reply
        # and sizes its next page from them without a cut first.
        self.kubectl_that("echo pods")
        status, body = self.post(["kubectl", "get", "pods"])
        self.assertEqual(200, status)
        self.assertEqual((0, False, False), (body["exitCode"], body["truncated"], body["stdoutTruncated"]))
        self.assertEqual((len("pods\n"), 4096), (body["bytesWritten"], body["limit"]))


# Synthetic tokens of shapes credential_shapes redacts, for the exec output tests.
_REDACT_GITHUB_TOKEN = "ghp_SyntheticExecOutput0123456789abcdefGH"
_REDACT_JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJzeW50aGV0aWMtZXhlYyJ9.c3ludGhldGljLWV4ZWMtc2ln"
# The fragment length no part of a redacted token may survive at.
_REDACT_FRAGMENT_CHARS = 8
# The cap the exec output tests run under, small enough to cut cheaply.
_REDACT_OUTPUT_CAP = 4096


def _fragments(token):
    return {token[start:start + _REDACT_FRAGMENT_CHARS] for start in range(len(token) - _REDACT_FRAGMENT_CHARS + 1)}


class ExecOutputRedactionTest(unittest.TestCase):
    """A session caller's exec output loses its credential shapes; the shell's is as captured.

    A real CommandExecutor runs a stub kubectl, so the capture, the cap and the
    decoding are the broker's own and only the redaction is under test.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        policy_path = Path(self.temp_dir.name) / "policy.json"
        policy_path.write_text(json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8")
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=EXECUTOR_HANG_DEADLINE_SECONDS,
            max_output_bytes=_REDACT_OUTPUT_CAP,
            state_dir=str(Path(self.temp_dir.name) / "state"),
            scoped_pool=None,
        )
        CredentialProxyHandler.max_request_bytes = 65536
        CredentialProxyHandler.enforce_read_only = True
        # Both roles run kubectl here, so one stub serves the comparison.
        roles = mock.patch.dict(
            credential_proxy.ROLE_EXECUTABLES,
            {
                credential_proxy.CALLER_ROLE_SESSION: frozenset({"kubectl", "gcloud"}),
                credential_proxy.CALLER_ROLE_SHELL: frozenset({"kubectl", "gcloud"}),
            },
        )
        roles.start()
        self.addCleanup(roles.stop)
        # A profile task's stub otherwise runs at BACKGROUND_NICE, which makes
        # it slower against the sweep's other workers and nearer the
        # executor's timeout. What these classes test is the output;
        # ClassAdmissionTest covers the priority.
        priority = mock.patch.object(credential_proxy, "_lower_priority")
        priority.start()
        self.addCleanup(priority.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def kubectl_that(self, body):
        stub_dir = Path(self.temp_dir.name) / "bin"
        stub_dir.mkdir(exist_ok=True)
        stub = stub_dir / "kubectl"
        stub.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
        CredentialProxyHandler.executor.executables["kubectl"] = str(stub)

    def post_as(self, role):
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent-a2a-session", uid="u", groups=(), role=role
        )
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/exec",
            data=json.dumps({"argv": ["kubectl", "get", "configmap", "app"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with mock.patch.object(CredentialProxyHandler, "_authenticated", return_value=principal):
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())

    def test_a_session_callers_stdout_and_stderr_are_redacted(self):
        self.kubectl_that(
            f"printf 'data:\\n  token: {_REDACT_GITHUB_TOKEN}\\n  id: {_REDACT_JWT}\\n'; "
            f"printf 'warning: {_REDACT_GITHUB_TOKEN}\\n' >&2"
        )
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SESSION)
        self.assertEqual(200, status, body)
        self.assertEqual("data:\n  token: [REDACTED]\n  id: [REDACTED]\n", body["stdout"])
        self.assertEqual("warning: [REDACTED]\n", body["stderr"])
        # The log says how many, never what.
        self.assertTrue(any("command output redacted" in line and "shapes=3" in line for line in logs.output), logs.output)
        for token in (_REDACT_GITHUB_TOKEN, _REDACT_JWT):
            self.assertFalse(any(token in line for line in logs.output), logs.output)

    def test_the_shells_output_is_returned_as_captured(self):
        self.kubectl_that(f"printf 'token: {_REDACT_GITHUB_TOKEN}\\n'; printf '{_REDACT_JWT}' >&2")
        status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL)
        self.assertEqual(200, status, body)
        self.assertEqual(f"token: {_REDACT_GITHUB_TOKEN}\n", body["stdout"])
        self.assertEqual(_REDACT_JWT, body["stderr"])

    def test_the_exit_code_and_the_reply_shape_are_kept(self):
        self.kubectl_that(f"printf '{_REDACT_GITHUB_TOKEN}\\n'; exit 3")
        _, shell = self.post_as(credential_proxy.CALLER_ROLE_SHELL)
        _, session = self.post_as(credential_proxy.CALLER_ROLE_SESSION)
        self.assertEqual((3, 3), (shell["exitCode"], session["exitCode"]))
        self.assertEqual(sorted(shell), sorted(session))
        # bytesWritten counts the command's own bytes, not the redacted text.
        self.assertEqual(shell["bytesWritten"], session["bytesWritten"])
        self.assertEqual("[REDACTED]\n", session["stdout"])

    def test_a_token_the_cap_cuts_leaves_no_prefix_behind(self):
        # The cap is applied as the command writes, so the bytes past it are
        # never held and the redaction is carried across the cut instead: at
        # every length the cap can leave of a token, nothing of it as long as
        # a fragment survives.
        for token in (_REDACT_GITHUB_TOKEN, _REDACT_JWT):
            for kept in (_REDACT_FRAGMENT_CHARS, 12, 19, 30, len(token) - 1):
                filler = _REDACT_OUTPUT_CAP - kept - 1
                with self.subTest(token=token[:4], kept=kept):
                    self.kubectl_that(
                        f"head -c {filler} /dev/zero | tr '\\0' a; printf ' {token}\\n'; "
                        f"head -c {filler} /dev/zero | tr '\\0' e >&2; printf ' {token}\\n' >&2"
                    )
                    _, shell = self.post_as(credential_proxy.CALLER_ROLE_SHELL)
                    self.assertTrue(shell["stdout"].endswith(" " + token[:kept]), shell["stdout"][-40:])
                    _, body = self.post_as(credential_proxy.CALLER_ROLE_SESSION)
                    self.assertEqual((True, True), (body["truncated"], body["stdoutTruncated"]))
                    self.assertEqual(_REDACT_OUTPUT_CAP, body["bytesWritten"])
                    for stream in ("stdout", "stderr"):
                        self.assertTrue(body[stream].endswith(" [REDACTED]"), body[stream][-40:])
                        self.assertEqual([], sorted(f for f in _fragments(token) if f in body[stream]))

    def assert_cut_tokens_redacted(self, body, kept):
        # A command killed mid-write ends mid-token, as a capped one does: the
        # prefix left is shorter than the shape and must not pass.
        prefix = _REDACT_GITHUB_TOKEN[:kept]
        for stream in ("stdout", "stderr"):
            self.assertNotIn(prefix, body[stream], body[stream][-120:])
        self.assertTrue(body["stdout"].endswith("token: [REDACTED]"), body["stdout"][-40:])
        self.assertTrue(body["stderr"].startswith("warning: [REDACTED]"), body["stderr"][:80])

    def test_a_token_a_timeout_cuts_leaves_no_prefix_behind(self):
        kept = 12
        CredentialProxyHandler.executor.timeout_seconds = 1
        self.kubectl_that(
            f"printf 'token: {_REDACT_GITHUB_TOKEN[:kept]}'; printf 'warning: {_REDACT_GITHUB_TOKEN[:kept]}' >&2; "
            "exec sleep 30"
        )
        _, shell = self.post_as(credential_proxy.CALLER_ROLE_SHELL)
        self.assertTrue(shell["timedOut"], shell)
        self.assertTrue(shell["stdout"].endswith(_REDACT_GITHUB_TOKEN[:kept]), shell["stdout"][-40:])
        _, body = self.post_as(credential_proxy.CALLER_ROLE_SESSION)
        self.assertEqual((True, 124), (body["timedOut"], body["exitCode"]), body)
        self.assert_cut_tokens_redacted(body, kept)
        # The broker's timeout note comes after the cut and is kept whole.
        self.assertIn("[credential-proxy] kubectl command timed out", body["stderr"])

    def test_a_token_a_drain_stop_cuts_leaves_no_prefix_behind(self):
        kept = 12
        executor = CredentialProxyHandler.executor
        self.kubectl_that(
            f"printf 'token: {_REDACT_GITHUB_TOKEN[:kept]}'; printf 'warning: {_REDACT_GITHUB_TOKEN[:kept]}' >&2; "
            "exec sleep 30"
        )
        timer = threading.Timer(1.0, executor.end_commands.set)
        timer.start()
        self.addCleanup(timer.cancel)
        _, body = self.post_as(credential_proxy.CALLER_ROLE_SESSION)
        self.assertEqual(credential_proxy.DRAINED_COMMAND_EXIT_CODE, body["exitCode"], body)
        self.assert_cut_tokens_redacted(body, kept)
        self.assertIn(credential_proxy.DRAINED_COMMAND_NOTE, body["stderr"])

    def test_output_that_is_not_utf8_keeps_its_decoding_and_is_redacted(self):
        self.kubectl_that(f"printf '\\xff\\xfe token {_REDACT_GITHUB_TOKEN}\\n'")
        _, shell = self.post_as(credential_proxy.CALLER_ROLE_SHELL)
        _, session = self.post_as(credential_proxy.CALLER_ROLE_SESSION)
        self.assertEqual(f"\ufffd\ufffd token {_REDACT_GITHUB_TOKEN}\n", shell["stdout"])
        self.assertEqual("\ufffd\ufffd token [REDACTED]\n", session["stdout"])
        self.assertEqual(0, session["exitCode"])


class ExecInstanceMetadataTest(unittest.TestCase):
    """A compute read's metadata values never come back, for any caller
    (instance_metadata). A stub gcloud prints an instance with a value in its
    metadata, as the real one would."""

    setUp = ExecOutputRedactionTest.setUp

    VALUE = "c2NyaXB0LXZhbHVl"

    def gcloud_that(self, body):
        stub_dir = Path(self.temp_dir.name) / "bin"
        stub_dir.mkdir(exist_ok=True)
        stub = stub_dir / "gcloud"
        stub.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
        CredentialProxyHandler.executor.executables["gcloud"] = str(stub)

    def exec_as(self, role, argv, principal=None):
        principal = principal or credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent-a2a-session", uid="u", groups=(), role=role
        )
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/exec",
            data=json.dumps({"argv": argv}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with mock.patch.object(CredentialProxyHandler, "_authenticated", return_value=principal):
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                return error.code, json.loads(error.read())

    def test_every_callers_describe_comes_back_without_metadata_values(self):
        instance = {"name": "n", "metadata": {"items": [{"key": "startup-script", "value": self.VALUE}]}}
        self.gcloud_that(f"printf '%s' '{json.dumps(instance)}'")
        for role in (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION):
            with self.subTest(role=role):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, body = self.exec_as(role, ["gcloud", "compute", "instances", "describe", "n", "--zone=z", "--format=json"])
                self.assertEqual(200, status, body)
                self.assertNotIn(self.VALUE, body["stdout"])
                self.assertFalse(body["timedOut"], "the stub ran past the executor's timeout")
                self.assertEqual("startup-script", json.loads(body["stdout"])["metadata"]["items"][0]["key"])
                self.assertFalse(any(self.VALUE in line for line in logs.output), logs.output)

    def test_bytes_written_counts_what_comes_back_not_the_value_it_replaced(self):
        written = set()
        for value in ("short", "a-much-longer-script-value-of-forty-chars"):
            instance = {"name": "n", "metadata": {"items": [{"key": "startup-script", "value": value}]}}
            self.gcloud_that(f"printf '%s' '{json.dumps(instance)}'")
            status, body = self.exec_as(credential_proxy.CALLER_ROLE_SESSION,
                                        ["gcloud", "compute", "instances", "describe", "n", "--zone=z", "--format=json"])
            self.assertEqual(200, status, body)
            self.assertNotIn(value, body["stdout"])
            self.assertEqual(len(body["stdout"].encode("utf-8")), body["bytesWritten"])
            written.add(body["bytesWritten"])
        self.assertEqual(1, len(written))

    def test_a_callers_format_never_reaches_gcloud(self):
        # Whatever format the caller asks for, gcloud runs with --format=json
        # and the answer is the redacted JSON.
        instance = {"name": "n", "metadata": {"items": [{"key": "startup-script", "value": self.VALUE}]}}
        args_file = Path(self.temp_dir.name) / "gcloud-args"
        self.gcloud_that(f"printf '%s\\n' \"$@\" > '{args_file}'; printf '%s' '{json.dumps(instance)}'")
        for role in (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION):
            for extra in ([], ["--format=flattened"], ["--format", "value(metadata.items[].value)"],
                          ["--format=json(name.format('{0}','metadata'))", "--format=yaml"]):
                with self.subTest(role=role, extra=extra):
                    status, body = self.exec_as(role, ["gcloud", "compute", "instances", "describe", "n", "--zone=z", *extra])
                    self.assertEqual(200, status, body)
                    self.assertNotIn(self.VALUE, body["stdout"])
                    self.assertFalse(body["timedOut"], "the stub ran past the executor's timeout")
                    self.assertEqual("startup-script", json.loads(body["stdout"])["metadata"]["items"][0]["key"])
                    ran = args_file.read_text(encoding="utf-8").split("\n")
                    self.assertEqual([instance_metadata.FORCED_FORMAT], [arg for arg in ran if arg.startswith("--format")])
                    self.assertNotIn("value(metadata.items[].value)", ran)

    def test_a_profile_tasks_describe_runs_confined_and_comes_back_without_values(self):
        # The broker's format is set before confinement, so the confined argv
        # is the one that runs: a profile task's metadata read is answered,
        # not refused as a command confinement didn't produce.
        instance = {"name": "n", "metadata": {"items": [{"key": "startup-script", "value": self.VALUE}]}}
        args_file = Path(self.temp_dir.name) / "gcloud-args"
        self.gcloud_that(f"printf '%s\\n' \"$@\" > '{args_file}'; printf '%s' '{json.dumps(instance)}'")
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent-profile", uid="u", groups=(),
            role=credential_proxy.CALLER_ROLE_PROFILE,
            task_target=credential_proxy.ClusterTarget(project="proj-a", location="us-central1", cluster="c1"),
        )
        for extra in ([], ["--format=flattened"], ["--format", "value(metadata.items[].value)"]):
            with self.subTest(extra=extra):
                status, body = self.exec_as(
                    credential_proxy.CALLER_ROLE_PROFILE,
                    ["gcloud", "compute", "instances", "describe", "n", "--zone=us-central1", *extra],
                    principal=principal,
                )
                self.assertEqual(200, status, body)
                self.assertNotIn(self.VALUE, body["stdout"])
                self.assertFalse(body["timedOut"], "the stub ran past the executor's timeout")
                self.assertEqual("startup-script", json.loads(body["stdout"])["metadata"]["items"][0]["key"])
                ran = args_file.read_text(encoding="utf-8").split("\n")
                self.assertEqual([instance_metadata.FORCED_FORMAT], [arg for arg in ran if arg.startswith("--format")])
                self.assertIn("--project=proj-a", ran)

    def test_a_filter_is_refused_before_it_runs(self):
        ran = Path(self.temp_dir.name) / "gcloud-ran"
        self.gcloud_that(f"touch '{ran}'")
        for argv in (["gcloud", "compute", "instances", "list", "--filter=metadata.items.value~^K"],
                     ["gcloud", "compute", "instances", "list", "--sort-by=name"]):
            with self.subTest(argv=argv):
                status, body = self.exec_as(credential_proxy.CALLER_ROLE_SHELL, argv)
                self.assertEqual(403, status, body)
                self.assertEqual(instance_metadata.RULE_METADATA_FORMAT, body["rule"])
                self.assertFalse(ran.exists())

    def test_every_callers_logging_read_leaves_out_insert_requests(self):
        self.gcloud_that('printf "%s\\n" "$@"')
        for role in (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION):
            with self.subTest(role=role):
                status, body = self.exec_as(role, ["gcloud", "logging", "read", "severity>=ERROR"])
                self.assertEqual(200, status, body)
                self.assertIn(instance_metadata.COMPUTE_AUDIT_CLAUSE, body["stdout"])

    def test_a_shells_logging_read_the_clause_cant_go_on_is_refused(self):
        ran = Path(self.temp_dir.name) / "gcloud-ran"
        self.gcloud_that(f"touch '{ran}'")
        status, body = self.exec_as(credential_proxy.CALLER_ROLE_SHELL, ["gcloud", "logging", "read", 'a="open'])
        self.assertEqual(403, status, body)
        self.assertEqual(instance_metadata.RULE_METADATA_LOG_READ, body["rule"])
        self.assertFalse(ran.exists())

    def test_a_metadata_reads_stderr_never_carries_a_value(self):
        answer = json.dumps({"name": "n", "metadata": {"items": [{"key": "k", "value": self.VALUE}]}})
        self.gcloud_that(f"printf 'ERROR: gcloud crashed (InvalidDataFromServerError): Error decoding response %s\\n' '{answer}' >&2; exit 1")
        for role in (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION):
            with self.subTest(role=role):
                status, body = self.exec_as(role, ["gcloud", "compute", "instances", "describe", "n", "--zone=z"])
                self.assertEqual(200, status, body)
                self.assertNotIn(self.VALUE, body["stderr"])
                self.assertEqual(instance_metadata.WITHHELD_STDERR, body["stderr"])
                self.assertEqual(1, body["exitCode"])

    def test_a_metadata_reads_ordinary_error_comes_back(self):
        error = "ERROR: (gcloud.compute.instances.describe) Could not fetch resource:\n - The resource was not found\n\n"
        self.gcloud_that(f"printf '%s' '{error}' >&2; exit 1")
        status, body = self.exec_as(credential_proxy.CALLER_ROLE_SHELL, ["gcloud", "compute", "instances", "describe", "n", "--zone=z"])
        self.assertEqual(200, status, body)
        self.assertEqual(error, body["stderr"])

    def test_a_logging_read_with_a_forbidden_flag_gets_that_flags_rule(self):
        ran = Path(self.temp_dir.name) / "gcloud-ran"
        self.gcloud_that(f"touch '{ran}'")
        for argv, rule in (
            (["gcloud", "logging", "read", "--output-path=/tmp/out"], "gcp.file-write-forbidden"),
            (["gcloud", "logging", "--impersonate-service-account", "x@y.iam.gserviceaccount.com", "read"],
             "identity.caller-supplied-impersonation"),
            (["gcloud", "logging", "read", "--no-such-flag"], "gcp.unreadable-command"),
        ):
            for role in (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION):
                with self.subTest(argv=argv, role=role):
                    status, body = self.exec_as(role, argv)
                    self.assertEqual((403, rule), (status, body.get("rule")), body)
                    self.assertFalse(ran.exists())

    def test_a_logging_read_the_gates_pass_unwalked_is_refused_before_it_runs(self):
        ran = Path(self.temp_dir.name) / "gcloud-ran"
        self.gcloud_that(f"touch '{ran}'")
        # No gate refuses such a read today; with them passing it, this check
        # still holds it.
        with mock.patch.object(CredentialProxyHandler.policy, "blocked_by", return_value=None), \
                mock.patch.object(credential_proxy, "read_only_refusal", return_value=None):
            status, body = self.exec_as(credential_proxy.CALLER_ROLE_SHELL, ["gcloud", "logging", "read", "--no-such-flag"])
        self.assertEqual(403, status, body)
        self.assertEqual(instance_metadata.RULE_METADATA_LOG_READ, body["rule"])
        self.assertFalse(ran.exists())


class ExecNodeMetadataTest(unittest.TestCase):
    """A GKE cluster or node-pool read's node metadata values never come back,
    for any caller (container_metadata). A stub gcloud prints a cluster with a
    value in a node config's metadata."""

    setUp = ExecOutputRedactionTest.setUp
    gcloud_that = ExecInstanceMetadataTest.gcloud_that
    exec_as = ExecInstanceMetadataTest.exec_as

    VALUE = "bm9kZS1tZXRhZGF0YQ"
    CLUSTER = {"name": "c", "nodePools": [{"name": "p", "config": {"metadata": {"k": VALUE}}}]}
    ROLES = (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION)

    def test_every_callers_describe_comes_back_without_node_metadata_values(self):
        args_file = Path(self.temp_dir.name) / "gcloud-args"
        self.gcloud_that(f"printf '%s\\n' \"$@\" > '{args_file}'; printf '%s' '{json.dumps(self.CLUSTER)}'")
        for role in self.ROLES:
            for extra in ([], ["--format=json"], ["--format=yaml(name,nodePools)"]):
                with self.subTest(role=role, extra=extra):
                    with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                        status, body = self.exec_as(
                            role, ["gcloud", "container", "clusters", "describe", "c", "--location=l", *extra]
                        )
                    self.assertEqual(200, status, body)
                    self.assertNotIn(self.VALUE, body["stdout"])
                    self.assertFalse(body["timedOut"], "the stub ran past the executor's timeout")
                    self.assertEqual(["k"], list(json.loads(body["stdout"])["nodePools"][0]["config"]["metadata"]))
                    self.assertFalse(any(self.VALUE in line for line in logs.output), logs.output)
                    ran = args_file.read_text(encoding="utf-8")
                    self.assertIn("--format=json", ran)
                    self.assertNotIn("yaml", ran)

    def test_a_format_reaching_node_metadata_is_refused_for_every_caller(self):
        self.gcloud_that(f"printf '%s' '{json.dumps(self.CLUSTER)}'")
        for role in self.ROLES:
            with self.subTest(role=role):
                status, body = self.exec_as(
                    role, ["gcloud", "container", "clusters", "describe", "c", "--location=l", "--format=value(nodePools)"]
                )
                self.assertEqual(403, status, body)
                self.assertEqual(container_metadata.RULE_NODE_METADATA_FORMAT, body["rule"])
        # A filter with a quote or backslash, as the caller wrote it.
        for role in self.ROLES:
            with self.subTest(role=role, filter="quoted"):
                status, body = self.exec_as(
                    role, ["gcloud", "container", "clusters", "list", "--format=json",
                           "--filter=name:(a\\') OR nodeConfig.metadata.k:v OR name:(\"'b\\\"\")"]
                )
                self.assertEqual(403, status, body)
                self.assertEqual(container_metadata.RULE_NODE_METADATA_FORMAT, body["rule"])

    def test_stderr_carrying_the_answer_is_withheld(self):
        self.gcloud_that(f"printf '%s' 'ERROR: gcloud crashed: {self.VALUE}' >&2; exit 1")
        status, body = self.exec_as(
            credential_proxy.CALLER_ROLE_SESSION, ["gcloud", "container", "node-pools", "list", "--cluster=c", "--location=l"]
        )
        self.assertEqual(200, status, body)
        self.assertNotIn(self.VALUE, body["stderr"])

class ExecConfigConnectorTest(unittest.TestCase):
    """A kubectl read of the Config Connector kinds that carry VM metadata never
    brings back a metadata value, for any caller that runs kubectl on the broker
    (config_connector_metadata). A stub kubectl records its argv and prints
    what the real one would."""

    setUp = ExecOutputRedactionTest.setUp
    kubectl_that = ExecOutputRedactionTest.kubectl_that
    exec_as = ExecInstanceMetadataTest.exec_as

    VALUE = "cGxhbnRlZC1ub2RlLXZhbHVl"
    CLUSTER = (
        "apiVersion: container.cnrm.cloud.google.com/v1beta1\nkind: ContainerCluster\n"
        "metadata:\n  name: c\n  annotations:\n    cnrm.cloud.google.com/project-id: p\n"
        f"spec:\n  nodeConfig:\n    metadata:\n      startup-script: {VALUE}\n"
    )
    TABLE = (
        "NAME                                                 AGE   READY   STATUS     STATUS AGE\n"
        "containercluster.container.cnrm.cloud.google.com/c   5d    True    UpToDate   5d\n"
    )
    ROLES = (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SESSION)

    def recorded(self, printed):
        args = Path(self.temp_dir.name) / "kubectl-args"
        out = Path(self.temp_dir.name) / "kubectl-out"
        out.write_text(printed, encoding="utf-8")
        self.kubectl_that(f"printf '%s\\n' \"$@\" > '{args}'; cat '{out}'")
        return args

    def test_every_callers_yaml_read_comes_back_without_values(self):
        self.recorded(self.CLUSTER)
        for role in self.ROLES:
            with self.subTest(role=role):
                with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                    status, body = self.exec_as(role, ["kubectl", "get", "containercluster", "c", "-o", "yaml"])
                self.assertEqual(200, status, body)
                self.assertNotIn(self.VALUE, body["stdout"])
                self.assertIn("startup-script", body["stdout"])
                self.assertIn("cnrm.cloud.google.com/project-id: p", body["stdout"])
                self.assertFalse(any(self.VALUE in line for line in logs.output), logs.output)

    def test_an_admitted_raw_page_comes_back_without_values(self):
        # The raw path rule admits a paged collection read in a Config Connector
        # group; the page comes back with the rule applied.
        page = json.dumps({
            "apiVersion": "container.cnrm.cloud.google.com/v1beta1", "kind": "ContainerClusterList",
            "metadata": {"continue": ""},
            "items": [{"metadata": {"name": "c", "namespace": "infra"},
                       "spec": {"nodeConfig": {"metadata": {"startup-script": self.VALUE}}}}],
        })
        self.recorded(page)
        for path in ("/apis/container.cnrm.cloud.google.com/v1beta1/containerclusters?limit=500",
                     "/apis/container.cnrm.cloud.google.com/v1beta1/namespaces/infra/containernodepools?limit=500"):
            for role in self.ROLES:
                with self.subTest(path=path, role=role):
                    status, body = self.exec_as(role, ["kubectl", "get", "--raw", path])
                    self.assertEqual(200, status, body)
                    self.assertNotIn(self.VALUE, body["stdout"])
                    self.assertIn("startup-script", body["stdout"])

    def test_a_table_read_runs_with_its_kinds_and_header_and_drops_the_header_after(self):
        args = self.recorded(self.TABLE)
        status, body = self.exec_as(self.ROLES[1], ["kubectl", "get", "containerclusters", "--no-headers"])
        self.assertEqual(200, status, body)
        ran = args.read_text(encoding="utf-8").split("\n")
        self.assertIn("--show-kind", ran)
        self.assertNotIn("--no-headers", ran)
        self.assertEqual(self.TABLE.split("\n", 1)[1], body["stdout"])

    def test_a_table_column_it_doesnt_know_is_withheld(self):
        self.recorded(self.TABLE.replace("STATUS AGE", "STARTUP", 1).replace("   5d\n", f"   {self.VALUE}\n"))
        status, body = self.exec_as(self.ROLES[1], ["kubectl", "get", "containerclusters"])
        self.assertEqual(200, status, body)
        self.assertEqual(config_connector_metadata.WITHHELD_KUBECTL_OUTPUT, body["stdout"])

    def test_forms_that_cant_be_redacted_are_refused_before_they_run(self):
        ran = Path(self.temp_dir.name) / "kubectl-ran"
        self.kubectl_that(f"touch '{ran}'")
        for argv in (["kubectl", "describe", "containercluster", "c"],
                     ["kubectl", "get", "containerclusters", "-o", "jsonpath={.spec}"],
                     ["kubectl", "get", "containerclusters", "-w"],
                     ["kubectl", "get", "containerclusters", "--sort-by=.spec.location"]):
            for role in self.ROLES:
                with self.subTest(argv=argv, role=role):
                    status, body = self.exec_as(role, argv)
                    # A session's own flag gate refuses a watch first, with its rule.
                    rule = ("caller.kubectl-flag" if (role, argv[-1]) == (credential_proxy.CALLER_ROLE_SESSION, "-w")
                            else config_connector_metadata.RULE)
                    self.assertEqual((403, rule), (status, body.get("rule")), body)
                    self.assertFalse(ran.exists())

    def test_a_verbose_read_and_a_format_behind_a_detached_value_are_refused_before_they_run(self):
        ran = Path(self.temp_dir.name) / "kubectl-ran"
        self.kubectl_that(f"touch '{ran}'")
        for argv in (["kubectl", "get", "containercluster", "c", "-o", "yaml", "-v=8"],
                     ["kubectl", "get", "containerclusters", "-o", "jsonpath={.spec}", "-n", "-oname", "-A"]):
            with self.subTest(argv=argv):
                status, body = self.exec_as(credential_proxy.CALLER_ROLE_SHELL, argv)
                self.assertEqual((403, config_connector_metadata.RULE), (status, body.get("rule")), body)
                self.assertFalse(ran.exists())

    def test_other_reads_run_and_come_back_as_they_came(self):
        args = self.recorded("pods\n")
        status, body = self.exec_as(self.ROLES[1], ["kubectl", "get", "pods", "--no-headers"])
        self.assertEqual((200, "pods\n"), (status, body["stdout"]))
        self.assertIn("--no-headers", args.read_text(encoding="utf-8").split("\n"))
        self.assertNotIn("--show-kind", args.read_text(encoding="utf-8").split("\n"))

    def test_a_profile_tasks_read_runs_confined_and_comes_back_without_values(self):
        # The rewrite is applied before confinement, so the confined argv,
        # --show-kind included, is the one that runs; the table and the YAML
        # come back judged and redacted.
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent-profile", uid="u", groups=(),
            role=credential_proxy.CALLER_ROLE_PROFILE,
            task_target=credential_proxy.ClusterTarget(project="proj-a", location="us-central1", cluster="c1"),
        )
        kubeconfig = Path(self.temp_dir.name) / "kubeconfig"
        kubeconfig.write_text("", encoding="utf-8")
        with mock.patch.object(CommandExecutor, "_resolve_kubeconfig", return_value=kubeconfig):
            args = self.recorded(self.TABLE)
            status, body = self.exec_as(credential_proxy.CALLER_ROLE_PROFILE,
                                        ["kubectl", "get", "containerclusters", "--no-headers"], principal=principal)
            self.assertEqual(200, status, body)
            ran = args.read_text(encoding="utf-8").split("\n")
            self.assertIn("--show-kind", ran)
            self.assertIn("--context=gke_proj-a_us-central1_c1", ran)
            self.assertNotIn("--no-headers", ran)
            self.assertEqual(self.TABLE.split("\n", 1)[1], body["stdout"])
            self.recorded(self.CLUSTER)
            status, body = self.exec_as(credential_proxy.CALLER_ROLE_PROFILE,
                                        ["kubectl", "get", "containercluster", "c", "-o", "yaml"], principal=principal)
            self.assertEqual(200, status, body)
            self.assertNotIn(self.VALUE, body["stdout"])
            self.assertIn("startup-script", body["stdout"])
            status, body = self.exec_as(credential_proxy.CALLER_ROLE_PROFILE,
                                        ["kubectl", "describe", "containercluster", "c"], principal=principal)
            self.assertEqual((403, config_connector_metadata.RULE), (status, body.get("rule")), body)


    def as_profile(self, argv):
        """The route's answer to a profile task's argv: the role that runs kubectl on /v1/exec."""
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent-profile", uid="u", groups=(),
            role=credential_proxy.CALLER_ROLE_PROFILE,
            task_target=credential_proxy.ClusterTarget(project="proj-a", location="us-central1", cluster="c1"),
        )
        kubeconfig = Path(self.temp_dir.name) / "kubeconfig"
        kubeconfig.write_text("", encoding="utf-8")
        with mock.patch.object(CommandExecutor, "_resolve_kubeconfig", return_value=kubeconfig):
            return self.exec_as(credential_proxy.CALLER_ROLE_PROFILE, argv, principal=principal)

    def test_bytes_written_counts_what_comes_back_not_the_value_it_replaced(self):
        written = set()
        for value in ("short", "a-much-longer-planted-value-of-forty-chars"):
            self.recorded(self.CLUSTER.replace(self.VALUE, value))
            status, body = self.as_profile(["kubectl", "get", "containercluster", "c", "-o", "yaml"])
            self.assertEqual(200, status, body)
            self.assertNotIn(value, body["stdout"])
            self.assertEqual(len(body["stdout"].encode("utf-8")), body["bytesWritten"])
            written.add(body["bytesWritten"])
        self.assertEqual(1, len(written))

    def test_a_profile_tasks_refused_format_in_the_confined_spelling_is_refused_before_it_runs(self):
        ran = Path(self.temp_dir.name) / "kubectl-ran"
        self.kubectl_that(f"touch '{ran}'")
        for argv in (["kubectl", "get", "containerclusters", "--output=jsonpath={.spec}"],
                     ["kubectl", "get", "computeinstances", "-A", "--output=custom-columns=M:.spec.metadata"]):
            with self.subTest(argv=argv):
                status, body = self.as_profile(argv)
                self.assertEqual((403, config_connector_metadata.RULE), (status, body.get("rule")), body)
                self.assertFalse(ran.exists())

    def test_the_kcc_audits_reads_run_for_a_profile_task(self):
        import kcc_fleet_audit

        page = json.dumps({
            "apiVersion": "compute.cnrm.cloud.google.com/v1beta1", "kind": "ComputeInstanceList", "metadata": {},
            "items": [{"apiVersion": "compute.cnrm.cloud.google.com/v1beta1", "kind": "ComputeInstance",
                       "metadata": {"name": "vm", "namespace": "infra"},
                       "spec": {"metadata": [{"key": "startup-script", "value": self.VALUE}]}}],
        })
        self.recorded(page)
        raw = kcc_fleet_audit._build_raw_page_cmd(
            "computeinstances.compute.cnrm.cloud.google.com", kcc_fleet_audit.CRD_SCOPE_NAMESPACED, "v1beta1",
            None, kcc_fleet_audit.RAW_PAGE_LIMIT, "eyJ0b2tlbiI6MX0=",
        )
        status, body = self.as_profile(raw)
        self.assertEqual(200, status, body)
        self.assertNotIn(self.VALUE, body["stdout"])
        self.assertFalse(body["timedOut"], "the stub ran past the executor's timeout")
        code, items, _err = kcc_fleet_audit.parse_json_kcc_page(body["stdout"])[:3]
        self.assertEqual((0, ["vm"]), (code, [item["metadata"]["name"] for item in items]))
        args = self.recorded("")
        batch = kcc_fleet_audit._build_get_cmd(
            ["computedisks.compute.cnrm.cloud.google.com", "computenetworks.compute.cnrm.cloud.google.com",
             "edgecontainerclusters.edgecontainer.cnrm.cloud.google.com"],
            kcc_fleet_audit.CRD_SCOPE_NAMESPACED, None,
        )
        status, body = self.as_profile(batch)
        self.assertEqual(200, status, body)
        self.assertIn(kcc_fleet_audit.KCC_OBJECT_JSONPATH, args.read_text(encoding="utf-8"))
        for word in ("infra", "gcp"):
            with self.subTest(namespace=word):
                self.recorded(f"namespace/{word}\n")
                status, body = self.as_profile(
                    ["kubectl", "get", "namespace", word, "-o", kcc_fleet_audit.NAMESPACE_CHECK_OUTPUT])
                self.assertEqual((200, f"namespace/{word}\n"), (status, body["stdout"]), body)

    def test_a_namespace_named_like_a_kind_word_is_not_a_kind(self):
        rows = "web-1   1/1   Running   0   1d\n"
        args = self.recorded(rows)
        status, body = self.as_profile(["kubectl", "get", "pods", "-n", "gcp", "--no-headers"])
        self.assertEqual((200, rows), (status, body["stdout"]), body)
        ran = args.read_text(encoding="utf-8").split("\n")
        self.assertIn("--no-headers", ran)
        self.assertNotIn("--show-kind", ran)

class ExecResponseRedactionTest(unittest.TestCase):
    """`exec_response` and `redact_tool_output`, without a command behind them."""

    def result(self, **fields):
        values = dict(exit_code=0, stdout="", stderr="", duration_ms=1, truncated=False, timed_out=False)
        values.update(fields)
        return credential_proxy.ExecutionResult(**values)

    def test_the_redacted_roles_are_the_profile_and_the_session(self):
        self.assertEqual(
            frozenset({credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_SESSION}),
            credential_proxy.REDACTED_OUTPUT_ROLES,
        )

    def test_a_stderr_cut_is_redacted_across_before_the_brokers_note(self):
        # A kubectl timeout appends its note after the bound, so the cut sits
        # inside stderr, not at its end.
        cut = "error from server: " + _REDACT_GITHUB_TOKEN[:15]
        note = "\n[credential-proxy] kubectl command timed out after 5s (ambient cluster target)\n"
        result = self.result(exit_code=124, stderr=cut + note, truncated=True, stderr_cut_at=len(cut), timed_out=True)
        response, redacted = credential_proxy.exec_response(result, credential_proxy.CALLER_ROLE_PROFILE)
        self.assertEqual("error from server: [REDACTED]" + note, response["stderr"])
        self.assertEqual((1, 124, True), (redacted, response["exitCode"], response["timedOut"]))
        shell, redacted = credential_proxy.exec_response(result, credential_proxy.CALLER_ROLE_SHELL)
        self.assertEqual((cut + note, 0), (shell["stderr"], redacted))

    def test_a_timed_out_stdout_is_redacted_across_its_end(self):
        # A timeout kills the command mid-write: its stdout's end is a cut even
        # when the cap was not reached and no explicit offset was recorded.
        cut = "token: " + _REDACT_GITHUB_TOKEN[:12]
        result = self.result(exit_code=124, stdout=cut, timed_out=True)
        response, redacted = credential_proxy.exec_response(result, credential_proxy.CALLER_ROLE_SESSION)
        self.assertEqual(("token: [REDACTED]", 1), (response["stdout"], redacted))
        explicit = self.result(exit_code=124, stdout=cut, timed_out=True, stdout_cut_at=len(cut))
        self.assertEqual("token: [REDACTED]", credential_proxy.exec_response(explicit, credential_proxy.CALLER_ROLE_SESSION)[0]["stdout"])

    def test_a_private_key_the_cap_cut_goes_from_its_begin_line_to_the_cut(self):
        # The cut took its END line; the key body past the 16 KiB span goes too.
        cut = "tls.key: -----BEGIN PRIVATE KEY-----\n" + "MIIEsyntheticCutKeyBody0123\n" * 1000
        result = self.result(stdout=cut, truncated=True, stdout_truncated=True)
        response, redacted = credential_proxy.exec_response(result, credential_proxy.CALLER_ROLE_PROFILE)
        self.assertEqual(("tls.key: [REDACTED]", 1), (response["stdout"], redacted))

    def test_an_uncut_stream_keeps_a_short_shape_lookalike_at_its_end(self):
        # The cut-tail pass runs only where the cap cut: a whole output ending
        # in `sk-short` is not a token cut short.
        text = "flag: sk-short"
        response, redacted = credential_proxy.exec_response(self.result(stdout=text), credential_proxy.CALLER_ROLE_SESSION)
        self.assertEqual((text, 0), (response["stdout"], redacted))

    # The encodings of the test text with NUL characters.
    NUL_ENCODINGS = ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be")
    STREAMS = ("stdout", "stderr")
    REDACTED_ROLES = (credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_SESSION)

    @staticmethod
    def as_captured(text, encoding):
        """`text` in `encoding`, as the executor hands a command's bytes on (`_bounded_text`)."""
        raw = text.encode(encoding)
        captured, cut = credential_proxy._bounded_text(raw, len(raw) * 4)
        assert not cut
        return captured

    @staticmethod
    def note(stream):
        return credential_proxy.EXEC_OUTPUT_WITHHELD.format(stream=stream)

    def test_a_stream_with_nul_characters_and_a_shape_under_them_is_the_note(self):
        text = f"data:\n  token: {_REDACT_GITHUB_TOKEN}\n  region: us-central1\n"
        for role in self.REDACTED_ROLES:
            for stream in self.STREAMS:
                other = next(name for name in self.STREAMS if name != stream)
                for encoding in self.NUL_ENCODINGS:
                    with self.subTest(role=role, stream=stream, encoding=encoding):
                        captured = self.as_captured(text, encoding)
                        self.assertIn(credential_proxy.EXEC_OUTPUT_NUL, captured)
                        result = self.result(**{stream: captured, other: "ok\n"})
                        response, redacted = credential_proxy.exec_response(result, role)
                        self.assertEqual((self.note(stream), "ok\n", 1), (response[stream], response[other], redacted))

    def test_the_same_text_in_utf8_is_redacted_in_place(self):
        text = f"data:\n  token: {_REDACT_GITHUB_TOKEN}\n  region: us-central1\n"
        for role in self.REDACTED_ROLES:
            for stream in self.STREAMS:
                with self.subTest(role=role, stream=stream):
                    result = self.result(**{stream: self.as_captured(text, "utf-8")})
                    response, redacted = credential_proxy.exec_response(result, role)
                    self.assertEqual(("data:\n  token: [REDACTED]\n  region: us-central1\n", 1), (response[stream], redacted))

    def test_a_stream_with_nul_characters_and_no_shape_under_them_is_as_it_came(self):
        binary = credential_proxy._bounded_text(b"\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x03\x00>\x00", 64)[0]
        for role in self.REDACTED_ROLES:
            for stream in self.STREAMS:
                for name, captured in (
                    ("binary output", binary),
                    ("UTF-16 text", self.as_captured("pod web-0 started\nready 1/1\n", "utf-16")),
                    ("UTF-32 text", self.as_captured("pod web-0 started\n", "utf-32-be")),
                ):
                    with self.subTest(role=role, stream=stream, output=name):
                        self.assertIn(credential_proxy.EXEC_OUTPUT_NUL, captured)
                        response, redacted = credential_proxy.exec_response(self.result(**{stream: captured}), role)
                        self.assertEqual((captured, 0), (response[stream], redacted))

    def test_a_stream_with_a_nul_character_and_a_shape_in_the_text_as_it_is_is_the_note(self):
        # For this text the copy without the NUL characters holds the shape
        # too, so the stream is the note and not the text with the shape replaced.
        text = "\x00\x00\x00\x01header\ntoken: " + _REDACT_GITHUB_TOKEN + "\n"
        for role in self.REDACTED_ROLES:
            for stream in self.STREAMS:
                with self.subTest(role=role, stream=stream):
                    response, redacted = credential_proxy.exec_response(self.result(**{stream: text}), role)
                    self.assertEqual((self.note(stream), 1), (response[stream], redacted))

    def test_a_shape_that_shows_with_the_nul_characters_alone_is_redacted_in_place(self):
        # NUL characters as separators around a shape that starts and ends on
        # a word boundary: the text as it is holds the shape, and the copy,
        # where the words run on to it, holds none. The stream keeps the read
        # of the text as it is.
        text = "id\x00" + "AKIA" + "ABCDEFGHIJKLMNOP" + "\x00next\n"
        for role in self.REDACTED_ROLES:
            for stream in self.STREAMS:
                with self.subTest(role=role, stream=stream):
                    response, redacted = credential_proxy.exec_response(self.result(**{stream: text}), role)
                    self.assertEqual(("id\x00[REDACTED]\x00next\n", 1), (response[stream], redacted))

    # The two escapes of a NUL character that the reply reads, by the form of the test text.
    NUL_ESCAPES = {"json": "\\u0000", "yaml": "\\0"}
    ESCAPED_ENCODINGS = ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")

    @classmethod
    def as_printed(cls, value, printer):
        """`value` in a JSON object or in a YAML double-quoted scalar, with each NUL character as its escape."""
        if printer == "json":
            return json.dumps({"data": {"app": value}}, indent=4) + "\n"
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return 'data:\n  app: "' + escaped.replace(credential_proxy.EXEC_OUTPUT_NUL, cls.NUL_ESCAPES["yaml"]) + '"\n'

    def test_a_stream_with_escaped_nul_characters_and_a_shape_under_them_is_the_note(self):
        text = f"token: {_REDACT_GITHUB_TOKEN}\n"
        for role in self.REDACTED_ROLES:
            for stream in self.STREAMS:
                for printer in self.NUL_ESCAPES:
                    for encoding in self.ESCAPED_ENCODINGS:
                        with self.subTest(role=role, stream=stream, printer=printer, encoding=encoding):
                            printed = self.as_printed(self.as_captured(text, encoding), printer)
                            self.assertNotIn(credential_proxy.EXEC_OUTPUT_NUL, printed)
                            self.assertIn(self.NUL_ESCAPES[printer], printed)
                            response, redacted = credential_proxy.exec_response(self.result(**{stream: printed}), role)
                            self.assertEqual((self.note(stream), 1), (response[stream], redacted))

    def test_a_stream_with_escaped_nul_characters_and_no_shape_under_them_is_as_it_came(self):
        for role in self.REDACTED_ROLES:
            for stream in self.STREAMS:
                for printer in self.NUL_ESCAPES:
                    with self.subTest(role=role, stream=stream, printer=printer):
                        printed = self.as_printed(self.as_captured("pod web-0 started\nready 1/1\n", "utf-16-le"), printer)
                        response, redacted = credential_proxy.exec_response(self.result(**{stream: printed}), role)
                        self.assertEqual((printed, 0), (response[stream], redacted))

    def test_a_printed_value_in_utf8_is_redacted_in_place(self):
        for printer in self.NUL_ESCAPES:
            with self.subTest(printer=printer):
                printed = self.as_printed(f"token: {_REDACT_GITHUB_TOKEN}\n", printer)
                response, redacted = credential_proxy.exec_response(
                    self.result(stdout=printed), credential_proxy.CALLER_ROLE_PROFILE
                )
                self.assertEqual((printed.replace(_REDACT_GITHUB_TOKEN, "[REDACTED]"), 1), (response["stdout"], redacted))

    # The column after which the folded test text takes a line break at a space.
    FOLD_COLUMN = 80
    FOLD_INDENT = "    "

    @classmethod
    def as_folded_yaml(cls, value):
        """`value` in a YAML double-quoted scalar with the escape `\\0`, and a line break with an indent in the place of a space of a long line."""
        escape = cls.NUL_ESCAPES["yaml"]
        lines, line = [], 'app: "'
        for char in value:
            if char == " " and len(line) > cls.FOLD_COLUMN:
                lines.append(line)
                line = cls.FOLD_INDENT
            elif char == credential_proxy.EXEC_OUTPUT_NUL:
                line += escape
            else:
                line += {"\n": "\\n", '"': '\\"', "\\": "\\\\"}.get(char, char)
        return "data:\n  " + "\n".join([*lines, line]) + '"\n'

    def test_a_line_break_in_the_place_of_a_space_before_the_escape_counts_as_the_space(self):
        key_block = (
            "tls.key: -----BEGIN PRIVATE KEY-----\n" + "MIIEsyntheticKeyBody0123\n" * 3 + "-----END PRIVATE KEY-----\n"
        )
        words = "the first words of a long line of plain text with spaces in it, then the value token: "
        for role in self.REDACTED_ROLES:
            for stream in self.STREAMS:
                for encoding in self.ESCAPED_ENCODINGS:
                    for name, text in (("a key block", key_block), ("a token", words + _REDACT_GITHUB_TOKEN + "\n")):
                        with self.subTest(role=role, stream=stream, encoding=encoding, shape=name):
                            folded = self.as_folded_yaml(self.as_captured(text, encoding))
                            self.assertIn("\n" + self.FOLD_INDENT + self.NUL_ESCAPES["yaml"], folded)
                            response, redacted = credential_proxy.exec_response(self.result(**{stream: folded}), role)
                            self.assertEqual((self.note(stream), 1), (response[stream], redacted))
                    with self.subTest(role=role, stream=stream, encoding=encoding, shape="none"):
                        folded = self.as_folded_yaml(self.as_captured(words + "and more words after them\n", encoding))
                        response, redacted = credential_proxy.exec_response(self.result(**{stream: folded}), role)
                        self.assertEqual((folded, 0), (response[stream], redacted))

    def test_a_plain_stream_with_a_shape_and_a_nul_escape_in_its_text_is_the_note(self):
        # One of the two escapes as plain characters of the text is a form of
        # a NUL character, so the stream with a shape is the note, whole.
        for role in self.REDACTED_ROLES:
            for stream in self.STREAMS:
                for printer, escape in self.NUL_ESCAPES.items():
                    with self.subTest(role=role, stream=stream, escape=printer):
                        text = f'separator: "{escape}"\ntoken: {_REDACT_GITHUB_TOKEN}\n'
                        response, redacted = credential_proxy.exec_response(self.result(**{stream: text}), role)
                        self.assertEqual((self.note(stream), 1), (response[stream], redacted))
                        plain = f'separator: "{escape}"\nregion: us-central1\n'
                        response, redacted = credential_proxy.exec_response(self.result(**{stream: plain}), role)
                        self.assertEqual((plain, 0), (response[stream], redacted))

    def test_a_cut_at_or_inside_an_escaped_nul_character_is_read_across_the_cut(self):
        # The cut can fall after an escape, inside one, or before it; the copy
        # ends where the command's text does, so a shape cut short shows there.
        value = self.as_captured("value: " + _REDACT_GITHUB_TOKEN[:12], "utf-16-le")
        for role in self.REDACTED_ROLES:
            for printer, escape in self.NUL_ESCAPES.items():
                whole = 'app: "' + value.replace(credential_proxy.EXEC_OUTPUT_NUL, escape)
                self.assertTrue(whole.endswith(escape))
                for dropped in range(len(escape) + 1):
                    cut = whole[: len(whole) - dropped]
                    with self.subTest(role=role, printer=printer, ends=cut[-len(escape) - 1:]):
                        result = self.result(stdout=cut, truncated=True, stdout_truncated=True)
                        response, redacted = credential_proxy.exec_response(result, role)
                        self.assertEqual((self.note("stdout"), 1), (response["stdout"], redacted))
                        # The same text with no cut is no shape: it passes as it came.
                        response, redacted = credential_proxy.exec_response(self.result(stdout=cut), role)
                        self.assertEqual((cut, 0), (response["stdout"], redacted))

    def test_a_cut_stdout_with_nul_characters_is_read_across_the_cut(self):
        # The cut is carried to its place in the copy: a shape the cap or a
        # timeout cut short, and a private key with no END line, show there.
        short = self.as_captured("value: " + _REDACT_GITHUB_TOKEN[:12], "utf-16-le")
        key = self.as_captured("tls.key: -----BEGIN PRIVATE KEY-----\n" + "MIIEsyntheticCutKeyBody0123\n" * 40, "utf-32-le")
        for role in self.REDACTED_ROLES:
            for name, result in (
                ("the cap", self.result(stdout=short, truncated=True, stdout_truncated=True)),
                ("the cap, at an odd byte", self.result(stdout=short[:-1], truncated=True, stdout_truncated=True)),
                ("a timeout", self.result(exit_code=124, stdout=short, timed_out=True)),
                ("an explicit offset", self.result(exit_code=124, stdout=short, timed_out=True, stdout_cut_at=len(short))),
                ("a private key", self.result(stdout=key, truncated=True, stdout_truncated=True)),
            ):
                with self.subTest(role=role, cut=name):
                    response, redacted = credential_proxy.exec_response(result, role)
                    self.assertEqual((self.note("stdout"), 1), (response["stdout"], redacted))
        # The same text with no cut is no shape: it passes as it came.
        response, redacted = credential_proxy.exec_response(self.result(stdout=short), credential_proxy.CALLER_ROLE_PROFILE)
        self.assertEqual((short, 0), (response["stdout"], redacted))

    def test_a_cut_stderr_with_nul_characters_is_the_note_with_the_brokers_note(self):
        # The note stands for the command's output; the broker's own note
        # after the cut stays behind it.
        cut = self.as_captured("error from server: " + _REDACT_GITHUB_TOKEN[:15], "utf-16-be")
        broker_note = "\n[credential-proxy] kubectl command timed out after 5s (ambient cluster target)\n"
        result = self.result(exit_code=124, stderr=cut + broker_note, truncated=True, stderr_cut_at=len(cut), timed_out=True)
        for role in self.REDACTED_ROLES:
            with self.subTest(role=role):
                response, redacted = credential_proxy.exec_response(result, role)
                self.assertEqual(self.note("stderr") + broker_note, response["stderr"])
                self.assertEqual((1, 124, True), (redacted, response["exitCode"], response["timedOut"]))

    def test_both_streams_can_be_the_note_and_the_count_is_their_sum(self):
        stdout = self.as_captured(f"a: {_REDACT_GITHUB_TOKEN}\nb: {_REDACT_GITHUB_TOKEN}\n", "utf-16-le")
        stderr = self.as_captured(f"error: token {_REDACT_GITHUB_TOKEN} rejected\n", "utf-32-le")
        response, redacted = credential_proxy.exec_response(
            self.result(stdout=stdout, stderr=stderr), credential_proxy.CALLER_ROLE_PROFILE
        )
        self.assertEqual((self.note("stdout"), self.note("stderr"), 3), (response["stdout"], response["stderr"], redacted))

    def test_the_other_fields_of_the_reply_stand_beside_the_note(self):
        captured = self.as_captured("token: " + _REDACT_GITHUB_TOKEN + "\n", "utf-16-le")
        fields = dict(
            exit_code=3, duration_ms=7, truncated=True, stdout_truncated=True,
            stdout_bytes=len(captured), output_limit=len(captured),
        )
        response, _ = credential_proxy.exec_response(self.result(stdout=captured, **fields), credential_proxy.CALLER_ROLE_SESSION)
        plain, _ = credential_proxy.exec_response(self.result(stdout="ok", **fields), credential_proxy.CALLER_ROLE_SESSION)
        self.assertEqual(self.note("stdout"), response["stdout"])
        self.assertEqual({**plain, "stdout": response["stdout"]}, response)
        self.assertEqual((3, len(captured), True, True), (
            response["exitCode"], response["bytesWritten"], response["truncated"], response["stdoutTruncated"],
        ))

    def test_a_role_outside_the_set_gets_a_stream_with_nul_characters_as_it_came(self):
        captured = self.as_captured("token: " + _REDACT_GITHUB_TOKEN + "\n", "utf-16")
        for role in (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_SCOPE):
            for stream in self.STREAMS:
                with self.subTest(role=role, stream=stream):
                    response, redacted = credential_proxy.exec_response(self.result(**{stream: captured}), role)
                    self.assertEqual((captured, 0), (response[stream], redacted))

    def test_the_reply_keys_are_the_same_for_every_role(self):
        result = self.result(stdout="ok", kubeconfig="apiVersion: v1\n")
        keys = {
            role: sorted(credential_proxy.exec_response(result, role)[0])
            for role in (credential_proxy.CALLER_ROLE_SHELL, credential_proxy.CALLER_ROLE_PROFILE,
                         credential_proxy.CALLER_ROLE_SESSION, credential_proxy.CALLER_ROLE_SCOPE)
        }
        self.assertEqual(1, len({tuple(value) for value in keys.values()}), keys)


class ExecRouteCapacityTest(unittest.TestCase):
    """The concurrency cap and the caller watch as the agent meets them: over /v1/exec."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        policy_path = Path(self.temp_dir.name) / "policy.json"
        policy_path.write_text(
            json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8"
        )
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=EXECUTOR_HANG_DEADLINE_SECONDS,
            max_output_bytes=4096,
            state_dir=str(Path(self.temp_dir.name) / "state"),
            scoped_pool=None,
        )
        stub_dir = Path(self.temp_dir.name) / "bin"
        stub_dir.mkdir()
        stub = stub_dir / "kubectl"
        stub.write_text("#!/bin/bash\necho pods\n", encoding="utf-8")
        stub.chmod(0o755)
        CredentialProxyHandler.executor.executables["kubectl"] = str(stub)
        CredentialProxyHandler.max_request_bytes = 65536
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, payload, path="/v1/exec"):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def assert_slot_released(self, executor):
        """The slot goes once the response is written, and the client can read
        that response a moment before the handler thread leaves the `with`;
        wait for the release rather than race it."""
        deadline = time.monotonic() + 5
        while executor.slots_in_use and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(0, executor.slots_in_use)

    @staticmethod
    @contextlib.contextmanager
    def no_slot_free(caller=None, klass=None):
        """What `request_slot` does when every slot stays busy for the wait."""
        raise credential_proxy.CommandSlotUnavailable("limit of 8 concurrent commands and this request waited 60s without reaching a free slot")
        yield  # pragma: no cover -- makes this a generator, as a context manager needs

    def test_a_vcs_verb_at_the_cap_answers_the_same_503(self):
        # The slot is the request's, taken by the route before the verb runs,
        # so a broker at its cap has to read as busy there too, not as a fault.
        with (
            mock.patch.object(CredentialProxyHandler, "vcs", object(), create=True),
            mock.patch.object(
                credential_proxy.vcs_broker,
                "route_table",
                return_value={"probe": lambda payload: {"ok": True}},
            ),
            mock.patch.object(CredentialProxyHandler.executor, "request_slot", self.no_slot_free),
        ):
            status, body = self.post({}, path="/v1/vcs/probe")

        self.assertEqual(503, status)
        self.assertEqual("CREDENTIAL_PROXY_BUSY", body["code"])
        self.assertEqual(credential_proxy.ADMISSION_BOUND_OTHER, body["bound"])
        self.assertIn("limit of 8 concurrent commands and this request waited 60s without reaching a free slot", body["error"])

    def test_the_vcs_route_holds_its_slot_until_the_response_is_written(self):
        # The route that runs the largest children the broker forks -- git
        # clone and fetch -- is bounded the same way the exec route is: the
        # slot is held through the verb and through the write of its answer.
        seen = []
        executor = CredentialProxyHandler.executor
        original = CredentialProxyHandler._json

        def verb(payload):
            seen.append(("verb", executor.slots_in_use))
            return {"ok": True}

        def recording(handler, status, payload):
            seen.append(("write", executor.slots_in_use))
            return original(handler, status, payload)

        with (
            mock.patch.object(CredentialProxyHandler, "vcs", object(), create=True),
            mock.patch.object(
                credential_proxy.vcs_broker, "route_table", return_value={"probe": verb}
            ),
            # About the slot, not the managed-repository gate the stand-in
            # broker has no registry for.
            mock.patch.object(
                credential_proxy.vcs_broker, "UNGATED_VERBS", frozenset({"probe"})
            ),
            mock.patch.object(CredentialProxyHandler, "_json", recording),
        ):
            status, body = self.post({}, path="/v1/vcs/probe")

        self.assertEqual(200, status)
        self.assertEqual({"ok": True}, body)
        self.assertEqual([("verb", 1), ("write", 1)], seen)
        self.assert_slot_released(executor)

    def raw_request(self, target, body, content_length=None):
        """Send one HTTP request on a raw socket and return the socket unread.

        For the callers the route tests cannot make with urllib: one that never
        reads its response, one that never finishes sending its body.
        """
        sock = socket.create_connection(("127.0.0.1", self.server.server_port))
        self.addCleanup(sock.close)
        length = len(body) if content_length is None else content_length
        sock.sendall(
            f"POST {target} HTTP/1.0\r\nContent-Type: application/json\r\n"
            f"Content-Length: {length}\r\n\r\n".encode("ascii")
            + body
        )
        return sock

    def test_a_caller_that_stops_reading_is_given_up_on_and_its_slot_freed(self):
        # The slot is held through the write, so a caller that never reads a
        # body larger than the socket buffers would otherwise keep it forever.
        executor = CredentialProxyHandler.executor
        stub = Path(executor.executables["kubectl"])
        stub.write_text("#!/bin/bash\nhead -c 16777216 /dev/zero | tr '\\0' a\n", encoding="utf-8")
        with (
            mock.patch.object(executor, "max_output_bytes", 16 << 20),
            mock.patch.object(credential_proxy, "RESPONSE_WRITE_TIMEOUT_SECONDS", 1),
            self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs,
        ):
            self.raw_request("/v1/exec", json.dumps({"argv": ["kubectl", "get", "pods"]}).encode())
            deadline = time.monotonic() + 10
            while not any("response not delivered" in line for line in logs.output):
                if time.monotonic() > deadline:
                    self.fail("the write to a caller that never reads was not given up on")
                time.sleep(0.1)

        self.assert_slot_released(executor)

    def test_a_caller_that_stalls_mid_body_on_the_vcs_route_frees_its_slot(self):
        # The vcs body is read inside the slot, so a caller that announces a
        # body and stops sending would keep a slot with nothing running in it;
        # a stalled peer is no hang-up, so a deadline is what ends it.
        executor = CredentialProxyHandler.executor
        with (
            mock.patch.object(CredentialProxyHandler, "vcs", object(), create=True),
            mock.patch.object(
                credential_proxy.vcs_broker,
                "route_table",
                return_value={"probe": lambda payload: {"ok": True}},
            ),
            mock.patch.object(credential_proxy, "REQUEST_READ_TIMEOUT_SECONDS", 1),
            self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs,
        ):
            self.raw_request("/v1/vcs/probe", b'{"partial": ', content_length=1000)
            deadline = time.monotonic() + 10
            while not any("request body not received" in line for line in logs.output):
                if time.monotonic() > deadline:
                    self.fail("the stalled body was not given up on")
                time.sleep(0.1)

        self.assert_slot_released(executor)

    def test_a_body_that_trickles_in_is_given_up_on_at_the_deadline(self):
        # A socket timeout bounds one recv, so a byte every so often would
        # keep a full stall from ever showing; the whole body has to arrive
        # within one deadline, however it is paced.
        executor = CredentialProxyHandler.executor
        stop = threading.Event()
        self.addCleanup(stop.set)

        def trickle(sock):
            # A byte well inside the per-recv window, for as long as the test
            # runs; the deadline, not the gaps, has to end the read.
            while not stop.is_set():
                try:
                    sock.sendall(b" ")
                except OSError:
                    return
                stop.wait(0.3)

        with (
            mock.patch.object(CredentialProxyHandler, "vcs", object(), create=True),
            mock.patch.object(
                credential_proxy.vcs_broker,
                "route_table",
                return_value={"probe": lambda payload: {"ok": True}},
            ),
            mock.patch.object(credential_proxy, "REQUEST_READ_TIMEOUT_SECONDS", 1),
            self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs,
        ):
            sock = self.raw_request("/v1/vcs/probe", b"{", content_length=1000)
            threading.Thread(target=trickle, args=(sock,), daemon=True).start()
            started = time.monotonic()
            deadline = time.monotonic() + 10
            while not any("request body not received" in line for line in logs.output):
                if time.monotonic() > deadline:
                    self.fail("the trickling body was never given up on")
                time.sleep(0.1)
            elapsed = time.monotonic() - started
        stop.set()

        # Given up on at about the deadline, not after the whole body's worth of gaps.
        self.assertLess(elapsed, 4)
        self.assert_slot_released(executor)

    def test_a_caller_that_hangs_up_while_queued_is_logged_by_the_route(self):
        # The executor-level test proves the refusal; this one proves the exec
        # route turns it into its log line and starts nothing. Over a Unix
        # socket, as in production: on the TCP listener the other tests use, a
        # closed peer reports no POLLHUP, and the route runs unwatched there
        # by design.
        executor = CredentialProxyHandler.executor
        single = CommandExecutor(
            timeout_seconds=EXECUTOR_HANG_DEADLINE_SECONDS,
            max_output_bytes=4096,
            state_dir=str(Path(self.temp_dir.name) / "single"),
            scoped_pool=None,
            max_concurrent_commands=1,
        )
        single.executables["kubectl"] = executor.executables["kubectl"]
        socket_path = Path(self.temp_dir.name) / "broker.sock"
        unix_server = credential_proxy.ThreadingUnixHTTPServer(
            str(socket_path), CredentialProxyHandler
        )
        threading.Thread(target=unix_server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(unix_server.server_close)
        self.addCleanup(unix_server.shutdown)
        held = threading.Event()
        release = threading.Event()

        def hold():
            with single.request_slot():
                held.set()
                release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        self.addCleanup(holder.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(5))
        with (
            mock.patch.object(CredentialProxyHandler, "executor", single),
            self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs,
        ):
            body = json.dumps({"argv": ["kubectl", "get", "pods"]}).encode()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(str(socket_path))
            sock.sendall(
                b"POST /v1/exec HTTP/1.0\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )
            time.sleep(0.3)
            sock.close()
            deadline = time.monotonic() + 10
            while not any("while queued for a slot" in line for line in logs.output):
                if time.monotonic() > deadline:
                    self.fail("the route never logged the queued hang-up")
                time.sleep(0.1)
        release.set()
        holder.join()

        self.assertEqual(0, single.queued_requests)
        self.assertEqual(0, single.slots_in_use)

    def test_a_broker_at_its_cap_answers_503_with_a_reason_the_shim_prints(self):
        # `error` is the key the shim prints for a non-policy failure, so the
        # agent reads why rather than a bare exit 1 -- and `code` lets a caller
        # tell "busy, retry" from a fault.
        with mock.patch.object(
            CredentialProxyHandler.executor, "request_slot", self.no_slot_free
        ):
            status, body = self.post({"argv": ["kubectl", "get", "pods"]})

        self.assertEqual(503, status)
        self.assertEqual("CREDENTIAL_PROXY_BUSY", body["code"])
        self.assertIn("limit of 8 concurrent commands and this request waited 60s without reaching a free slot", body["error"])
        # `bound` is what the shim reads to decide whether to retry; one raised
        # without a bound is `other`, which it does not retry.
        self.assertEqual(credential_proxy.ADMISSION_BOUND_OTHER, body["bound"])

    def test_a_slot_refusal_names_its_bound_in_the_busy_reply(self):
        @contextlib.contextmanager
        def slots_full(caller=None, klass=None):
            raise credential_proxy.CommandSlotUnavailable(
                "limit of 8 concurrent commands and this request waited 60s without reaching a free slot",
                bound=credential_proxy.ADMISSION_BOUND_SLOT,
            )
            yield  # pragma: no cover -- makes this a generator, as a context manager needs

        with mock.patch.object(CredentialProxyHandler.executor, "request_slot", slots_full):
            status, body = self.post({"argv": ["kubectl", "get", "pods"]})

        self.assertEqual(503, status)
        self.assertEqual("CREDENTIAL_PROXY_BUSY", body["code"])
        self.assertEqual(credential_proxy.ADMISSION_BOUND_SLOT, body[credential_proxy.BUSY_BOUND_KEY])
        self.assertIn(body["bound"], credential_proxy_client.RETRYABLE_BUSY_BOUNDS)

    def test_a_caller_that_hangs_up_while_queued_is_logged_with_what_it_waited_for(self):
        # The exec route's abandon line carries the hang-up's own text, as
        # the vcs and refresh routes' do, so it names the memory budget when
        # that is what held the request rather than always saying "a slot".
        why = "the caller disconnected while queued for the memory budget"

        @contextlib.contextmanager
        def gone(caller=None, klass=None):
            raise credential_proxy.CallerHungUp(why)
            yield  # pragma: no cover -- makes this a generator, as a context manager needs

        with (
            mock.patch.object(CredentialProxyHandler.executor, "request_slot", gone),
            self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs,
        ):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
            self.addCleanup(connection.close)
            connection.request(
                "POST",
                "/v1/exec",
                body=json.dumps({"argv": ["kubectl", "get", "pods"]}),
                headers={"Content-Type": "application/json"},
            )
            # The route writes nothing for a caller that has gone.
            with self.assertRaises((http.client.HTTPException, ConnectionError)):
                connection.getresponse()
        self.assertTrue(
            any(
                "command abandoned request_id=" in line
                and why + "; the command was not started" in line
                for line in logs.output
            ),
            logs.output,
        )

    def test_the_exec_route_holds_its_slot_until_the_response_is_written(self):
        # The slot covers the response as well as the command: released when
        # the command exits, a slow reader keeps its body alive while the next
        # command holds the slot, and the bodies in memory number the callers
        # rather than the cap.
        seen = []
        original = CredentialProxyHandler._json

        def recording(handler, status, payload):
            seen.append(CredentialProxyHandler.executor.slots_in_use)
            return original(handler, status, payload)

        with mock.patch.object(CredentialProxyHandler, "_json", recording):
            status, _ = self.post({"argv": ["kubectl", "get", "pods"]})

        self.assertEqual(200, status)
        self.assertEqual([1], seen)
        self.assert_slot_released(CredentialProxyHandler.executor)

    def test_a_replacement_character_is_three_bytes_on_the_wire(self):
        # ASCII-escaped JSON writes `\ufffd`, six bytes for one byte that was
        # not UTF-8; the bound on the decoded text was sized for the three
        # bytes of the character itself.
        stub = Path(CredentialProxyHandler.executor.executables["kubectl"])
        stub.write_text("#!/bin/bash\nprintf '\\377'\n", encoding="utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        connection.request(
            "POST",
            "/v1/exec",
            body=json.dumps({"argv": ["kubectl", "get", "pods"]}),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        body = response.read()
        connection.close()

        self.assertEqual(200, response.status)
        self.assertIn("\ufffd".encode("utf-8"), body)
        self.assertNotIn(b"\\ufffd", body)
        self.assertEqual("\ufffd", json.loads(body)["stdout"])

    def test_the_exec_route_hands_its_connection_to_the_executor(self):
        # The watch that ends an abandoned command needs the socket the request
        # arrived on; the route is where it is known.
        seen = []
        original = CredentialProxyHandler.executor.execute

        def recording(argv, **kwargs):
            seen.append(kwargs.get("caller"))
            return original(argv, **kwargs)

        with mock.patch.object(CredentialProxyHandler.executor, "execute", recording):
            status, body = self.post({"argv": ["kubectl", "get", "pods"]})

        self.assertEqual(200, status)
        self.assertEqual("pods\n", body["stdout"])
        self.assertEqual(1, len(seen))
        self.assertIsInstance(seen[0], socket.socket)


class _Holder:
    """A request admitted under `klass` on its own thread, held until released.

    `admitted` is set once the request is in; `refused` holds the busy
    exception if it was turned away instead."""

    def __init__(self, executor, klass):
        self.admitted = threading.Event()
        self.release = threading.Event()
        self.refused = None
        self.thread = threading.Thread(target=self._run, args=(executor, klass), daemon=True)
        self.thread.start()

    def _run(self, executor, klass):
        try:
            with executor.request_slot(klass=klass):
                self.admitted.set()
                self.release.wait(10)
        except credential_proxy.CommandSlotUnavailable as exc:
            self.refused = exc

    def done(self):
        self.release.set()
        self.thread.join(10)


class _Reserver(_Holder):
    """A slot-less child memory reservation (the forge refresh's kind), held on
    its own thread until released."""

    def _run(self, executor, klass):
        try:
            with executor.reserve_child_memory():
                self.admitted.set()
                self.release.wait(10)
        except credential_proxy.CommandSlotUnavailable as exc:
            self.refused = exc


class ClassAdmissionTest(unittest.TestCase):
    """Priority admission by class (credential-broker-exec-tier.md §4.2, §12)."""

    I = credential_proxy.CLASS_INTERACTIVE
    B = credential_proxy.CLASS_BACKGROUND

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.holders = []
        self.addCleanup(self._release_all)
        patcher = mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.6)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _release_all(self):
        for holder in self.holders:
            holder.done()

    def executor(self, memory_limit_bytes=None, metrics=None):
        return CommandExecutor(
            timeout_seconds=EXECUTOR_HANG_DEADLINE_SECONDS,
            max_output_bytes=1024,
            state_dir=self.temp_dir.name,
            scoped_pool=None,
            max_concurrent_commands=8,
            memory_limit_bytes=memory_limit_bytes,
            metrics=metrics,
        )

    def budgeted(self, admits, metrics=None):
        per_request = credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES + credential_proxy.OUTPUT_COPIES_PER_COMMAND * 1024
        limit = (
            credential_proxy.BROKER_RESIDENT_RESERVE_BYTES
            + admits * per_request
        )
        with mock.patch.object(credential_proxy, "BUDGET_MINIMUM_ADMITTED_REQUESTS", min(admits, 2)):
            executor = self.executor(memory_limit_bytes=limit, metrics=metrics)
        self.assertEqual(admits, executor.admitted_requests())
        return executor

    def hold(self, executor, klass, count=1):
        made = []
        for _ in range(count):
            holder = _Holder(executor, klass)
            self.holders.append(holder)
            self.assertTrue(holder.admitted.wait(5), f"a {klass} request was not admitted")
            made.append(holder)
        return made

    def queue(self, executor, klass):
        holder = _Holder(executor, klass)
        self.holders.append(holder)
        return holder

    def wait_queued(self, executor, count):
        deadline = time.monotonic() + 5
        while executor.queued_requests < count and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(count, executor.queued_requests)

    def test_the_class_comes_from_the_role(self):
        for role, want in (
            (credential_proxy.CALLER_ROLE_PROFILE, self.B),
            (credential_proxy.CALLER_ROLE_SCOPE, self.B),
            (credential_proxy.CALLER_ROLE_SESSION, self.I),
            (credential_proxy.CALLER_ROLE_SHELL, self.I),
            (credential_proxy.CALLER_ROLE_MCP, self.I),
            ("", self.I),
        ):
            with self.subTest(role=role):
                self.assertEqual(want, credential_proxy.admission_class(role))

    def test_the_caps(self):
        executor = self.executor()
        self.assertEqual((7, 6), (executor.class_cap(self.I), executor.class_cap(self.B)))
        budgeted = self.budgeted(4)
        self.assertEqual((3, 2), (budgeted.class_cap(self.I), budgeted.class_cap(self.B)))
        tiny = self.budgeted(2)
        # Never below one: a pod too small to reserve still serves both classes.
        self.assertEqual((1, 1), (tiny.class_cap(self.I), tiny.class_cap(self.B)))

    def test_a_full_background_share_leaves_the_reserve_to_interactive_work(self):
        executor = self.executor()
        self.hold(executor, self.B, 6)
        late = self.queue(executor, self.B)
        self.wait_queued(executor, 1)  # held by the background share before the reserve fills
        self.hold(executor, self.I, 2)  # the reserve, admitted at once
        late.thread.join(5)
        self.assertIsNotNone(late.refused)
        self.assertEqual(credential_proxy.ADMISSION_BOUND_BACKGROUND, late.refused.bound)
        self.assertEqual(self.B, late.refused.klass)
        self.assertIn("for interactive work", str(late.refused))
        self.assertIn(credential_proxy.ADMISSION_BOUND_BACKGROUND, credential_proxy.ADMISSION_BOUNDS)

    def test_interactive_work_leaves_one_admission_to_background_work(self):
        executor = self.executor()
        self.hold(executor, self.I, 7)
        late = self.queue(executor, self.I)
        self.wait_queued(executor, 1)
        self.hold(executor, self.B)  # passes the capped interactive request
        late.thread.join(5)
        self.assertIsNotNone(late.refused)

    def test_an_interactive_request_at_its_cap_is_refused_as_a_slot_with_its_own_reason(self):
        for executor in (self.executor(), self.budgeted(4)):
            with self.subTest(admitted=executor.admitted_requests()):
                self.hold(executor, self.I, executor.class_cap(self.I))
                late = self.queue(executor, self.I)
                late.thread.join(5)
                self.assertEqual(credential_proxy.ADMISSION_BOUND_SLOT, late.refused.bound)
                self.assertIn("for background work", str(late.refused))
                self.assertNotIn("memory budget", str(late.refused))
                self._release_all()

    def test_an_interactive_request_goes_ahead_of_queued_background_ones(self):
        executor = self.executor()
        background = self.hold(executor, self.B, 6)
        self.hold(executor, self.I, 2)
        waiting_background = self.queue(executor, self.B)
        self.wait_queued(executor, 1)
        waiting_interactive = self.queue(executor, self.I)
        self.wait_queued(executor, 2)
        background[0].done()  # one slot, and room under the background cap
        self.assertTrue(waiting_interactive.admitted.wait(5))
        self.assertFalse(waiting_background.admitted.is_set())

    def test_arrival_order_holds_inside_a_class(self):
        executor = self.executor()
        held = self.hold(executor, self.I, 7)
        first = self.queue(executor, self.I)
        self.wait_queued(executor, 1)
        second = self.queue(executor, self.I)
        self.wait_queued(executor, 2)
        held[0].done()
        self.assertTrue(first.admitted.wait(5))
        self.assertFalse(second.admitted.is_set())

    def test_the_reserve_is_budget_room_as_well_as_slots(self):
        # The budget admits 4 and binds before the 8 slots: B = 2, I = 3.
        # Background work takes its two, and the budget's last two admissions
        # stay free for interactive work although slots are free too.
        executor = self.budgeted(4)
        self.hold(executor, self.B, 2)
        late = self.queue(executor, self.B)
        late.thread.join(5)
        self.assertEqual(credential_proxy.ADMISSION_BOUND_BACKGROUND, late.refused.bound)
        self.hold(executor, self.I, 2)

    def test_running_interactive_work_uses_its_own_reserve(self):
        # Interactive work already running counts against the reserve, not
        # against the background share: with one interactive request in, two
        # background requests still fit (1 + 2 + the reserve's unused 1 = 4).
        executor = self.budgeted(4)
        self.hold(executor, self.I)
        self.hold(executor, self.B, 2)
        self.hold(executor, self.I)

    def test_with_the_budget_on_interactive_work_still_leaves_one_admission_to_background(self):
        executor = self.budgeted(4)
        self.hold(executor, self.I, 3)
        self.hold(executor, self.B)

    def test_a_freed_admission_goes_to_interactive_work_first(self):
        # The background request queued first is under its cap, but an
        # interactive request queued behind it takes the admission that frees.
        executor = self.executor()
        held = self.hold(executor, self.I, 3)
        self.hold(executor, self.B, 5)
        waiting_background = self.queue(executor, self.B)
        self.wait_queued(executor, 1)
        waiting_interactive = self.queue(executor, self.I)
        self.wait_queued(executor, 2)
        held[0].done()
        self.assertTrue(waiting_interactive.admitted.wait(5))
        self.assertFalse(waiting_background.admitted.is_set())

    def test_the_reserve_holds_budget_room_a_slot_less_reservation_would_take(self):
        # The budget admits 4 (B = 2). A forge refresh's slot-less reservation
        # takes budget but no slot and no class share. The first background
        # request still leaves the reserve's two admissions; a second is under
        # its cap of two and fits the budget, but would leave room for one.
        executor = self.budgeted(4)
        reserver = _Reserver(executor, self.I)
        self.holders.append(reserver)
        self.assertTrue(reserver.admitted.wait(5))
        self.hold(executor, self.B)
        late = self.queue(executor, self.B)
        late.thread.join(5)
        self.assertEqual(credential_proxy.ADMISSION_BOUND_BACKGROUND, late.refused.bound)

    def test_a_slot_less_reservation_passes_a_request_its_class_cap_holds(self):
        # With the budget on, the interactive cap full and a slot free, an
        # interactive request queues on its cap; a forge refresh's reservation
        # behind it takes no slot and is admitted past it.
        executor = self.executor(
            memory_limit_bytes=credential_proxy.BROKER_RESIDENT_RESERVE_BYTES
            + 9 * (credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES + credential_proxy.OUTPUT_COPIES_PER_COMMAND * 1024)
        )
        self.assertEqual(8, executor.admitted_requests())
        self.hold(executor, self.I, 7)
        capped = self.queue(executor, self.I)
        self.wait_queued(executor, 1)
        reserver = _Reserver(executor, self.I)
        self.holders.append(reserver)
        self.assertTrue(reserver.admitted.wait(5))
        self.assertFalse(capped.admitted.is_set())

    def test_one_class_alone_keeps_todays_order(self):
        executor = self.executor()
        held = self.hold(executor, self.B, 6)
        queued = [self.queue(executor, self.B) for _ in range(2)]
        self.wait_queued(executor, 2)
        held[0].done()
        self.assertTrue(queued[0].admitted.wait(5))
        self.assertFalse(queued[1].admitted.is_set())

    def test_a_background_child_runs_at_the_background_nice_value(self):
        executor = self.executor()
        stub_dir = Path(self.temp_dir.name) / "bin"
        stub_dir.mkdir()
        stub = stub_dir / "kubectl"
        stub.write_text("#!/bin/bash\necho ok\n", encoding="utf-8")
        stub.chmod(0o755)
        executor.executables["kubectl"] = str(stub)
        for klass, lowered in ((self.B, True), (self.I, False)):
            with self.subTest(klass=klass):
                with mock.patch.object(credential_proxy.os, "setpriority") as setpriority:
                    with executor.request_slot(klass=klass):
                        result = executor.execute(["kubectl", "version"])
                self.assertEqual(0, result.exit_code)
                if lowered:
                    setpriority.assert_called_once()
                    which, _pid, value = setpriority.call_args.args
                    self.assertEqual((credential_proxy.os.PRIO_PGRP, credential_proxy.BACKGROUND_NICE), (which, value))
                else:
                    setpriority.assert_not_called()

    def test_a_child_already_gone_is_no_fault(self):
        with mock.patch.object(credential_proxy.os, "setpriority", side_effect=ProcessLookupError()):
            credential_proxy._lower_priority(12345)

    def test_the_class_label_is_closed(self):
        metrics = credential_proxy.ProxyMetrics()
        metrics.record_refusal(credential_proxy.ADMISSION_BOUND_SLOT, "something a caller wrote")
        metrics.observe_duration("kubectl", 0.1, self.B)
        body = metrics.render()
        self.assertNotIn("something a caller wrote", body)
        self.assertIn('kubeagents_credential_proxy_admission_refusals_total{bound="slot",class="interactive"} 1', body)
        self.assertIn('kubeagents_tool_execution_duration_seconds_count{tool="kubectl",class="background"} 1', body)


class SessionSlotCapTest(unittest.TestCase):
    """A session's share of the broker's command pool is bounded on its own."""

    def test_the_limit_comes_from_the_env_with_a_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(credential_proxy.DEFAULT_SESSION_MAX_CONCURRENT_COMMANDS, credential_proxy.session_slot_limit_from_env())
        with mock.patch.dict(os.environ, {credential_proxy.ENV_SESSION_MAX_CONCURRENT_COMMANDS: "5"}, clear=True):
            self.assertEqual(5, credential_proxy.session_slot_limit_from_env())
        for bad in ("0", "-1", "two"):
            with self.subTest(bad=bad):
                with mock.patch.dict(os.environ, {credential_proxy.ENV_SESSION_MAX_CONCURRENT_COMMANDS: bad}, clear=True):
                    with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                        self.assertEqual(
                            credential_proxy.DEFAULT_SESSION_MAX_CONCURRENT_COMMANDS,
                            credential_proxy.session_slot_limit_from_env(),
                        )

    def test_only_the_session_role_is_counted_and_the_count_releases(self):
        slots = credential_proxy.SessionSlots(1)
        with slots.acquire(credential_proxy.CALLER_ROLE_SESSION):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as refused:
                with slots.acquire(credential_proxy.CALLER_ROLE_SESSION):
                    pass
            self.assertIn("session", str(refused.exception))
            # The shell and a roleless caller are not counted against it.
            with slots.acquire(credential_proxy.CALLER_ROLE_SHELL):
                with slots.acquire(""):
                    pass
        # Released on exit, so the next session command is admitted.
        with slots.acquire(credential_proxy.CALLER_ROLE_SESSION):
            pass

    def test_a_second_concurrent_session_command_is_answered_busy(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        policy_path = Path(temp_dir.name) / "policy.json"
        policy_path.write_text(json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8")
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=10, max_output_bytes=4096, state_dir=str(Path(temp_dir.name) / "state"), scoped_pool=None
        )
        stub_dir = Path(temp_dir.name) / "bin"
        stub_dir.mkdir()
        stub = stub_dir / "gcloud"
        stub.write_text("#!/bin/bash\nsleep 2\necho projects\n", encoding="utf-8")
        stub.chmod(0o755)
        CredentialProxyHandler.executor.executables["gcloud"] = str(stub)
        CredentialProxyHandler.max_request_bytes = 65536
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.session_slots = credential_proxy.SessionSlots(1)
        self.addCleanup(setattr, CredentialProxyHandler, "session_slots", None)
        server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        # One patch for every thread: the role rides on a request header, so
        # concurrent requests cannot overwrite each other's principal.
        def authenticated(handler):
            return credential_proxy.Principal(
                workload="system:serviceaccount:ns:x", uid="u", groups=(), role=handler.headers.get("X-Test-Role", "")
            )

        def post_as(role):
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/v1/exec",
                data=json.dumps({"argv": ["gcloud", "projects", "list"]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Test-Role": role},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.loads(error.read())

        results = {}
        def run(name, role):
            results[name] = post_as(role)
        with mock.patch.object(CredentialProxyHandler, "_authenticated", authenticated):
            first = threading.Thread(target=run, args=("first", credential_proxy.CALLER_ROLE_SESSION))
            first.start()
            time.sleep(0.5)
            second = threading.Thread(target=run, args=("second", credential_proxy.CALLER_ROLE_SESSION))
            shell = threading.Thread(target=run, args=("shell", credential_proxy.CALLER_ROLE_SHELL))
            second.start(); shell.start()
            for thread in (first, second, shell):
                thread.join(timeout=15)
        self.assertEqual(200, results["first"][0], results["first"])
        self.assertEqual(503, results["second"][0], results["second"])
        self.assertEqual("CREDENTIAL_PROXY_BUSY", results["second"][1]["code"])
        self.assertIn("session", results["second"][1]["error"])
        # The session cap is the caller's own limit: the reply says so, and the
        # shim does not retry it.
        self.assertEqual(credential_proxy.ADMISSION_BOUND_SESSION, results["second"][1]["bound"])
        self.assertNotIn(results["second"][1]["bound"], credential_proxy_client.RETRYABLE_BUSY_BOUNDS)
        self.assertEqual(200, results["shell"][0], results["shell"])


# A slot wait that outlasts the short idle window, as the shipped wait and
# window do (COMMAND_SLOT_WAIT_SECONDS and KEEPALIVE_IDLE_SECONDS, 60 s each,
# the wait counted from admission and the window from the request's first
# byte): a queue refusal always lands after the request's read deadline.
_SLOT_WAIT_PAST_THE_WINDOW_SECONDS = 2 * _SHORT_IDLE_SECONDS


class FeedbackRouteTest(_ExecRouteServer):
    """`POST /v1/feedback/submit`: the sandbox's one way to file a kube-agents report.

    The verb lives on the broker because the shell sandbox's NetworkPolicy
    reaches DNS and the broker only; feedback_broker.py owns the wire path and
    test_feedback_broker.py its behaviour. These tests hold the route: who may
    call it, how a refusal and an answer travel, and that a malformed body is a
    400 rather than a traceback.
    """

    GOOD_PAYLOAD = {
        "title": "credential proxy dies silently",
        "kind": "Bug",
        "happened": "the sidecar crash-loops and nothing surfaces it",
        "user_confirmed": True,
    }

    def post_as(self, role, body, raw=False):
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:platform-agent-shell", uid="u", groups=(), role=role
        )
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}{feedback_broker.ROUTE}",
            data=body if raw else json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # The authenticator rather than _authenticated: the route-role gate
        # (403) runs inside _authenticated, and this class tests that gate.
        authenticator = mock.Mock()
        authenticator.authenticate.return_value = principal
        with mock.patch.object(CredentialProxyHandler, "authenticator", authenticator):
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.loads(error.read())

    def test_only_the_shell_role_reaches_the_route(self):
        with mock.patch.object(feedback_broker, "submit") as submit:
            for role in (credential_proxy.CALLER_ROLE_SESSION, credential_proxy.CALLER_ROLE_CHAT):
                status, _ = self.post_as(role, self.GOOD_PAYLOAD)
                self.assertEqual(status, 403, role)
            submit.assert_not_called()

    def test_a_blocked_payload_is_400_with_the_reason_and_links(self):
        status, body = self.post_as(
            credential_proxy.CALLER_ROLE_SHELL, {**self.GOOD_PAYLOAD, "user_confirmed": False}
        )
        self.assertEqual((status, body["status"]), (400, "BLOCKED"))
        self.assertIn("user_confirmed", body["reason"])
        self.assertEqual(body["fallback"]["form"], feedback_broker.SHORT_LINK)

    def test_a_submission_answers_200_with_the_brokers_object(self):
        answer = {
            "status": "SUBMITTED",
            "issue_url": "https://github.com/gke-labs/kube-agents/issues/1",
            "fallback": feedback_broker.FALLBACK,
        }
        with mock.patch.object(feedback_broker, "submit", return_value=answer) as submit:
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, self.GOOD_PAYLOAD)
        self.assertEqual((status, body), (200, answer))
        self.assertEqual(submit.call_args.args[0]["title"], self.GOOD_PAYLOAD["title"])

    def test_an_unreachable_form_is_400_blocked_not_a_traceback(self):
        with mock.patch.object(
            feedback_broker, "submit", side_effect=feedback_broker.Blocked("could not reach the feedback form (x)")
        ):
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, self.GOOD_PAYLOAD)
        self.assertEqual((status, body["status"]), (400, "BLOCKED"))
        self.assertIn("could not reach", body["reason"])

    def test_a_full_broker_answers_503_busy_not_a_dropped_connection(self):
        busy = credential_proxy.CommandSlotUnavailable("every slot is taken")
        with mock.patch.object(CredentialProxyHandler, "_request_slot", side_effect=busy):
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, self.GOOD_PAYLOAD)
        self.assertEqual(status, 503)
        self.assertIn("error", body)

    def test_an_unexpected_broker_error_is_400_blocked(self):
        with mock.patch.object(feedback_broker, "submit", side_effect=IndexError("list index out of range")):
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, self.GOOD_PAYLOAD)
        self.assertEqual((status, body["status"]), (400, "BLOCKED"))
        self.assertEqual(body["fallback"], feedback_broker.FALLBACK)

    def test_the_title_is_redacted_before_it_is_logged(self):
        token = "ghp_" + "a" * 36
        payload = {**self.GOOD_PAYLOAD, "title": token + " leaked in the relay log"}
        with self.assertLogs("credential-proxy", level="INFO") as logs:
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, payload)
        self.assertEqual((status, body["status"]), (400, "BLOCKED"))
        self.assertFalse(any(token in line for line in logs.output), "the token reached the log")
        self.assertTrue(any("feedback submit" in line for line in logs.output))

    def test_the_audit_record_names_the_tier_and_the_interactive_class(self):
        with self.assertLogs("credential-proxy", level="INFO") as logs:
            self.post_as(credential_proxy.CALLER_ROLE_SHELL, {**self.GOOD_PAYLOAD, "user_confirmed": False})
        audits = [record.audit for record in logs.records if hasattr(record, "audit")]
        self.assertTrue(audits)
        for audit in audits:
            self.assertEqual(
                (audit["event_type"], audit["broker_tier"], audit["class"]),
                ("tool_execution_audit", "stateful", "interactive"),
            )

    def test_a_refusal_reason_is_redacted_before_it_is_logged(self):
        token = "ghp_" + "b" * 36
        payload = {**self.GOOD_PAYLOAD, "kind": token}
        with self.assertLogs("credential-proxy", level="INFO") as logs:
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, payload)
        self.assertEqual((status, body["status"]), (400, "BLOCKED"))
        self.assertFalse(any(token in line for line in logs.output), "the token reached the log")
        self.assertNotIn(token, body["reason"])

    def test_a_non_json_body_is_400(self):
        status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, b"not json", raw=True)
        self.assertEqual(status, 400)
        self.assertIn("error", body)


if __name__ == "__main__":
    unittest.main()
